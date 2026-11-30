"""Trusted controller lifecycle for synthetic free requests."""

from hmac import compare_digest
from uuid import uuid4

from src.approval import ApprovalConflict
from src.database import validate_money
from src.ipc_protocol import request_digest, validate_identifier
from src.shutdown import EmergencyShutdown
from src.model_adapters import validate_responses_request


class FreeExecution:
    def __init__(self, gateway):
        self.gateway = gateway
        self.finance = gateway.finance
        self.db = gateway.db
        self.quota = gateway.finance.free_quota

    def _agent_available(self, conn, agent, tokens, now):
        rules = self.finance._free_agent_rules.get(agent)
        if rules is None:
            return False
        for period, (requests, token_limit) in rules.items():
            left_requests, left_tokens = requests - 1, token_limit - tokens
            entries = conn.execute(
                """SELECT q.reserved_tokens,q.actual_tokens FROM free_permits p
                   JOIN free_quota_operations q USING (operation_id)
                   WHERE p.agent_id=? AND (q.state IN ('held','dispatched','uncertain')
                         OR (q.state='used' AND q.created_at>=?))""",
                (agent, self.quota._window(period, now)),
            )
            for reserved, actual in entries:
                left_requests -= 1
                left_tokens -= reserved if actual is None else actual
                if min(left_requests, left_tokens) < 0:
                    return False
            if min(left_requests, left_tokens) < 0:
                return False
        return True

    def issue(self, *, task_id, attempt_id, model_id, provider_id, request_bytes, token_limit, expected_tariff_version=None, decision_id=None):
        """Issue from trusted task context. No IPC command exposes issuance."""
        for identifier in (task_id, attempt_id, model_id, provider_id):
            validate_identifier(identifier)
        validate_money(token_limit)
        digest = request_digest(request_bytes)
        permit = uuid4().hex
        operation = "free-" + permit
        with self.db.transaction() as conn:
            budget, now = self.finance._budget_snapshot(conn)
            agent = self.finance._trusted_task_agent(conn, task_id)
            binding = {"task_id": task_id, "attempt_id": attempt_id, "model_id": model_id,
                       "provider_id": provider_id, "catalog_revision": conn.execute(
                           "SELECT revision FROM catalog_revision WHERE id=1",
                       ).fetchone()[0]}
            tariff = self.quota._confirmed_free(conn, model_id)
            if decision_id is not None:
                from src.routing_history import RoutingHistory
                expected_tariff_version = RoutingHistory.check_binding(
                    conn, decision_id, task_id, model_id, provider_id, self.finance._policy_hash,
                )
            if expected_tariff_version is not None and tariff != expected_tariff_version:
                raise ApprovalConflict("Tariff version changed")
            provider = conn.execute("SELECT COALESCE(api_protocol,protocol),base_url FROM providers WHERE provider_id=?",
                                    (provider_id,)).fetchone()
            if provider is None or provider[0] not in {"builtin", "openai_responses"}:
                raise ApprovalConflict("Unsupported synthetic adapter")
            if provider[0] == "openai_responses":
                model_id_row = conn.execute("SELECT api_model_id,max_output_tokens FROM model_registry WHERE model_id=?",
                                            (model_id,)).fetchone()
                if model_id_row is None:
                    raise ApprovalConflict("Unknown Responses model")
                body = validate_responses_request(request_bytes, provider[1], model_id_row[0])
                output_limit = body["max_output_tokens"]
                if (output_limit > model_id_row["max_output_tokens"]
                        or len(body["input"].encode("utf-8")) + output_limit > token_limit):
                    raise ApprovalConflict("Responses token bounds exceed permit")

            model = conn.execute("SELECT context_window_tokens FROM model_registry WHERE model_id=?",
                                 (model_id,)).fetchone()
            if (not agent or not tariff or budget["financial_lock_active"] or budget["clock_rollback_detected"]
                    or model is None or model[0] is None or not len(request_bytes) <= token_limit <= model[0]
                    or not self.finance.agent_can_select(agent, model_id, provider_id)
                    or not self._agent_available(conn, agent, token_limit, int(now.timestamp()))
                    or not self.gateway._binding_valid(conn, binding)
                    or conn.execute("SELECT 1 FROM approval_bindings WHERE attempt_id=?", (attempt_id,)).fetchone()
                    or conn.execute("SELECT 1 FROM free_permits WHERE attempt_id=?", (attempt_id,)).fetchone()
                    or not self.quota._reserve_in(conn, operation, model_id, token_limit)):
                raise ApprovalConflict("Free execution unavailable")
            conn.execute("""INSERT INTO free_permits
                (permit_id,operation_id,task_id,agent_id,attempt_id,model_id,provider_id,
                 policy_hash,tariff_version,catalog_revision,request_hash,expires)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (permit, operation, task_id, agent, attempt_id, model_id, provider_id,
                 self.finance._policy_hash, tariff, binding["catalog_revision"], digest,
                 int(now.timestamp()) + self.gateway.ttl_seconds))
            if decision_id is not None:
                conn.execute("INSERT INTO routing_decision_links(decision_id,operation_id) VALUES (?,?)",
                             (decision_id, operation))
        return permit

    def advance(self, operation, request_bytes, *, prepare):
        digest = request_digest(request_bytes)
        with self.db.transaction() as conn:
            row = conn.execute("""SELECT p.*,q.state FROM free_permits p
                JOIN free_quota_operations q USING (operation_id) WHERE operation_id=?""", (operation,)).fetchone()
            if row is None or row["state"] != "held" or row["prepared"] != int(not prepare):
                return False
            budget, now = self.finance._budget_snapshot(conn)
            if (EmergencyShutdown.is_stopped_in(conn) or budget["clock_rollback_detected"]
                    or budget["financial_lock_active"] or int(now.timestamp()) >= row["expires"]
                    or row["policy_hash"] != self.finance._policy_hash
                    or self.finance._task_agents.get(row["task_id"]) != row["agent_id"]
                    or not compare_digest(digest, row["request_hash"])
                    or conn.execute("SELECT 1 FROM provider_cooldowns WHERE provider_id=? AND until_utc>?",
                                    (row["provider_id"], now.isoformat())).fetchone()
                    or row["tariff_version"] != self.quota._confirmed_free(conn, row["model_id"])
                    or not self.gateway._binding_valid(conn, row)):
                return False
            if prepare:
                conn.execute("UPDATE free_permits SET prepared=1 WHERE operation_id=?", (operation,))
            else:
                conn.execute("""UPDATE free_quota_operations SET state='dispatched',created_at=?
                               WHERE operation_id=?""", (int(now.timestamp()), operation))
            return conn.execute(
                "SELECT COALESCE(api_protocol,protocol) FROM providers WHERE provider_id=?", (row["provider_id"],),
            ).fetchone()[0]

    def finish(self, operation, action, *, tokens=None, cost=None):
        with self.db.transaction() as conn:
            row = conn.execute("""SELECT q.state,q.actual_tokens,q.reserved_tokens FROM free_quota_operations q
                JOIN free_permits p USING (operation_id) WHERE operation_id=?""", (operation,)).fetchone()
            if row is None:
                return None
            if action == "release" and row["state"] in {"held", "released"}:
                state = "released"
            elif action == "uncertain" and row["state"] in {"dispatched", "uncertain"}:
                state = "uncertain"
            elif action == "settle":
                validate_money(tokens, allow_zero=True)
                validate_money(cost, allow_zero=True)
                if row["state"] == "used":
                    return "settled" if cost == 0 and tokens == row["actual_tokens"] else None
                if row["state"] not in {"dispatched", "uncertain"}:
                    return None
                state = "used" if cost == 0 and tokens <= row["reserved_tokens"] else "uncertain"
            else:
                return None
            conn.execute("UPDATE free_quota_operations SET state=?,actual_tokens=? WHERE operation_id=?",
                         (state, tokens if state == "used" else None, operation))
            return "settled" if state == "used" else state

    def recover(self, permit):
        operation = "free-" + permit
        if self.finish(operation, "release") is None:
            self.finish(operation, "uncertain")
