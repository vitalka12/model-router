"""Stage 06 MCP routing and lifecycle tools."""

import hashlib
from contextlib import closing

from src.database import _validate_utc_datetime
from src.finance import validate_identifier
from src.router import TaskRouter
from src.classifier import TaskClassifier
from src.attempt_manager import AttemptManager
from src.error_tracker import ErrorTracker
from src.loop_detector import LoopDetector
from src.escalation import EscalationManager
from src.model_effectiveness import ModelEffectiveness
from src.shutdown import EmergencyShutdown


def register_routing_tools(mcp, config, finance):
    db = finance._db

    attempts = AttemptManager(db)
    errors = ErrorTracker(db)
    loops = LoopDetector(db)
    escalation = EscalationManager(db)
    effectiveness = ModelEffectiveness(db)
    router = TaskRouter(config, finance)

    def safe_result(result):
        return {
            **result,
            "execution_allowed": False,
            "paid_requests_allowed": False,
        }

    @mcp.tool()
    def route_task(
        task_id: str,
        query: str,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        reasoning_tokens: int = 0,
        capabilities: list[str] | None = None,
    ) -> dict:
        """Register a task and recommend a model without executing it."""

        validate_identifier(task_id, "task_id")

        if not isinstance(query, str) or not query.strip():
            raise ValueError("Invalid query")

        if len(query) > 200000:
            raise ValueError("Query too large")

        tokens = [
            input_tokens,
            output_tokens,
            cache_read_tokens,
            cache_write_tokens,
            reasoning_tokens,
        ]

        if any(
            type(v) is not int or not 0 <= v <= 2**63-1
            for v in tokens
        ):
            raise ValueError("Invalid token bounds")

        if input_tokens <= 0 or output_tokens <= 0:
            raise ValueError("Positive token bounds required")

        capabilities = capabilities or []

        if len(capabilities) > 32:
            raise ValueError("Too many capabilities")

        for capability in capabilities:
            validate_identifier(capability, "capability")

        digest = hashlib.sha256(
            query.encode("utf-8")
        ).hexdigest()

        classification = TaskClassifier().classify(query)

        with db.transaction() as c:
            if EmergencyShutdown.is_stopped_in(c):
                return safe_result({
                    "task_id": task_id,
                    "routing_blocked": True,
                    "recommended_model_id": None,
                    "reason": "emergency_stop",
                })
            old = c.execute(
                """SELECT user_query_hash, status
                   FROM tasks WHERE task_id=?""",
                (task_id,),
            ).fetchone()

            if old is not None:
                if old[0] != digest:
                    raise ValueError("task_id_conflict")

                if old[1] not in ("pending", "in_progress"):
                    return safe_result({
                        "task_id": task_id,
                        "task_status": old[1],
                        "routing_blocked": True,
                        "recommended_model_id": None,
                    })
            else:
                now = db._now_utc()
                timestamp = _validate_utc_datetime(now, "now")

                c.execute(
                    """INSERT INTO tasks (
                        task_id,
                        user_query_hash,
                        complexity_level,
                        status,
                        financial_date_msk,
                        created_at_utc,
                        updated_at_utc
                    ) VALUES (?, ?, ?, 'pending', ?, ?, ?)""",
                    (
                        task_id,
                        digest,
                        classification["complexity_level"],
                        db._moscow_date_from_utc(now),
                        timestamp,
                        timestamp,
                    ),
                )

        state = loops.check_loop(task_id)

        if state["routing_blocked"]:
            return safe_result({
                **state,
                "recommended_model_id": None,
            })

        result = router.recommend(
            query,
            tokens=tokens,
            capabilities=tuple(capabilities),
            task_id=task_id,
        )

        with db.transaction() as c:
            if EmergencyShutdown.is_stopped_in(c):
                return safe_result({
                    "task_id": task_id,
                    "routing_blocked": True,
                    "recommended_model_id": None,
                    "reason": "emergency_stop",
                })
            task = c.execute(
                "SELECT status FROM tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()

            if (
                task is None
                or task[0] not in ("pending", "in_progress")
                or ErrorTracker._count(c, task_id) >= 3
            ):
                return safe_result({
                    "task_id": task_id,
                    "routing_blocked": True,
                    "recommended_model_id": None,
                })

            now = _validate_utc_datetime(db._now_utc(), "now")

            c.execute(
                """UPDATE tasks
                   SET recommended_model_id=?, updated_at_utc=?
                   WHERE task_id=?""",
                (
                    result.get("recommended_model_id"),
                    now,
                    task_id,
                ),
            )

        return safe_result({
            **result,
            "task_id": task_id,
            "loop_warning": state["loop_detected"],
        })

    @mcp.tool()
    def start_attempt(
        task_id: str,
        attempt_id: str,
        model_id: str | None = None,
        provider_id: str | None = None,
    ) -> dict:
        """Record an attempt. Does not authorize model execution."""
        return safe_result(
            attempts.start_attempt(
                task_id, attempt_id, model_id, provider_id
            )
        )

    @mcp.tool()
    def record_error(
        task_id: str,
        attempt_id: str,
        error_type: str,
        message_hash: str,
    ) -> dict:
        """Record a hashed error without storing raw error messages."""
        return safe_result(
            errors.record_error(
                task_id, attempt_id, error_type, message_hash
            )
        )

    @mcp.tool()
    def check_loop(task_id: str) -> dict:
        """Check repeated errors and routing restrictions."""
        return safe_result(loops.check_loop(task_id))

    @mcp.tool()
    def check_escalation(task_id: str) -> dict:
        """Recommend escalation without authorizing it."""
        return safe_result(
            escalation.check_escalation(task_id)
        )

    @mcp.tool()
    def register_success(task_id: str, attempt_id: str) -> dict:
        """Register a self-reported successful attempt."""
        return safe_result(
            attempts.register_success(task_id, attempt_id)
        )

    @mcp.tool()
    def get_task_history(task_id: str, limit: int = 100) -> dict:
        """Read bounded task history without raw queries or secrets."""

        validate_identifier(task_id, "task_id")

        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Invalid history limit")

        with closing(db.connect()) as c:
            c.execute("BEGIN")

            task = c.execute(
                """SELECT task_id, complexity_level,
                          recommended_model_id, status,
                          created_at_utc, updated_at_utc
                   FROM tasks WHERE task_id=?""",
                (task_id,),
            ).fetchone()

            if task is None:
                return safe_result({
                    "task": None,
                    "reason": "task_not_found",
                    "attempts": [],
                    "errors": [],
                    "failed_attempts": 0,
                    "attempts_truncated": False,
                    "errors_truncated": False,
                    "source": "self_reported_local_history",
                })

            attempt_rows = c.execute(
                """SELECT attempt_id, model_id, provider_id,
                          status, started_at_utc, finished_at_utc
                   FROM task_attempts WHERE task_id=?
                   ORDER BY started_at_utc DESC, attempt_id
                   LIMIT ?""",
                (task_id, limit + 1),
            ).fetchall()

            error_rows = c.execute(
                """SELECT error_id, attempt_id, error_type,
                          message_hash, created_at_utc
                   FROM task_errors WHERE task_id=?
                   ORDER BY created_at_utc DESC, error_id
                   LIMIT ?""",
                (task_id, limit + 1),
            ).fetchall()

            return safe_result({
                "task": dict(task),
                "attempts": [
                    dict(row) for row in attempt_rows[:limit]
                ],
                "errors": [
                    dict(row) for row in error_rows[:limit]
                ],
                "failed_attempts": ErrorTracker._count(c, task_id),
                "attempts_truncated": len(attempt_rows) > limit,
                "errors_truncated": len(error_rows) > limit,
                "source": "self_reported_local_history",
            })

    @mcp.tool()
    def get_model_effectiveness(
        model_id: str | None = None,
    ) -> dict:
        """Read self-reported model effectiveness statistics."""
        return safe_result({
            **effectiveness.get_model_effectiveness(model_id),
            "independently_verified": False,
        })
