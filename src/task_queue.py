"""Persistent local queue for synthetic agents.

The queue grants no financial authority: the controller still checks quotas and
reserves money. A lost lease is marked uncertain and is never retried
automatically, preventing duplicate execution after a process loss.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import re
import sqlite3
import time

QUEUE_DB = "model-router-queue.sqlite3"
STATES = ("queued", "running", "done", "cancelled", "uncertain")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_PRIORITY = 1000000
MAX_LIMIT = 1000


class QueueError(ValueError):
    pass


def _identifier(value, name):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise QueueError("invalid " + name)
    return value


def _limit(value, name):
    if type(value) is not int or not 1 <= value <= MAX_LIMIT:
        raise QueueError("invalid " + name)
    return value


class TaskQueue:
    def __init__(self, directory, *, max_running=1, max_per_agent=1, clock=None):
        self.directory = Path(directory)
        self.path = self.directory / QUEUE_DB
        self.max_running = _limit(max_running, "running limit")
        self.max_per_agent = _limit(max_per_agent, "agent limit")
        self._clock = clock if callable(clock) else lambda: int(time.time())

    def initialize(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS queue (
                    operation_id TEXT PRIMARY KEY NOT NULL,
                    agent_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    priority INTEGER NOT NULL CHECK(priority >= 0 AND priority <= 1000000),
                    state TEXT NOT NULL CHECK(state IN
                        ('queued','running','done','cancelled','uncertain')),
                    created_at INTEGER NOT NULL CHECK(created_at >= 0),
                    lease_until INTEGER CHECK(lease_until IS NULL OR lease_until >= 0),
                    payload_digest TEXT CHECK(payload_digest IS NULL OR length(payload_digest) = 64)
                ) STRICT"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS queue_order ON queue(agent_id, state, priority, created_at)"
            )

    def _connect(self):
        if not self.path.is_file():
            raise QueueError("queue not initialized")
        return sqlite3.connect(self.path)

    def enqueue(self, operation_id, agent_id, task_id, *, priority=0, payload_digest=None):
        _identifier(operation_id, "operation id")
        _identifier(agent_id, "agent id")
        _identifier(task_id, "task id")
        if type(priority) is not int or not 0 <= priority <= MAX_PRIORITY:
            raise QueueError("invalid priority")
        if payload_digest is not None and (
            not isinstance(payload_digest, str) or not _DIGEST.fullmatch(payload_digest)
        ):
            raise QueueError("invalid payload digest")
        now = self._clock()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT agent_id, task_id, state FROM queue WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if existing is not None:
                if existing[0] != agent_id or existing[1] != task_id:
                    raise QueueError("operation conflict")
                return {"queued": False, "operation_id": operation_id, "state": existing[2],
                        "reason": "duplicate"}
            active = connection.execute(
                """SELECT count(*) FROM queue
                   WHERE agent_id=? AND state IN ('queued','running')""", (agent_id,)
            ).fetchone()[0]
            if active >= self.max_per_agent:
                return {"queued": False, "operation_id": operation_id, "reason": "agent_limit"}
            connection.execute(
                """INSERT INTO queue(operation_id, agent_id, task_id, priority, state, created_at)
                   VALUES (?,?,?,?,'queued',?)""",
                (operation_id, agent_id, task_id, priority, now),
            )
        return {"queued": True, "operation_id": operation_id, "state": "queued", "reason": "queued"}

    def _recover_in(self, connection, now):
        return connection.execute(
            """UPDATE queue SET state='uncertain', lease_until=NULL
               WHERE state='running' AND lease_until IS NOT NULL AND lease_until < ?""",
            (now,),
        ).rowcount

    def recover(self):
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            return self._recover_in(connection, self._clock())

    def claim(self, agent_id, *, lease_seconds=60):
        _identifier(agent_id, "agent id")
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 86400:
            raise QueueError("invalid lease")
        now = self._clock()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._recover_in(connection, now)
            running = connection.execute(
                "SELECT count(*) FROM queue WHERE state='running'"
            ).fetchone()[0]
            if running >= self.max_running:
                return None
            mine = connection.execute(
                "SELECT count(*) FROM queue WHERE agent_id=? AND state='running'", (agent_id,)
            ).fetchone()[0]
            if mine >= self.max_per_agent:
                return None
            row = connection.execute(
                """SELECT operation_id, task_id, priority, created_at, payload_digest
                   FROM queue WHERE agent_id=? AND state='queued'
                   ORDER BY priority DESC, created_at ASC, operation_id ASC LIMIT 1""",
                (agent_id,),
            ).fetchone()
            if row is None:
                return None
            operation_id, task_id, priority, created_at, digest = row
            lease_until = now + lease_seconds
            updated = connection.execute(
                """UPDATE queue SET state='running', lease_until=?
                   WHERE operation_id=? AND state='queued'""",
                (lease_until, operation_id),
            ).rowcount
            if updated != 1:
                return None
        return {"operation_id": operation_id, "agent_id": agent_id, "task_id": task_id,
                "priority": priority, "created_at": created_at, "lease_until": lease_until,
                "payload_digest": digest}

    def complete(self, operation_id):
        _identifier(operation_id, "operation id")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            state = connection.execute(
                "SELECT state FROM queue WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if state is None:
                raise QueueError("operation not found")
            if state[0] == "done":
                return False
            if state[0] != "running":
                raise QueueError("operation not running")
            connection.execute(
                "UPDATE queue SET state='done', lease_until=NULL WHERE operation_id=?",
                (operation_id,),
            )
        return True

    def set_priority(self, operation_id, priority):
        _identifier(operation_id, "operation id")
        if type(priority) is not int or not 0 <= priority <= MAX_PRIORITY:
            raise QueueError("invalid priority")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            state = connection.execute(
                "SELECT state FROM queue WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if state is None:
                raise QueueError("operation not found")
            if state[0] != "queued":
                raise QueueError("operation not queued")
            connection.execute(
                "UPDATE queue SET priority=? WHERE operation_id=?", (priority, operation_id)
            )
        return True

    def cancel(self, operation_id):
        _identifier(operation_id, "operation id")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            state = connection.execute(
                "SELECT state FROM queue WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if state is None:
                raise QueueError("operation not found")
            if state[0] == "cancelled":
                return False
            if state[0] != "queued":
                raise QueueError("operation not cancellable")
            connection.execute(
                "UPDATE queue SET state='cancelled' WHERE operation_id=?", (operation_id,)
            )
        return True

    def status(self, operation_id):
        _identifier(operation_id, "operation id")
        with closing(self._connect()) as connection:
            row = connection.execute(
                """SELECT operation_id, agent_id, task_id, priority, state,
                          created_at, lease_until, payload_digest
                   FROM queue WHERE operation_id=?""", (operation_id,),
            ).fetchone()
        if row is None:
            raise QueueError("operation not found")
        return dict(zip(("operation_id", "agent_id", "task_id", "priority", "state",
                         "created_at", "lease_until", "payload_digest"), row))

    def stats(self):
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT state, count(*) FROM queue GROUP BY state ORDER BY state"
            ).fetchall()
        return {state: count for state, count in rows}
