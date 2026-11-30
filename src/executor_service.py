
"""Independent synthetic executor.

No direct database access.
No real provider execution.
Requires a trusted controller transport.
"""

from src.provider_transport import ProviderHTTPError
from src.ipc_protocol import (
    encode_message,
    decode_message,
    decode_response,
    decode_request,
    validate_money,
)


class ExecutorService:

    def __init__(self, controller_transport, vault):
        if not callable(controller_transport):
            raise ValueError("Invalid controller transport")

        self._transport = controller_transport
        self._vault = vault

    @staticmethod
    def _result(status, reason=None, request_id=None):
        return {
            "status": status,
            "reason": reason,
            "request_id": request_id,
            "execution_allowed": False,
            "paid_execution_allowed": False,
        }

    def _call(self, command, payload):
        packet = encode_message(command, payload)
        request = decode_message(packet)

        response = self._transport(packet)

        return decode_response(response, request)

    def _release(self, request_id):
        try:
            result = self._call(
                "release",
                {"request_id": request_id},
            )

            return result["ok"] is True

        except Exception:
            return False

    def _uncertain(self, request_id):
        try:
            result = self._call(
                "uncertain",
                {"request_id": request_id},
            )

            if result["ok"]:
                return self._result(
                    "uncertain",
                    "unknown_cost",
                    request_id,
                )

        except Exception:
            pass

        return self._result(
            "recovery_required",
            "financial_state_unconfirmed",
            request_id,
        )

    def _report_cooldown(self, operation, error):
        if error.status not in {429, 503} or not error.retry_after:
            return False
        try:
            return self._call("retry_after", {
                "request_id": operation, "http_status": error.status,
                "delay_seconds": error.retry_after,
            })["ok"]
        except Exception:
            return False

    def simulate_free(self, fixture, *, cancel=None):
        """Only the protected free channel can authorize a synthetic invocation."""
        from src.ipc_protocol import ProtocolError

        try:
            encode_message("free_prepare", fixture)
            operation = fixture["request_id"]
            request_bytes = decode_request(fixture["request_base64"])
        except (ProtocolError, TypeError):
            return self._result("refused", "invalid_request")
        try:
            prepared = self._call("free_prepare", fixture)
            if not prepared["ok"]:
                return self._result("refused", prepared["code"], operation)
            if cancel is not None and cancel.is_set():
                released = self._call("free_release", {"request_id": operation})
                return self._result("refused" if released["ok"] else "recovery_required", "cancelled", operation)
            claimed = self._call("free_claim", fixture)
            if not claimed["ok"]:
                self._call("free_release", {"request_id": operation})
                return self._result("refused", claimed["code"], operation)
        except Exception:
            return self._result("recovery_required", "dispatch_state_unconfirmed", operation)
        try:
            if cancel is not None and cancel.is_set():
                raise TimeoutError("Cancelled after dispatch marker")
            adapter = prepared["payload"]["adapter"]
            if claimed["payload"]["adapter"] != adapter:
                raise ValueError("Synthetic adapter changed after preparation")
            if adapter == "openai_responses":
                tokens = self._execute_responses_fixture(request_bytes, cancel)
            else:
                tokens = self._simulate_free_usage(request_bytes)
            validate_money(tokens, allow_zero=True)
            if cancel is not None and cancel.is_set():
                raise TimeoutError("Cancelled during synthetic operation")
        except Exception as error:
            if isinstance(error, ProviderHTTPError) and self._report_cooldown(operation, error):
                return self._result("uncertain", "provider_cooldown", operation)
            try:
                response = self._call("free_uncertain", {"request_id": operation})
                if response["ok"]:
                    return self._result("uncertain", "unknown_usage", operation)
            except Exception:
                pass
            return self._result("recovery_required", "usage_state_unconfirmed", operation)
        try:
            response = self._call("free_settle", {
                "request_id": operation, "actual_tokens": tokens, "actual_cost_kopecks": 0,
            })
        except Exception:
            return self._result("recovery_required", "usage_state_unconfirmed", operation)
        if not response["ok"]:
            return self._result("recovery_required", response["code"], operation)
        return self._result("simulated" if response["payload"]["state"] == "settled" else "uncertain",
                            request_id=operation)

    @staticmethod
    def _execute_responses_fixture(request_bytes, cancel):
        import json
        from io import BytesIO
        from time import monotonic
        from src.model_adapters import parse_text_reply, responses_usage, synthetic_responses_reply
        from src.provider_transport import _read_responses_stream

        deadline = monotonic() + 5

        def remaining():
            seconds = deadline - monotonic()
            if seconds <= 0 or (cancel is not None and cancel.is_set()):
                raise TimeoutError("Synthetic Responses interrupted")
            return seconds

        remaining()
        reply = synthetic_responses_reply(request_bytes)
        if json.loads(request_bytes)["stream"]:
            event = b'data: {"type":"response.completed","response":' + reply + b"}\n\n"
            reply = _read_responses_stream(BytesIO(event), remaining)
        else:
            parse_text_reply("openai_responses", reply)
        remaining()
        return sum(responses_usage(reply).values())

    @staticmethod
    def _simulate_free_usage(request_bytes):
        return len(request_bytes)

    def simulate(self, prepare_payload, *, cancel=None):
        try:
            packet = encode_message(
                "prepare",
                prepare_payload,
            )

            request = decode_message(packet)
            payload = request["payload"]

            request_bytes = decode_request(
                payload["request_base64"]
            )

        except Exception:
            return self._result(
                "refused",
                "invalid_request",
            )

        expected_request_id = (
            "sim-" + payload["approval_id"]
        )

        try:
            prepared = decode_response(
                self._transport(packet),
                request,
            )

        except Exception:
            return self._result(
                "recovery_required",
                "reservation_state_unconfirmed",
                expected_request_id,
            )

        if not prepared["ok"]:
            return self._result(
                "refused"
                if prepared["code"] != "controller_unavailable"
                else "recovery_required",
                prepared["code"],
                expected_request_id,
            )

        result = prepared["payload"]
        request_id = result["request_id"]

        if request_id != expected_request_id:
            return self._result(
                "recovery_required",
                "operation_mismatch",
                expected_request_id,
            )

        try:
            secret = self._vault.get_secret(
                result["provider_id"],
                result["reference_id"],
            )

            if not isinstance(secret, str) or not secret:
                raise ValueError("Invalid test key")

            del secret

        except Exception:
            released = self._release(request_id)

            return self._result(
                "refused"
                if released
                else "recovery_required",
                "test_key_unavailable",
                request_id,
            )

        if cancel is not None and cancel.is_set():
            released = self._release(request_id)
            return self._result("refused" if released else "recovery_required", "cancelled", request_id)

        try:
            claimed = self._call(
                "claim",
                {
                    "request_id": request_id,
                    "request_base64": (
                        payload["request_base64"]
                    ),
                },
            )

        except Exception:
            return self._result(
                "recovery_required",
                "dispatch_state_unconfirmed",
                request_id,
            )

        if not claimed["ok"]:
            # Never retry or dispatch after a refused claim.
            return self._result(
                "recovery_required",
                "dispatch_refused",
                request_id,
            )

        try:
            if cancel is not None and cancel.is_set():
                return self._uncertain(request_id)
            cost = self._simulate_result(request_bytes)
            if cancel is not None and cancel.is_set():
                return self._uncertain(request_id)

            if type(cost) is dict:
                if set(cost) != {"tariff_version", "usage", "actual_cost_kopecks"}:
                    return self._uncertain(request_id)
                command, evidence = "settle_metered", cost
                encode_message(command, {"request_id": request_id, **evidence})
            else:
                validate_money(cost, allow_zero=True)
                command, evidence = "settle", {"actual_cost_kopecks": cost}

        except Exception as error:
            if isinstance(error, ProviderHTTPError) and self._report_cooldown(request_id, error):
                return self._result("uncertain", "provider_cooldown", request_id)
            return self._uncertain(request_id)

        try:
            settled = self._call(
                command, {"request_id": request_id, **evidence},
            )

        except Exception:
            return self._result(
                "recovery_required",
                "settlement_state_unconfirmed",
                request_id,
            )

        if not settled["ok"]:
            return self._result(
                "recovery_required",
                "settlement_refused",
                request_id,
            )

        if settled["payload"]["state"] == "uncertain":
            return self._result("uncertain", "billing_evidence_unconfirmed", request_id)
        return self._result(
            "simulated",
            request_id=request_id,
        )

    @staticmethod
    def _simulate_result(request_bytes):
        # Synthetic execution only.
        return 0
