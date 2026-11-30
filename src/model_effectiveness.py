"""Persistent model effectiveness statistics."""

from contextlib import closing
from src.finance import validate_identifier


class ModelEffectiveness:
    def __init__(self, db):
        self.db = db

    def get_model_effectiveness(self, model_id=None):
        if model_id is not None:
            validate_identifier(model_id, "model_id")

        with closing(self.db.connect()) as c:
            c.execute("BEGIN")

            sql = """
                SELECT
                    m.model_id,
                    m.provider_id,
                    COUNT(a.attempt_id) AS total,
                    SUM(CASE WHEN a.status='success'
                        THEN 1 ELSE 0 END) AS successful,
                    SUM(CASE WHEN a.status='failed'
                        THEN 1 ELSE 0 END) AS failed,
                    SUM(CASE WHEN a.status='pending'
                        THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN a.status='blocked'
                        THEN 1 ELSE 0 END) AS blocked,
                    AVG(CASE
                        WHEN a.status IN ('success','failed')
                        AND a.finished_at_utc IS NOT NULL
                        AND julianday(a.finished_at_utc)
                            >= julianday(a.started_at_utc)
                        THEN (
                            julianday(a.finished_at_utc)
                            - julianday(a.started_at_utc)
                        ) * 86400
                        ELSE NULL
                    END) AS avg_seconds
                FROM model_registry m
                LEFT JOIN task_attempts a
                    ON a.model_id=m.model_id
                    AND a.provider_id=m.provider_id
            """

            params = ()

            if model_id is not None:
                sql += " WHERE m.model_id=?"
                params = (model_id,)

            sql += """
                GROUP BY m.model_id, m.provider_id
                ORDER BY m.model_id
            """

            rows = c.execute(sql, params).fetchall()

            if model_id is not None and not rows:
                raise KeyError("model")

            results = []

            for row in rows:
                completed = row[3] + row[4]

                results.append({
                    "model_id": row[0],
                    "provider_id": row[1],
                    "total_attempts": row[2],
                    "successful_attempts": row[3],
                    "failed_attempts": row[4],
                    "pending_attempts": row[5],
                    "blocked_attempts": row[6],
                    "completed_attempts": completed,
                    "success_rate_percent": (
                        round(row[3] * 100 / completed, 2)
                        if completed else None
                    ),
                    "average_duration_seconds": (
                        round(row[7], 2)
                        if row[7] is not None else None
                    ),
                    "sufficient_sample": completed >= 10,
                })

            return {
                "models": results,
                "count": len(results),
                "minimum_sample": 10,
                "source": "local_attempt_history",
                "paid_requests_allowed": False,
            }
