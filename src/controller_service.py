
"""Synthetic financial controller.

Trusted internal component.
No network access or provider execution.
Transport authentication is required
before exposing this component over IPC.
"""

from contextlib import closing

from src.ipc_protocol import (
    ProtocolError,
    decode_message,
    decode_request,
    encode_response,
    validate_message_id,
)


class ControllerService:

    def __init__(self, gateway, *, approval_scope=None, free_scope=False):
        self.gateway = gateway
        self.finance = gateway.finance
        self.db = gateway.db
        from src.free_execution import FreeExecution

        self.approval_scope = approval_scope
        self.free_scope = free_scope
        self.free = FreeExecution(gateway)

    def recommend_trusted(self, query, **options):
        """Trusted local entry point, deliberately outside the IPC command registry."""
        from src.routing_history import RoutingHistory

        from src.provider_catalog import ProviderCatalog

        result = RoutingHistory(self.finance).recommend(query, **options)
        selected = result["recommended_model_id"]
        return {**result, "quality_observations": (
            ProviderCatalog(self.db).quality_observations(selected) if selected else []
        )}

    def record_quality_observation(self, attempt_id, **observation):
        """Trusted local intake deliberately absent from executor IPC and MCP."""
        from src.model_quality import ModelQuality

        return ModelQuality(self.db).record(attempt_id, **observation)

    @staticmethod
    def _error(request, code):
        return encode_response(
            request,
            ok=False,
            code=code,
        )

    @staticmethod
    def _success(request, payload):
        return encode_response(
            request,
            ok=True,
            code="ok",
            payload=payload,
        )

    def _operation(self, request_id):
        with closing(self.db.connect()) as conn:
            return conn.execute(
                """
                SELECT
                    q.request_id,
                    q.reservation_id,
                    q.approval_id,
                    q.provider_id,
                    q.status AS request_status,
                    r.status AS reservation_status
                FROM provider_requests q
                JOIN reservations r
                    USING (reservation_id)
                WHERE q.request_id=?
                  AND q.request_id='sim-' || q.approval_id
                  AND r.approval_id=q.approval_id
                  AND r.operation_id='approval-' || q.approval_id
                """,
                (request_id,),
            ).fetchone()

    def _key_reference(self, provider_id, conn):
        row = conn.execute(
            """
            SELECT k.encrypted_key_reference
            FROM provider_api_keys k
            JOIN providers p USING (provider_id)
            WHERE k.provider_id=?
              AND p.is_active=1
              AND p.is_archived=0
              AND p.verified=1
            """,
            (provider_id,),
        ).fetchone()

        if row is None:
            return None

        reference = row[0]

        try:
            return validate_message_id(reference)
        except ProtocolError:
            return None

    def _prepare(self, request):
        payload = request["payload"]
        provider = payload["provider_id"]

        result = self.gateway.reserve_simulation(
            payload["approval_id"],
            task_id=payload["task_id"],
            attempt_id=payload["attempt_id"],
            provider_id=provider,
            model_id=payload["model_id"],
            request_bytes=decode_request(
                payload["request_base64"]
            ),
            amount_kopecks=payload["amount_kopecks"],
            key_reference_lookup=self._key_reference,
        )

        if result.get("reserved") is not True:
            return self._error(
                request, "operation_refused"
            )

        return self._success(
            request,
            {
                "request_id": result["request_id"],
                "state": "reserved",
                "provider_id": provider,
                "reference_id": result["reference_id"],
            },
        )

    def _claim(self, request):
        payload = request["payload"]

        claimed = self.finance._claim_simulation(
            payload["request_id"],
            decode_request(
                payload["request_base64"]
            ),
        )

        if claimed is not True:
            return self._error(
                request, "operation_refused"
            )

        return self._success(
            request,
            {
                "request_id": payload["request_id"],
                "state": "claimed",
            },
        )

    def _finish(self, request):
        payload = request["payload"]
        command = request["command"]

        row = self._operation(
            payload["request_id"]
        )

        if row is None:
            return self._error(
                request, "operation_not_found"
            )

        if command == "settle_metered":
            try:
                result = self.finance.finish_metered_simulation(
                    "settle", row["reservation_id"], row["approval_id"],
                    usage=payload["usage"], confirmed_cost=payload["actual_cost_kopecks"],
                    tariff_version=payload["tariff_version"],
                )
            except ValueError:
                return self._error(request, "operation_refused")
            if result.get("settled"):
                state = "settled"
            elif result.get("uncertain"):
                state = "uncertain"
            else:
                return self._error(request, "operation_refused")
            return self._success(request, {"request_id": row["request_id"], "state": state})

        kind, flag, state = {
            "settle": (
                "settle", "settled", "settled"
            ),
            "release": (
                "release", "released", "released"
            ),
            "uncertain": (
                "mark_uncertain",
                "uncertain",
                "uncertain",
            ),
        }[command]

        result = self.finance._finish_simulation(
            kind,
            row["reservation_id"],
            row["approval_id"],
            cost=payload.get("actual_cost_kopecks"),
        )

        if result.get(flag) is not True:
            return self._error(
                request, "operation_refused"
            )

        return self._success(
            request,
            {
                "request_id": payload["request_id"],
                "state": state,
            },
        )

    def _status(self, request):
        request_id = request["payload"]["request_id"]

        with closing(self.db.connect()) as conn:
            conn.execute("BEGIN")

            row = conn.execute(
                """
                SELECT
                    q.status AS request_status,
                    r.status AS reservation_status
                FROM provider_requests q
                JOIN reservations r
                    USING (reservation_id)
                WHERE q.request_id=?
                  AND q.request_id='sim-' || q.approval_id
                  AND r.approval_id=q.approval_id
                  AND r.operation_id='approval-' || q.approval_id
                """,
                (request_id,),
            ).fetchone()

            if row is None:
                return self._error(
                    request, "operation_not_found"
                )

            pair = (
                row["request_status"],
                row["reservation_status"],
            )

            if pair == ("pending", "reserved"):
                dispatched = (
                    self.finance._simulation_dispatch_day(
                        conn, request_id
                    )
                )

                state = (
                    "claimed"
                    if dispatched is not None
                    else "reserved"
                )

            else:
                state = {
                    ("completed", "settled"): "settled",
                    ("reconciled", "settled"): "settled",
                    ("failed", "released"): "released",
                    ("uncertain", "uncertain"): "uncertain",
                }.get(pair)

            if state is None:
                return self._error(
                    request, "operation_refused"
                )

        return self._success(
            request,
            {
                "request_id": request_id,
                "state": state,
            },
        )

    def _free_command(self, request):
        command, payload = request["command"], request["payload"]
        operation = payload["request_id"]
        if not self.free_scope or self.approval_scope is None or operation != "free-" + self.approval_scope:
            return self._error(request, "operation_not_found")
        if command in {"free_prepare", "free_claim"}:
            prepare = command == "free_prepare"
            adapter = self.free.advance(operation, decode_request(payload["request_base64"]), prepare=prepare)
            if not adapter:
                return self._error(request, "operation_refused")
            state = "reserved" if prepare else "claimed"
            return self._success(request, {"request_id": operation, "state": state, "adapter": adapter})
        else:
            state = self.free.finish(operation, command.removeprefix("free_"),
                                     tokens=payload.get("actual_tokens"), cost=payload.get("actual_cost_kopecks"))
            if state is None:
                return self._error(request, "operation_refused")
        return self._success(request, {"request_id": operation, "state": state})

    def _retry_after(self, request):
        from hashlib import sha256
        from src.provider_catalog import ProviderCatalog

        payload = request["payload"]
        operation = payload["request_id"]
        prefix = "free-" if self.free_scope else "sim-"
        if self.approval_scope is None or operation != prefix + self.approval_scope:
            return self._error(request, "operation_not_found")
        event_id = sha256(("retry-after:" + operation).encode("ascii")).hexdigest()[:32]
        with self.db.transaction() as conn:
            if self.free_scope:
                binding = conn.execute("""SELECT p.provider_id,p.model_id,p.task_id
                    FROM free_permits p JOIN free_quota_operations q USING (operation_id)
                    WHERE p.operation_id=? AND q.state IN ('dispatched','uncertain')""",
                    (operation,),
                ).fetchone()
            else:
                binding = conn.execute("""SELECT provider_id,model_id,task_id FROM provider_requests
                    WHERE request_id=? AND status IN ('pending','uncertain')""", (operation,)).fetchone()
                if self.finance._simulation_dispatch_day(conn, operation) is None:
                    binding = None
            if binding is None or conn.execute("SELECT 1 FROM audit_events WHERE event_id=?", (event_id,)).fetchone():
                return self._error(request, "operation_refused")
            now = self.db._now_utc()
            ProviderCatalog._record_cooldown(conn, binding["provider_id"], payload["delay_seconds"], now)
            conn.execute("""INSERT INTO audit_events
                (event_id,actor,action,entity_type,entity_id,task_id,result,rejection_reason,
                 financial_date_msk,created_at_utc)
                VALUES (?,'finance_controller','retry_after','model',?,?,'success',?,?,?)""",
                (event_id, binding["model_id"], binding["task_id"], operation,
                 self.db._moscow_date_from_utc(now), now.isoformat()))
            if self.free_scope:
                conn.execute("""UPDATE free_quota_operations SET state='uncertain'
                                 WHERE operation_id=? AND state='dispatched'""", (operation,))
        accepted = self.free_scope
        if not accepted:
            row = self._operation(operation)
            accepted = row is not None and self.finance._finish_simulation(
                "mark_uncertain", row["reservation_id"], row["approval_id"],
            ).get("uncertain") is True
        if not accepted:
            return self._error(request, "operation_refused")
        return self._success(request, {"request_id": operation, "state": "uncertain"})

    def handle_packet(self, packet):
        request = decode_message(packet)

        try:
            command = request["command"]
            if command == "retry_after":
                return self._retry_after(request)
            if command.startswith("free_"):
                return self._free_command(request)
            if self.free_scope:
                return self._error(request, "operation_refused")
            if self.approval_scope is not None:
                field, expected = (
                    ("approval_id", self.approval_scope) if command == "prepare"
                    else ("request_id", "sim-" + self.approval_scope)
                )
                if request["payload"].get(field) != expected:
                    return self._error(request, "operation_not_found" if command != "prepare" else "operation_refused")

            if command == "prepare":
                return self._prepare(request)

            if command == "claim":
                return self._claim(request)

            if command == "status":
                return self._status(request)

            if command in {
                "settle",
                "settle_metered",
                "release",
                "uncertain",
            }:
                return self._finish(request)

            return self._error(
                request, "invalid_request"
            )

        except Exception:
            return self._error(
                request, "controller_unavailable"
            )
