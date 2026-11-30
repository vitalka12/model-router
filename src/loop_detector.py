"""Persistent loop detection without external API calls."""

from contextlib import closing
from src.finance import validate_identifier


class LoopDetector:
    def __init__(self, db):
        self.db = db

    def check_loop(self, task_id):
        validate_identifier(task_id, "task_id")

        with closing(self.db.connect()) as c:
            c.execute("BEGIN")

            task = c.execute(
                "SELECT status FROM tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()

            if task is None:
                raise KeyError("task")

            failed = c.execute(
                """
                SELECT COUNT(*) FROM task_attempts
                WHERE task_id=? AND status='failed'
                """,
                (task_id,),
            ).fetchone()[0]

            repeated = c.execute(
                """
                SELECT error_type, COUNT(DISTINCT attempt_id)
                FROM task_errors
                WHERE task_id=?
                GROUP BY error_type, message_hash
                HAVING COUNT(DISTINCT attempt_id)>=2
                ORDER BY COUNT(DISTINCT attempt_id) DESC,
                         error_type
                LIMIT 1
                """,
                (task_id,),
            ).fetchone()

            terminal = task[0] in ("completed", "cancelled")
            loop_detected = repeated is not None and not terminal
            escalation = failed >= 3 and not terminal

            return {
                "task_id": task_id,
                "task_status": task[0],
                "failed_attempts": failed,
                "loop_detected": loop_detected,
                "repeated_error_type": (
                    repeated[0] if repeated else None
                ),
                "repeated_attempts": (
                    repeated[1] if repeated else 0
                ),
                "escalation_required": escalation,
                "routing_blocked": (
                    escalation
                    or terminal
                    or task[0] == "blocked"
                ),
                "execution_allowed": False,
                "paid_requests_allowed": False,
            }
