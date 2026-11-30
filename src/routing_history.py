"""Controller-owned routing explanations. They carry no execution authority."""

from datetime import timedelta
import json
from uuid import uuid4

from src.approval import ApprovalConflict
from src.database import _validate_utc_datetime
from src.ipc_protocol import validate_message_id
from src.router import TaskRouter


_FIELDS = ("routing_mode", "recommended_model_id", "recommended_provider_id", "reason",
           "catalog_revision", "policy_version", "tariff_version", "projected_cost_kopecks",
           "estimated_cost_kopecks", "max_cost_kopecks", "quota_state", "requires_approval",
           "quality", "speed", "availability")


class RoutingHistory:
    def __init__(self, finance):
        self.finance = finance
        self.db = finance._db

    def recommend(self, query, *, task_id, decision_id=None, **options):
        decision_id = uuid4().hex if decision_id is None else validate_message_id(decision_id)
        if not self.finance._policy_required:
            raise ApprovalConflict("Trusted routing policy required")
        recommendation = TaskRouter(None, self.finance).recommend(query, task_id=task_id, **options)
        detail = {key: recommendation.get(key) for key in _FIELDS}
        for key in ("eligible_candidates", "excluded_candidates"):
            entries = recommendation.get(key, [])
            detail[key] = entries[:128]
            detail[key + "_omitted"] = max(0, len(entries) - 128)
        with self.db.transaction() as conn:
            agent = self.finance._trusted_task_agent(conn, task_id)
            previous = conn.execute("SELECT * FROM routing_decisions WHERE decision_id=?", (decision_id,)).fetchone()
            if previous is not None:
                if previous["task_id"] != task_id or previous["agent_id"] != agent:
                    raise ApprovalConflict("Routing decision identifier already used")
                return {**json.loads(previous["details"]), "decision_id": decision_id}
            detail["routing_mode"] = options.get("mode", "balanced")
            detail["policy_version"] = self.finance._policy_hash
            detail["financial_limits"] = {
                "request": self.finance._per_request_limit,
                "agent": self.finance._agent_limits.get(agent),
                "model": self.finance._model_daily_limits.get(detail["recommended_model_id"]),
                "provider": self.finance._provider_daily_limits.get(detail["recommended_provider_id"]),
                "global_ceiling": 110000,
            }
            now = self.db._now_utc()
            conn.execute("DELETE FROM routing_decisions WHERE created_at_utc < ?",
                         (_validate_utc_datetime(now - timedelta(days=90), "retention"),))
            conn.execute("""DELETE FROM routing_decisions WHERE decision_id IN (
                SELECT decision_id FROM routing_decisions ORDER BY created_at_utc DESC,decision_id DESC
                LIMIT -1 OFFSET 9999)""")
            conn.execute("INSERT INTO routing_decisions VALUES (?,?,?,?,?)",
                         (decision_id, _validate_utc_datetime(now, "decision_time"), task_id, agent,
                          json.dumps(detail, ensure_ascii=True, sort_keys=True)))
        return {**detail, "decision_id": decision_id}

    @staticmethod
    def check_binding(conn, decision_id, task_id, model_id, provider_id, policy_hash):
        validate_message_id(decision_id)
        row = conn.execute("SELECT task_id,details FROM routing_decisions WHERE decision_id=?", (decision_id,)).fetchone()
        if row is None or row["task_id"] != task_id:
            raise ApprovalConflict("Routing decision task mismatch")
        snapshot = json.loads(row["details"])
        if (snapshot["recommended_model_id"], snapshot["recommended_provider_id"], snapshot["policy_version"]) != (
            model_id, provider_id, policy_hash,
        ):
            raise ApprovalConflict("Routing decision binding mismatch")
        return snapshot["tariff_version"]
