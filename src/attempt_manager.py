"""Persistent attempt lifecycle management."""

from src.database import _validate_utc_datetime
from src.finance import validate_identifier
from src.error_tracker import ErrorTracker


class AttemptManager:
    def __init__(self, db):
        self.db = db

    def start_attempt(
        self, task_id, attempt_id,
        model_id=None, provider_id=None
    ):
        validate_identifier(task_id, "task_id")
        validate_identifier(attempt_id, "attempt_id")

        if (model_id is None) != (provider_id is None):
            raise ValueError("model and provider required together")

        if model_id is not None:
            validate_identifier(model_id, "model_id")
            validate_identifier(provider_id, "provider_id")

        from src.shutdown import EmergencyShutdown

        with self.db.transaction() as c:
            if EmergencyShutdown.is_stopped_in(c):
                return {
                    "created": False,
                    "reason": "emergency_stop",
                    "execution_allowed": False,
                }
            task = c.execute(
                "SELECT status FROM tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()

            if task is None:
                raise KeyError("task")

            old = c.execute(
                """SELECT task_id, model_id, provider_id, status
                   FROM task_attempts WHERE attempt_id=?""",
                (attempt_id,),
            ).fetchone()

            if old is not None:
                if tuple(old)[:3] != (
                    task_id, model_id, provider_id
                ):
                    raise ValueError("attempt_id_conflict")

                return {
                    "created": False,
                    "deduplicated": True,
                    "attempt_id": attempt_id,
                    "status": old[3],
                    "execution_allowed": False,
                }

            failed = ErrorTracker._count(c, task_id)

            if failed >= 3 or task[0] not in (
                "pending", "in_progress"
            ):
                return {
                    "created": False,
                    "reason": "task_blocked_or_terminal",
                    "failed_attempts": failed,
                    "execution_allowed": False,
                }

            pending = c.execute(
                """SELECT 1 FROM task_attempts
                   WHERE task_id=? AND status='pending'""",
                (task_id,),
            ).fetchone()

            if pending:
                return {
                    "created": False,
                    "reason": "attempt_already_pending",
                    "execution_allowed": False,
                }

            now = _validate_utc_datetime(
                self.db._now_utc(), "now"
            )

            c.execute(
                """INSERT INTO task_attempts
                   (attempt_id, task_id, model_id,
                    provider_id, status, started_at_utc)
                   VALUES (?, ?, ?, ?, 'pending', ?)""",
                (attempt_id, task_id, model_id,
                 provider_id, now),
            )

            c.execute(
                """UPDATE tasks
                   SET status='in_progress', updated_at_utc=?
                   WHERE task_id=?""",
                (now, task_id),
            )

            return {
                "created": True,
                "attempt_id": attempt_id,
                "status": "pending",
                "execution_allowed": False,
                "paid_requests_allowed": False,
            }

    @staticmethod
    def handoff_source(connection, task_id, attempt_id):
        row = connection.execute(
            """SELECT model_id, status FROM task_attempts WHERE task_id=? AND attempt_id=?""",
            (task_id, attempt_id),
        ).fetchone()
        if row is None or row["status"] != "failed":
            raise ValueError("handoff_source_unavailable")
        return tuple(row)

    def register_success(self, task_id, attempt_id):
        validate_identifier(task_id, "task_id")
        validate_identifier(attempt_id, "attempt_id")

        with self.db.transaction() as c:
            attempt = c.execute(
                """SELECT status FROM task_attempts
                   WHERE task_id=? AND attempt_id=?""",
                (task_id, attempt_id),
            ).fetchone()

            if attempt is None:
                raise KeyError("attempt")

            if attempt[0] == "success":
                return {
                    "success": True,
                    "deduplicated": True,
                }

            if attempt[0] != "pending":
                raise ValueError("attempt_terminal")

            task = c.execute(
                "SELECT status FROM tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()

            if task is None or task[0] != "in_progress":
                raise ValueError("task_not_in_progress")

            if ErrorTracker._count(c, task_id) >= 3:
                raise ValueError("attempt_limit")

            now = _validate_utc_datetime(
                self.db._now_utc(), "now"
            )

            c.execute(
                """UPDATE task_attempts
                   SET status='success', finished_at_utc=?
                   WHERE attempt_id=?""",
                (now, attempt_id),
            )

            c.execute(
                """UPDATE tasks
                   SET status='completed', updated_at_utc=?
                   WHERE task_id=?""",
                (now, task_id),
            )

            return {
                "success": True,
                "deduplicated": False,
                "attempt_id": attempt_id,
                "task_id": task_id,
            }
