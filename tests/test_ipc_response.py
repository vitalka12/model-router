
import json
import unittest

from src.ipc_protocol import (
    ProtocolError,
    encode_message,
    decode_message,
    encode_response,
    decode_response,
)


class IPCResponseTests(unittest.TestCase):

    def setUp(self):
        self.request = decode_message(
            encode_message(
                "status",
                {"request_id": "request-1"},
            )
        )

        self.payload = {
            "request_id": "request-1",
            "state": "reserved",
        }

    def response(self):
        return encode_response(
            self.request,
            ok=True,
            code="ok",
            payload=self.payload,
        )

    def test_01_roundtrip(self):
        result = decode_response(
            self.response(), self.request
        )
        self.assertTrue(result["ok"])
        self.assertEqual(
            result["payload"], self.payload
        )

    def test_02_error_response(self):
        packet = encode_response(
            self.request,
            ok=False,
            code="unauthorized",
        )

        result = decode_response(
            packet, self.request
        )

        self.assertFalse(result["ok"])
        self.assertEqual(result["payload"], {})

    def test_03_message_id_mismatch(self):
        other = dict(self.request)
        other["message_id"] = "b" * 32

        with self.assertRaises(ProtocolError):
            decode_response(self.response(), other)

    def test_04_command_mismatch(self):
        other = dict(self.request)
        other["command"] = "release"

        with self.assertRaises(ProtocolError):
            decode_response(self.response(), other)

    def test_05_operation_mismatch(self):
        packet = encode_response(
            self.request,
            ok=True,
            code="ok",
            payload={
                "request_id": "another-request",
                "state": "reserved",
            },
        )

        with self.assertRaises(ProtocolError):
            decode_response(packet, self.request)

    def test_06_invalid_state(self):
        payload = dict(self.payload)
        payload["state"] = "unknown"

        with self.assertRaises(ProtocolError):
            encode_response(
                self.request,
                ok=True,
                code="ok",
                payload=payload,
            )

    def test_07_secret_field_rejected(self):
        payload = dict(self.payload)
        payload["api_key"] = "synthetic-secret"

        with self.assertRaises(ProtocolError):
            encode_response(
                self.request,
                ok=True,
                code="ok",
                payload=payload,
            )

    def test_08_error_payload_rejected(self):
        with self.assertRaises(ProtocolError):
            encode_response(
                self.request,
                ok=False,
                code="internal_error",
                payload={"detail": "private data"},
            )

    def test_09_inconsistent_status(self):
        with self.assertRaises(ProtocolError):
            encode_response(
                self.request,
                ok=True,
                code="unauthorized",
            )

    def test_10_oversized_response(self):
        with self.assertRaises(ProtocolError):
            decode_response(
                b"x" * 4097,
                self.request,
            )

    def test_11_duplicate_fields(self):
        packet = self.response().replace(
            b'"version":1',
            b'"version":1,"version":1',
        )

        with self.assertRaises(ProtocolError):
            decode_response(packet, self.request)

    def test_12_wrong_version(self):
        response = json.loads(self.response())
        response["version"] = 2

        with self.assertRaises(ProtocolError):
            decode_response(
                json.dumps(response).encode(),
                self.request,
            )

    def test_13_wrong_command_state(self):
        request = decode_message(
            encode_message(
                "settle",
                {
                    "request_id": "request-1",
                    "actual_cost_kopecks": 100,
                },
            )
        )

        with self.assertRaises(ProtocolError):
            encode_response(
                request,
                ok=True,
                code="ok",
                payload=self.payload,
            )

    def test_14_invalid_status_type(self):
        with self.assertRaises(ProtocolError):
            encode_response(
                self.request,
                ok=1,
                code="ok",
                payload=self.payload,
            )

    def test_15_prepare_provider_binding(self):
        request = decode_message(
            encode_message(
                "prepare",
                {
                    "approval_id": "approval-1",
                    "task_id": "task-1",
                    "attempt_id": "attempt-1",
                    "provider_id": "provider-1",
                    "model_id": "model-1",
                    "request_base64": "eA==",
                    "amount_kopecks": 100,
                },
            )
        )

        payload = {
            "request_id": "request-1",
            "state": "reserved",
            "provider_id": "provider-1",
            "reference_id": "a" * 32,
        }

        packet = encode_response(
            request,
            ok=True,
            code="ok",
            payload=payload,
        )

        self.assertTrue(
            decode_response(packet, request)["ok"]
        )

        payload["provider_id"] = "another-provider"

        packet = encode_response(
            request,
            ok=True,
            code="ok",
            payload=payload,
        )

        with self.assertRaises(ProtocolError):
            decode_response(packet, request)


if __name__ == "__main__":
    unittest.main()
