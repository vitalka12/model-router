"""Offline handoff packages. Planning grants no execution authority."""

from contextlib import closing
from hashlib import sha256
import json

from src import token_budget
from src.attempt_manager import AttemptManager
from src.error_tracker import ErrorTracker
from src.finance import validate_identifier
from src.memory_adapter import _SECRET
from src.router import TaskRouter
from src.shutdown import EmergencyShutdown


_MAX_PACKAGE_BYTES = 16384
_FRAMING_ALLOWANCE = 128
_MAX_ITEMS = 32


class HandoffDenied(ValueError):
    pass


class TaskHandoff:
    def __init__(self, config, finance, memory):
        self.finance = finance
        self.db = finance._db
        self.router = TaskRouter(config, finance)
        self.attempts = AttemptManager(self.db)
        self.memory = memory

    @staticmethod
    def _size(package):
        return len(json.dumps(package, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    @staticmethod
    def _text(value, maximum):
        if (not isinstance(value, str) or not value.strip() or len(value) > maximum
                or len(value.encode("utf-8")) > maximum or _SECRET.search(value)):
            raise HandoffDenied("invalid_or_sensitive_handoff_text")
        return value

    @staticmethod
    def _check_available(conn, task_id):
        if EmergencyShutdown.is_stopped_in(conn):
            raise HandoffDenied("emergency_stop")
        if ErrorTracker._count(conn, task_id) >= 3:
            raise HandoffDenied("attempt_limit")
        task = conn.execute(
            "SELECT user_query_hash, complexity_level, status FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        if task is None or task["status"] not in {"pending", "in_progress"} or not task["complexity_level"]:
            raise HandoffDenied("task_unavailable")
        if conn.execute("SELECT 1 FROM task_attempts WHERE task_id=? AND status='pending'", (task_id,)).fetchone():
            raise HandoffDenied("attempt_already_pending")
        return task

    def plan(self, task_id, source_attempt_id, *, goal, completed_actions=(), remaining_actions=(),
             artifacts=(), output_tokens=256):
        validate_identifier(task_id, "task_id")
        validate_identifier(source_attempt_id, "source_attempt_id")
        goal = self._text(goal, 4096)
        if type(output_tokens) is not int or not 1 <= output_tokens <= 16384:
            raise HandoffDenied("invalid_output_limit")
        if any(not isinstance(items, (tuple, list)) or len(items) > _MAX_ITEMS
               for items in (completed_actions, remaining_actions, artifacts)):
            raise HandoffDenied("invalid_handoff_items")

        with closing(self.db.connect()) as conn:
            conn.execute("BEGIN")
            task = self._check_available(conn, task_id)
            if sha256(goal.encode("utf-8")).hexdigest() != task["user_query_hash"]:
                raise HandoffDenied("task_goal_mismatch")
            source = self.attempts.handoff_source(conn, task_id, source_attempt_id)
            history = conn.execute(
                """SELECT attempt_id, model_id, status FROM task_attempts
                   WHERE task_id=? ORDER BY started_at_utc DESC, rowid DESC LIMIT ?""",
                (task_id, _MAX_ITEMS + 1),
            ).fetchall()
            errors = conn.execute(
                """SELECT DISTINCT attempt_id, error_type FROM task_errors
                   WHERE task_id=? ORDER BY attempt_id, error_type LIMIT ?""",
                (task_id, _MAX_ITEMS + 1),
            ).fetchall()
            owned_attempts = {row["attempt_id"] for row in history[:_MAX_ITEMS]}
            tried = tuple(row[0] for row in conn.execute(
                "SELECT DISTINCT model_id FROM task_attempts WHERE task_id=? AND model_id IS NOT NULL", (task_id,)
            ))

        packet = {
            "task_id": task_id, "source_attempt_id": source_attempt_id,
            "complexity_level": task["complexity_level"], "goal": goal,
            "previous_attempts": [], "errors": [], "completed_actions": [], "remaining_actions": [],
            "artifacts": [], "reason": "previous_attempt_failed", "recommended_model_id": "",
            "catalog_revision": 0, "truncated": False, "trust": "untrusted",
            "execution_allowed": False, "paid_requests_allowed": False,
        }

        # Reserve room for the selected identifier and revision before asking the router.
        initial_bound = token_budget.estimate_packet_upper_bound(
            packet, framing_tokens=_FRAMING_ALLOWANCE, reserve_tokens=768,
        )
        recommendation = self.router.recommend(
            goal, task_id=task_id, tokens=[initial_bound, output_tokens, 0, 0, 0],
            exclude_model_ids=tried, complexity_level=task["complexity_level"],
        )
        if recommendation.get("requires_approval"):
            raise HandoffDenied("approval_required")
        model_id = recommendation["recommended_model_id"]
        if model_id is None:
            raise HandoffDenied(recommendation["reason"])

        packet["recommended_model_id"] = model_id
        packet["catalog_revision"] = recommendation["catalog_revision"]
        with closing(self.db.connect()) as conn:
            window = conn.execute(
                "SELECT context_window_tokens FROM model_registry WHERE model_id=?", (model_id,)
            ).fetchone()[0]
        limit = min(_MAX_PACKAGE_BYTES, window - output_tokens - _FRAMING_ALLOWANCE)
        if self._size(packet) > limit:
            raise HandoffDenied("context_limit")
        packet["truncated"] = len(history) > _MAX_ITEMS or len(errors) > _MAX_ITEMS

        def add(field, value):
            packet[field].append(value)
            if self._size(packet) > limit:
                packet[field].pop()
                packet["truncated"] = True

        seen_actions = set()
        for field, items in (("remaining_actions", remaining_actions), ("completed_actions", completed_actions)):
            for value in items:
                text = self._text(value, 512)
                key = " ".join(text.split()).casefold()
                if key not in seen_actions:
                    add(field, text)
                    seen_actions.add(key)

        for row in history[:_MAX_ITEMS]:
            add("previous_attempts", dict(row))
        included_attempts = {row["attempt_id"] for row in packet["previous_attempts"]}
        for row in errors[:_MAX_ITEMS]:
            if row["attempt_id"] in included_attempts:
                add("errors", dict(row))
            else:
                packet["truncated"] = True

        seen_artifacts = set()
        for attempt_id, name in artifacts:
            if attempt_id not in owned_attempts:
                raise HandoffDenied("artifact_scope_mismatch")
            self._text(name, 64)
            try:
                item = self.memory.get_text_artifact(task_id.encode(), attempt_id.encode(), name)
            except (ValueError, KeyError):
                raise HandoffDenied("artifact_unavailable_or_invalid") from None
            digest = item["sha256"]
            if digest not in seen_artifacts:
                add("artifacts", {"attempt_id": attempt_id, "name": name, "version": item["version"],
                                  "sha256": digest, "trust": "untrusted"})
                seen_artifacts.add(digest)

        with closing(self.db.connect()) as conn:
            conn.execute("BEGIN")
            self._check_available(conn, task_id)
            if self.attempts.handoff_source(conn, task_id, source_attempt_id) != source:
                raise HandoffDenied("attempt_changed")
            revision = conn.execute("SELECT revision FROM catalog_revision WHERE id=1").fetchone()[0]
            budget, _ = self.finance._budget_snapshot(conn)
            if budget["financial_lock_active"] or budget["clock_rollback_detected"]:
                raise HandoffDenied("financial_lock_or_clock")
            if revision != packet["catalog_revision"]:
                raise HandoffDenied("catalog_changed")
            latest = conn.execute(
                "SELECT attempt_id FROM task_attempts WHERE task_id=? ORDER BY started_at_utc DESC, rowid DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if latest is None or latest[0] != source_attempt_id:
                raise HandoffDenied("attempt_changed")
        bounds = token_budget.disjoint_bounds(
            token_budget.encode_packet(packet).decode("utf-8"), output_tokens,
            framing_tokens=_FRAMING_ALLOWANCE,
        )
        if not token_budget.fits_context(bounds, window):
            raise HandoffDenied("context_limit")
        return packet
