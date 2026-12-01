"""Durable bridge between Agent Runtime jobs and the existing financial controller.

One model call = one task/attempt/approval/reservation. The bridge stores only
identifiers and states; money stays in FinanceController/ApprovalGateway.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import time


class FinanceBridgeError(ValueError):
    pass


class ApprovalPending(FinanceBridgeError):
    pass


class AgentFinanceBridge:
    def __init__(self, directory, gateway, finance, *, clock=None):
        self.path = Path(directory) / "agent-finance-outbox.sqlite3"
        self.gateway, self.finance = gateway, finance
        self._clock = clock if callable(clock) else lambda: int(time.time())

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("""CREATE TABLE IF NOT EXISTS outbox(
                job_id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                task_id TEXT NOT NULL, attempt_id TEXT NOT NULL,
                approval_id TEXT NOT NULL, reservation_id TEXT, request_id TEXT,
                state TEXT NOT NULL, max_cost_kopecks INTEGER NOT NULL,
                actual_cost_kopecks INTEGER, request_bytes BLOB, updated_at INTEGER NOT NULL) STRICT""")
            c.execute("""CREATE TABLE IF NOT EXISTS steps(
                job_id TEXT NOT NULL, step_no INTEGER NOT NULL,
                cost_kopecks INTEGER NOT NULL, created_at INTEGER NOT NULL,
                PRIMARY KEY(job_id, step_no)) STRICT""")
            existing = {row[1] for row in c.execute("PRAGMA table_info(outbox)")}
            if "request_bytes" not in existing:
                c.execute("ALTER TABLE outbox ADD COLUMN request_bytes BLOB")

    def _db(self):
        if not self.path.is_file():
            raise FinanceBridgeError("bridge not initialized")
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        return c

    def _row(self, project_id, job_id):
        with closing(self._db()) as c:
            row = c.execute("SELECT * FROM outbox WHERE project_id=? AND job_id=?",
                            (project_id, job_id)).fetchone()
        if row is None:
            raise FinanceBridgeError("operation not found")
        return row

    def state(self, project_id, job_id):
        try:
            return self._row(project_id, job_id)["state"]
        except FinanceBridgeError:
            return None

    def prepare(self, project_id, job_id, *, task_id, attempt_id, approval_id,
                request_bytes, max_cost_kopecks):
        existing = None
        try:
            existing = self._row(project_id, job_id)
        except FinanceBridgeError:
            pass
        if existing is not None and existing["state"] != "awaiting_approval":
            return existing
        if existing is None:
            with closing(self._db()) as c, c:
                c.execute("BEGIN IMMEDIATE")
                c.execute("""INSERT INTO outbox(job_id,project_id,task_id,attempt_id,approval_id,
                    state,max_cost_kopecks,request_bytes,updated_at)
                    VALUES(?,?,?,?,?,'awaiting_approval',?,?,?)
                    ON CONFLICT(job_id) DO NOTHING""",
                    (job_id, project_id, task_id, attempt_id, approval_id,
                     max_cost_kopecks, request_bytes, self._clock()))
            existing = self._row(project_id, job_id)
        status = self.gateway.get_approval_status(approval_id)
        if status.get("status") in {"rejected", "expired", "used", "invalidated"}:
            raise FinanceBridgeError("approval " + status["status"])
        if status.get("status") != "approved":
            raise ApprovalPending("owner approval required")
        reserved = self.gateway.reserve_simulation(
            approval_id, task_id=task_id, attempt_id=attempt_id,
            provider_id=status["provider_id"], model_id=status["model_id"],
            request_bytes=request_bytes, amount_kopecks=max_cost_kopecks,
        )
        if not reserved.get("reserved"):
            raise FinanceBridgeError("reservation failed: " + str(reserved.get("reason")))
        now = self._clock()
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("""UPDATE outbox SET reservation_id=?, request_id=?, state='reserved',
                updated_at=? WHERE job_id=?""",
                (reserved["reservation_id"], reserved["request_id"], now, job_id))
        return self._row(project_id, job_id)

    def dispatch(self, project_id, job_id, request_bytes):
        row = self._row(project_id, job_id)
        if row["state"] == "dispatched":
            return True
        if row["state"] != "reserved":
            return False
        if not self.finance._claim_simulation(row["request_id"], request_bytes):
            return False
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("UPDATE outbox SET state='dispatched', updated_at=? WHERE job_id=?",
                      (self._clock(), job_id))
        return True

    def record_step(self, project_id, job_id, step_no, cost_kopecks):
        if type(step_no) is not int or step_no < 0 or type(cost_kopecks) is not int or cost_kopecks < 0:
            raise FinanceBridgeError("invalid step")
        row = self._row(project_id, job_id)
        if row["state"] != "dispatched":
            raise FinanceBridgeError("operation is not dispatched")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            existing = c.execute(
                "SELECT cost_kopecks FROM steps WHERE job_id=? AND step_no=?",
                (job_id, step_no)).fetchone()
            if existing is not None:
                return {"job_id": job_id, "step_no": step_no,
                        "cost_kopecks": existing[0], "idempotent": True}
            used = c.execute("SELECT COALESCE(SUM(cost_kopecks),0) FROM steps WHERE job_id=?",
                             (job_id,)).fetchone()[0]
            if used + cost_kopecks > row["max_cost_kopecks"]:
                raise FinanceBridgeError("approved step budget exceeded")
            c.execute("INSERT INTO steps(job_id,step_no,cost_kopecks,created_at) VALUES(?,?,?,?)",
                      (job_id, step_no, cost_kopecks, self._clock()))
        decision = self.finance.check_budget(cost_kopecks)
        if not decision["allowed"]:
            raise FinanceBridgeError(decision["reason"])
        return {"job_id": job_id, "step_no": step_no, "cost_kopecks": cost_kopecks,
                "used_kopecks": used + cost_kopecks, "max_cost_kopecks": row["max_cost_kopecks"]}

    def settle(self, project_id, job_id, actual_cost_kopecks):
        row = self._row(project_id, job_id)
        if row["state"] == "settled":
            return row
        if row["state"] != "dispatched":
            raise FinanceBridgeError("operation is not dispatched")
        result = self.finance._finish_simulation(
            "settle", row["reservation_id"], row["approval_id"], cost=actual_cost_kopecks,
        )
        if not result.get("settled"):
            raise FinanceBridgeError("settlement failed")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("UPDATE outbox SET state='settled', actual_cost_kopecks=?, updated_at=? WHERE job_id=?",
                      (actual_cost_kopecks, self._clock(), job_id))
        return self._row(project_id, job_id)

    def recover(self, project_id, job_id):
        row = self._row(project_id, job_id)
        if row["state"] == "reserved":
            with closing(self.finance._db.connect()) as connection:
                dispatched = self.finance._simulation_dispatch_day(
                    connection, row["request_id"]
                ) is not None
            if dispatched:
                result = self.finance._finish_simulation(
                    "mark_uncertain", row["reservation_id"], row["approval_id"],
                )
                if not result.get("uncertain"):
                    raise FinanceBridgeError("uncertain transition failed")
                state = "uncertain"
            else:
                result = self.finance._finish_simulation(
                    "release", row["reservation_id"], row["approval_id"],
                )
                if not result.get("released"):
                    raise FinanceBridgeError("release failed")
                state = "released"
        elif row["state"] == "dispatched":
            result = self.finance._finish_simulation(
                "mark_uncertain", row["reservation_id"], row["approval_id"],
            )
            if not result.get("uncertain"):
                raise FinanceBridgeError("uncertain transition failed")
            state = "uncertain"
        else:
            return row["state"]
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("UPDATE outbox SET state=?, updated_at=? WHERE job_id=?",
                      (state, self._clock(), job_id))
        return state
