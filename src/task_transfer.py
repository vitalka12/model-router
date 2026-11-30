"""Trusted task transfer wrapper.

The handoff package is advisory. A trusted controller state is re-checked both
when the package is prepared and when another executor accepts it. No request
is executed and no finance state is changed here.
"""

from __future__ import annotations

from contextlib import closing

from src import context_pack
from src.error_tracker import ErrorTracker
from src.shutdown import EmergencyShutdown

MAX_FAILED_ATTEMPTS = 3
_REQUIRED = {
    "task_id", "source_attempt_id", "goal", "complexity_level",
    "recommended_model_id", "catalog_revision", "execution_allowed",
    "paid_requests_allowed", "trust",
}


class TransferDenied(ValueError):
    pass


def _state_value(state):
    if not isinstance(state, dict) or not {"catalog_revision", "stopped", "attempt_count"} <= set(state):
        raise TransferDenied("invalid trusted state")
    revision = state["catalog_revision"]
    count = state["attempt_count"]
    stopped = state["stopped"]
    if type(revision) is not int or revision < 0:
        raise TransferDenied("invalid catalog revision")
    if type(count) is not int or not 0 <= count <= 2**63 - 1:
        raise TransferDenied("invalid attempt count")
    if type(stopped) is not bool:
        raise TransferDenied("invalid shutdown state")
    return revision, stopped, count


def validate_package(package, *, state, model_id=None):
    """Re-check a handoff package before a second executor accepts it."""
    if not isinstance(package, dict) or not _REQUIRED <= set(package):
        raise TransferDenied("invalid transfer package")
    for key in ("task_id", "source_attempt_id", "goal", "complexity_level",
                "recommended_model_id", "trust"):
        if not isinstance(package[key], str) or not package[key].strip():
            raise TransferDenied("invalid transfer package field")
    if type(package["catalog_revision"]) is not int or package["catalog_revision"] < 0:
        raise TransferDenied("invalid transfer package field")
    revision, stopped, count = _state_value(state)
    if stopped:
        raise TransferDenied("emergency_stop")
    if count >= MAX_FAILED_ATTEMPTS:
        raise TransferDenied("attempt_limit")
    if package["catalog_revision"] != revision:
        raise TransferDenied("catalog_changed")
    if model_id is not None and model_id != package["recommended_model_id"]:
        raise TransferDenied("model_mismatch")
    if package["execution_allowed"] is not False or package["paid_requests_allowed"] is not False:
        raise TransferDenied("execution_not_allowed")
    return {"transfer_allowed": True, "target_model_id": package["recommended_model_id"],
            "execution_allowed": False, "paid_requests_allowed": False, "reason": "ready"}


class TaskTransfer:
    def __init__(self, handoff):
        if not callable(getattr(handoff, "plan", None)):
            raise TypeError("handoff with plan() required")
        self.handoff = handoff

    def _state(self, task_id):
        with closing(self.handoff.db.connect()) as conn:
            conn.execute("BEGIN")
            task = conn.execute("SELECT status FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None or task["status"] not in {"pending", "in_progress"}:
                raise TransferDenied("task_unavailable")
            if conn.execute(
                "SELECT 1 FROM task_attempts WHERE task_id=? AND status='pending'", (task_id,)
            ).fetchone():
                raise TransferDenied("attempt_already_pending")
            revision = conn.execute("SELECT revision FROM catalog_revision WHERE id=1").fetchone()[0]
            stopped = EmergencyShutdown.is_stopped_in(conn)
            count = ErrorTracker._count(conn, task_id)
        return {"catalog_revision": revision, "stopped": stopped, "attempt_count": count}

    def prepare(self, task_id, source_attempt_id, *, goal, state=None, model_id=None,
                context_items=None, context_max_tokens=None, **options):
        packet = self.handoff.plan(task_id, source_attempt_id, goal=goal, **options)
        trusted = self._state(task_id) if state is None else state
        result = {"package": packet, **validate_package(packet, state=trusted, model_id=model_id)}
        if context_items is not None or context_max_tokens is not None:
            if context_items is None or context_max_tokens is None:
                raise TransferDenied("incomplete context request")
            if not isinstance(context_items, (list, tuple)):
                raise TransferDenied("invalid context items")
            items = list(context_items)
            if not any(isinstance(item, dict) and item.get("kind") == "goal" for item in items):
                items.insert(0, {"kind": "goal", "text": packet["goal"], "priority": 3})
            try:
                result["context"] = context_pack.pack(items, max_tokens=context_max_tokens)
            except context_pack.ContextError as error:
                raise TransferDenied("context: " + str(error)) from error
        return result

    def accept(self, package, *, state, model_id):
        return validate_package(package, state=state, model_id=model_id)
