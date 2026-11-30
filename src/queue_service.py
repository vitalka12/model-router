"""Owner-facing read/write wrapper around the persistent task queue."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

from src.task_queue import QueueError, TaskQueue


class QueueService:
    def __init__(self, directory, *, max_running=4, max_per_agent=1, clock=None):
        self.path = Path(directory)
        self.queue = TaskQueue(
            self.path, max_running=max_running, max_per_agent=max_per_agent, clock=clock,
        )

    def _rows(self):
        with closing(sqlite3.connect(self.queue.path)) as connection:
            connection.execute("PRAGMA query_only=ON")
            rows = connection.execute(
                """SELECT operation_id, agent_id, task_id, priority, state,
                          created_at, lease_until FROM queue
                   ORDER BY created_at DESC, operation_id LIMIT 100"""
            ).fetchall()
        names = ("operation_id", "agent_id", "task_id", "priority", "state",
                 "created_at", "lease_until")
        return [dict(zip(names, row)) for row in rows]

    def status(self):
        if not self.queue.path.is_file():
            return {"initialized": False, "stats": {}, "rows": []}
        return {"initialized": True, "stats": self.queue.stats(), "rows": self._rows()}

    def recover(self):
        if not self.queue.path.is_file():
            raise QueueError("queue not initialized")
        return {"recovered": self.queue.recover()}

    def cancel(self, operation_id):
        return {"cancelled": self.queue.cancel(operation_id)}

    def set_priority(self, operation_id, priority):
        return {"updated": self.queue.set_priority(operation_id, priority)}

    def initialize(self):
        self.queue.initialize()
