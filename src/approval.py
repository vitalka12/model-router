"""Local approval lifecycle and synthetic reservation protocol.

This gateway can reserve a synthetic operation. It has no provider execution API.
"""

import json
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
from uuid import uuid4

from src.finance import validate_identifier, validate_money
from src.paid_policy import PaidPolicy
from src.tariff import calculate_metered_cost
from src.shutdown import EmergencyShutdown


class ApprovalConflict(ValueError):
    pass


class ApprovalGateway:
    def __init__(self, db, finance, *, ttl_seconds=300):
        if finance._db is not db:
            raise ValueError("Gateway and finance must share one transaction database")
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 3600:
            raise ValueError("Invalid approval lifetime")
        self.db, self.finance, self.ttl_seconds = db, finance, ttl_seconds

    @staticmethod
    def _load(conn, approval_id):
        row = conn.execute(
            """SELECT a.*, b.attempt_id, b.catalog_revision, b.financial_date_msk,
                      b.submitted_at_utc, b.invalidated_at_utc, aa.agent_id, aa.policy_hash
               FROM approvals AS a JOIN approval_bindings AS b USING (approval_id)
               LEFT JOIN approval_agents AS aa USING (approval_id)
               WHERE a.approval_id=?""",
            (approval_id,),
        ).fetchone()
        if row is None:
            raise KeyError("approval")
        return row

    @staticmethod
    def _binding_valid(conn, row):
        revision = conn.execute("SELECT revision FROM catalog_revision WHERE id=1").fetchone()[0]
        attempt = conn.execute(
            """SELECT 1 FROM task_attempts AS a JOIN tasks AS t USING (task_id)
               JOIN model_registry AS m ON m.model_id=a.model_id AND m.provider_id=a.provider_id
               JOIN providers AS p ON p.provider_id=a.provider_id
               WHERE a.attempt_id=? AND a.task_id=? AND a.model_id=? AND a.provider_id=?
                 AND a.status='pending' AND t.status IN ('pending','in_progress')
                 AND m.is_active=1 AND m.is_archived=0 AND m.verified=1
                 AND p.is_active=1 AND p.is_archived=0 AND p.verified=1""",
            (row["attempt_id"], row["task_id"], row["model_id"], row["provider_id"]),
        ).fetchone()
        return revision == row["catalog_revision"] and attempt is not None

    @staticmethod
    def _available(budget):
        return max(0, min(budget["available_kopecks"],
                          110000 - budget["spent_kopecks"] - budget["reserved_kopecks"]))

    def _state(self, conn, row, now, day, *, persist=False):
        status = row["status"]
        if status in {"used", "rejected", "expired"}:
            return status
        if row["invalidated_at_utc"] is not None:
            return "invalidated"
        if now >= datetime.fromisoformat(row["expires_at_utc"]) or day != row["financial_date_msk"]:
            if persist:
                conn.execute("UPDATE approvals SET status='expired' WHERE approval_id=?", (row["approval_id"],))
            return "expired"
        if not self._binding_valid(conn, row):
            if persist:
                conn.execute(
                    "UPDATE approval_bindings SET invalidated_at_utc=? WHERE approval_id=?",
                    (now.isoformat(), row["approval_id"]),
                )
            return "invalidated"
        return "created" if status == "pending" and row["submitted_at_utc"] is None else status

    def _audit(self, conn, approval_id, actor, action, now, day):
        conn.execute(
            """INSERT INTO audit_events
               (event_id, actor, action, entity_type, entity_id, result, financial_date_msk, created_at_utc)
               VALUES (?, ?, ?, 'approval', ?, 'success', ?, ?)""",
            (uuid4().hex, actor, action, approval_id, day, now.isoformat()),
        )

    def create(self, *, task_id, attempt_id, provider_id, model_id, request_bytes, max_cost_kopecks, estimated_usage=None, expected_tariff_version=None, decision_id=None):
        for field, value in (("task_id", task_id), ("attempt_id", attempt_id),
                             ("provider_id", provider_id), ("model_id", model_id)):
            validate_identifier(value, field)
        validate_money(max_cost_kopecks)
        digest = self._digest(request_bytes)
        approval_id = uuid4().hex
        with self.db.transaction() as conn:
            budget, now = self.finance._budget_snapshot(conn)
            day = budget["financial_date_msk"]
            if (EmergencyShutdown.is_stopped_in(conn) or budget["clock_rollback_detected"]
                    or budget["financial_lock_active"] or not PaidPolicy.is_enabled_in(conn)
                    or max_cost_kopecks > self._available(budget)):
                raise ApprovalConflict("Approval unavailable")
            revision = conn.execute("SELECT revision FROM catalog_revision WHERE id=1").fetchone()[0]
            binding = dict(attempt_id=attempt_id, task_id=task_id, model_id=model_id,
                           provider_id=provider_id, catalog_revision=revision)
            if (not self._binding_valid(conn, binding)
                    or conn.execute("SELECT 1 FROM free_permits WHERE attempt_id=?", (attempt_id,)).fetchone()):
                raise ApprovalConflict("Attempt unavailable")
            tariff = conn.execute(
                """SELECT version,rates,multiplier FROM metered_tariffs
                   WHERE model_id=? ORDER BY version DESC LIMIT 1""", (model_id,),
            ).fetchone()
            estimate = None
            if decision_id is not None:
                from src.routing_history import RoutingHistory
                expected_tariff_version = RoutingHistory.check_binding(
                    conn, decision_id, task_id, model_id, provider_id, self.finance._policy_hash,
                )
            if expected_tariff_version is not None:
                if tariff is not None:
                    current_version = "metered:" + str(tariff["version"])
                else:
                    active = conn.execute("""SELECT tariff_id FROM model_tariffs
                        WHERE model_id=? AND effective_at_utc<=? ORDER BY effective_at_utc DESC LIMIT 1""",
                        (model_id, now.isoformat())).fetchone()
                    current_version = "legacy:" + active[0] if active else None
                if expected_tariff_version != current_version:
                    raise ApprovalConflict("Tariff version changed")
            if tariff is not None:
                if estimated_usage is None:
                    raise ApprovalConflict("Metered usage required")
                estimate = calculate_metered_cost(json.loads(tariff["rates"]), estimated_usage, tariff["multiplier"])
                if estimate != max_cost_kopecks:
                    raise ApprovalConflict("Metered estimate does not match maximum")
            elif estimated_usage is not None:
                raise ApprovalConflict("Metered tariff unavailable")
            conn.execute(
                """INSERT INTO approvals
                   (approval_id,task_id,request_content_hash,provider_id,model_id,max_cost_kopecks,expires_at_utc,created_at_utc)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (approval_id, task_id, digest, provider_id, model_id, max_cost_kopecks,
                 (now + timedelta(seconds=self.ttl_seconds)).isoformat(), now.isoformat()),
            )
            conn.execute(
                """INSERT INTO approval_bindings
                   (approval_id,task_id,attempt_id,catalog_revision,financial_date_msk) VALUES (?,?,?,?,?)""",
                (approval_id, task_id, attempt_id, revision, day),
            )
            if tariff is not None:
                conn.execute("INSERT INTO approval_metering VALUES (?,?,?)",
                             (approval_id, tariff["version"], json.dumps(estimated_usage, sort_keys=True)))
            agent = self.finance._trusted_task_agent(conn, task_id)
            if agent is not None:
                conn.execute("INSERT INTO approval_agents VALUES (?,?,?)",
                             (approval_id, agent, self.finance._policy_hash))
            if decision_id is not None:
                conn.execute("INSERT INTO routing_decision_links(decision_id,approval_id) VALUES (?,?)",
                             (decision_id, approval_id))
            self._audit(conn, approval_id, "finance_controller", "approval_create", now, day)
        return approval_id

    def submit(self, approval_id):
        with self.db.transaction() as conn:
            row = self._load(conn, approval_id)
            budget, now = self.finance._budget_snapshot(conn)
            day = budget["financial_date_msk"]
            state = self._state(conn, row, now, day, persist=True)
            if state != "created":
                return state
            conn.execute("UPDATE approval_bindings SET submitted_at_utc=? WHERE approval_id=?", (now.isoformat(), approval_id))
            self._audit(conn, approval_id, "finance_controller", "approval_submit", now, day)
            return "pending"

    def decide(self, approval_id, decision):
        if decision not in {"approved", "rejected"}:
            raise ValueError("Invalid decision")
        with self.db.transaction() as conn:
            row = self._load(conn, approval_id)
            budget, now = self.finance._budget_snapshot(conn)
            day = budget["financial_date_msk"]
            state = self._state(conn, row, now, day, persist=True)
            if state != "pending":
                return "unchanged"
            if decision == "approved" and (
                EmergencyShutdown.is_stopped_in(conn) or budget["financial_lock_active"]
                or budget["clock_rollback_detected"] or not PaidPolicy.is_enabled_in(conn)
                or row["max_cost_kopecks"] > self._available(budget)
            ):
                return "blocked"
            conn.execute("UPDATE approvals SET status=? WHERE approval_id=?", (decision, approval_id))
            self._audit(conn, approval_id, "owner", "approval_" + decision, now, day)
            return decision

    def get_approval_status(self, approval_id):
        with closing(self.db.connect()) as conn:
            conn.execute("BEGIN")
            row = self._load(conn, approval_id)
            budget, now = self.finance._budget_snapshot(conn)
            count = conn.execute(
                "SELECT COUNT(*) FROM task_attempts WHERE task_id=? AND attempt_id<>?",
                (row["task_id"], row["attempt_id"]),
            ).fetchone()[0]
            failures = conn.execute(
                "SELECT COUNT(*) FROM task_attempts WHERE task_id=? AND status='failed'",
                (row["task_id"],),
            ).fetchone()[0]
            return {
                "approval_id": approval_id, "task_id": row["task_id"], "attempt_id": row["attempt_id"],
                "provider_id": row["provider_id"], "model_id": row["model_id"],
                "max_cost_kopecks": row["max_cost_kopecks"],
                "available_kopecks": self._available(budget),
                "previous_attempts": count,
                "reason": "previous_attempt_failures" if failures else "paid_candidate",
                "status": self._state(conn, row, now, budget["financial_date_msk"]),
            }

    @staticmethod
    def _digest(request_bytes):
        if not isinstance(request_bytes, bytes) or not 1 <= len(request_bytes) <= 1048576:
            raise ValueError("Invalid request size")
        return sha256(request_bytes).hexdigest()

    def reserve_simulation(self, approval_id, *, task_id, attempt_id, provider_id, model_id,
                           request_bytes, amount_kopecks, key_reference_lookup=None):
        digest = self._digest(request_bytes)
        validate_money(amount_kopecks)
        with self.db.transaction() as conn:
            row = self._load(conn, approval_id)
            budget, now = self.finance._budget_snapshot(conn)
            day = budget["financial_date_msk"]
            state = self._state(conn, row, now, day, persist=True)
            if state != "approved":
                return {"reserved": False, "reason": state}
            if not PaidPolicy.is_enabled_in(conn):
                return {"reserved": False, "reason": "paid_requests_disabled"}
            if (task_id, attempt_id, provider_id, model_id, amount_kopecks) != (
                row["task_id"], row["attempt_id"], row["provider_id"], row["model_id"], row["max_cost_kopecks"]
            ) or not compare_digest(digest, row["request_content_hash"]):
                return {"reserved": False, "reason": "binding_mismatch"}
            if EmergencyShutdown.is_stopped_in(conn):
                return {"reserved": False, "reason": "emergency_stop"}
            if conn.execute(
                """SELECT 1 FROM approval_bindings b JOIN approvals a USING (approval_id)
                   WHERE b.attempt_id=? AND a.status='used'""",
                (row["attempt_id"],),
            ).fetchone():
                return {"reserved": False, "reason": "attempt_already_used"}
            if amount_kopecks > self._available(budget):
                return {"reserved": False, "reason": "insufficient_budget"}
            if conn.execute("SELECT 1 FROM provider_cooldowns WHERE provider_id=? AND until_utc>?",
                            (provider_id, now.isoformat())).fetchone():
                return {"reserved": False, "reason": "provider_cooldown"}
            scope_reason = self.finance._approval_limit_reason(conn, row, amount_kopecks, day)
            if scope_reason is not None:
                return {"reserved": False, "reason": scope_reason}
            reference = None
            if key_reference_lookup is not None:
                reference = key_reference_lookup(provider_id, conn)
                if reference is None:
                    return {"reserved": False, "reason": "key_unavailable"}
            result = self.finance._reserve_in(
                conn, amount_kopecks, task_id, "approval-" + approval_id, approval_id=approval_id
            )
            if result["reserved"]:
                conn.execute("UPDATE approvals SET status='used', used_at_utc=? WHERE approval_id=?",
                             (now.isoformat(), approval_id))
                request_id = "sim-" + approval_id
                conn.execute(
                    """INSERT INTO provider_requests
                       (request_id, task_id, reservation_id, approval_id, request_content_hash,
                        provider_id, model_id, max_cost_kopecks, created_at_utc)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (request_id, task_id, result["reservation_id"], approval_id, digest,
                     provider_id, model_id, amount_kopecks, now.isoformat()),
                )
                conn.execute("UPDATE routing_decision_links SET operation_id=? WHERE approval_id=?",
                             (request_id, approval_id))
                self._audit(conn, approval_id, "finance_controller", "approval_used", now, day)
                result = {**result, "request_id": request_id}
                if reference is not None:
                    result["reference_id"] = reference
            return {**result, "execution_allowed": False}
