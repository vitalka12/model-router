"""Trusted observations for model quality. Routing weights remain independent."""

from contextlib import closing
import json

from src.database import _validate_utc_datetime, validate_money
from src.finance import validate_identifier


CATEGORIES = frozenset({
    "programming", "debugging", "documents", "data", "mathematics", "logic",
    "writing", "planning", "tools", "structured", "extraction", "long_context",
})
SOURCES = frozenset({"synthetic", "automatic", "expert", "user", "owner"})
SCORES = {"correctness", "completeness", "instruction_adherence"}
COUNTERS = {"errors", "tool_calls", "successful_tools", "corrections", "duration_ms",
            "input_tokens", "output_tokens", "cost_kopecks"}
METRICS = SCORES | COUNTERS | {"rerun_required"}
MINIMUM_SAMPLE = 10


class ModelQuality:
    def __init__(self, db):
        self.db = db

    def record(self, attempt_id, *, source, category, metrics):
        """Called only by trusted controller code, never by a model or executor."""
        validate_identifier(attempt_id, "attempt_id")
        if source not in SOURCES or category not in CATEGORIES or type(metrics) is not dict or not metrics.keys() <= METRICS:
            raise ValueError("Invalid observation")
        details = dict.fromkeys(METRICS)
        details.update(metrics)
        for key, value in details.items():
            if value is None:
                continue
            if key == "rerun_required":
                if type(value) is not bool:
                    raise ValueError("Invalid rerun flag")
            else:
                validate_money(value, allow_zero=True)
                if key in SCORES and value > 100:
                    raise ValueError("Score outside range")
        successful, total = details["successful_tools"], details["tool_calls"]
        if successful is not None and (total is None or successful > total):
            raise ValueError("Inconsistent tool usage")
        with self.db.transaction() as conn:
            old = conn.execute("SELECT category,metrics FROM model_quality_observations WHERE attempt_id=? AND source=?",
                               (attempt_id, source)).fetchone()
            encoded = json.dumps(details, sort_keys=True)
            if old is not None:
                if tuple(old) != (category, encoded):
                    raise ValueError("Conflicting observation")
                return False
            binding = conn.execute("""SELECT a.model_id,m.api_model_id FROM task_attempts a
                JOIN model_registry m USING (model_id)
                WHERE a.attempt_id=? AND a.status IN ('success','failed') AND a.finished_at_utc IS NOT NULL
                  AND julianday(m.updated_at_utc)<=julianday(a.started_at_utc)""", (attempt_id,)).fetchone()
            if binding is None or not binding["api_model_id"]:
                raise ValueError("Completed attempt with known model version required")
            if source != "synthetic" and details["cost_kopecks"] is not None:
                charge = conn.execute("""SELECT q.actual_cost_kopecks FROM approval_bindings b
                    JOIN provider_requests q USING (approval_id)
                    WHERE b.attempt_id=? AND q.cost_is_known=1 AND q.status IN ('completed','reconciled')""",
                    (attempt_id,)).fetchone()
                if charge is None or charge[0] != details["cost_kopecks"]:
                    raise ValueError("Unconfirmed cost")
            conn.execute("INSERT INTO model_quality_observations VALUES (?,?,?,?,?,?,?)",
                         (attempt_id, source, binding["model_id"], binding["api_model_id"],
                          category, encoded, _validate_utc_datetime(self.db._now_utc(), "observation_time")))
        return True

    def observe(self, model_id):
        validate_identifier(model_id, "model_id")
        with closing(self.db.connect()) as conn:
            rows = conn.execute("""SELECT model_version,category,source,count(*) AS observations,
                        count(json_extract(metrics,'$.correctness')) AS scored,
                        avg(json_extract(metrics,'$.correctness')) AS correctness
                    FROM model_quality_observations WHERE model_id=?
                    GROUP BY model_version,category,source ORDER BY model_version,category,source""",
                (model_id,),
            ).fetchall()
        return [{
            "model_version": row["model_version"], "category": row["category"], "source": row["source"],
            "observations": row["observations"], "scored_observations": row["scored"],
            "correctness": round(row["correctness"], 2) if row["scored"] >= MINIMUM_SAMPLE else "UNKNOWN",
        } for row in rows]

    def compare(self, category):
        """Group comparable observations without combining sources or model versions."""
        if category not in CATEGORIES:
            raise ValueError("Invalid comparison category")
        fields = ("correctness", "duration_ms", "input_tokens", "output_tokens",
                  "cost_kopecks", "errors", "rerun_required")
        groups = {}
        with closing(self.db.connect()) as conn:
            for row in conn.execute("""SELECT model_id,model_version,source,metrics
                FROM model_quality_observations WHERE category=?
                ORDER BY model_id,model_version,source""", (category,)):
                key = (row["model_id"], row["model_version"], row["source"])
                group = groups.setdefault(key, {"observations": 0, "measured": {
                    field: {"sum": 0, "count": 0} for field in fields
                }})
                group["observations"] += 1
                metrics = json.loads(row["metrics"])
                for field in fields:
                    value = metrics[field]
                    if value is not None:
                        data = group["measured"][field]
                        data["sum"] += int(value)
                        data["count"] += 1
        return [{
            "model_id": model, "model_version": version, "source": source, "category": category,
            "observations": group["observations"], "metrics": group["measured"],
            "sample_state": "sufficient" if group["observations"] >= MINIMUM_SAMPLE else "UNKNOWN",
        } for (model, version, source), group in groups.items()]
