"""Local mailbox for handing read-only tasks between AI agents.

The mailbox stores short task descriptions and result summaries. It never
executes a model, reserves money, approves spending or touches API keys.
Agents pull their own tasks; there is no push into an IDE chat.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

MAILBOX_DB = "model-router-agent-mailbox.sqlite3"
STATES = frozenset({"queued", "claimed", "completed", "failed", "cancelled"})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
MAX_GOAL = 8192
MAX_RESULT = 4096
MAX_QUEUED_PER_AGENT = 50
MAX_QUEUED_TOTAL = 200
DEFAULT_LEASE_SECONDS = 300


class MailboxError(ValueError):
    pass


def _identifier(value, name):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise MailboxError("invalid " + name)
    return value


def _text(value, name, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise MailboxError("invalid " + name)
    return value


class AgentMailbox:
    def __init__(self, directory, clock=None):
        self.directory = Path(directory)
        self.path = self.directory / MAILBOX_DB
        self._clock = clock if callable(clock) else lambda: int(time.time())

    def initialize(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS agent_tasks (
                    task_id TEXT PRIMARY KEY NOT NULL,
                    from_agent TEXT NOT NULL,
                    to_agent TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN
                        ('queued','claimed','completed','failed','cancelled')),
                    created_at INTEGER NOT NULL CHECK(created_at >= 0),
                    claimed_at INTEGER,
                    lease_until INTEGER,
                    finished_at INTEGER,
                    result_summary TEXT,
                    error TEXT
                ) STRICT"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS agent_tasks_target ON agent_tasks(to_agent, state, created_at)"
            )

    def _connect(self):
        if not self.path.is_file():
            raise MailboxError("agent mailbox not initialized")
        return sqlite3.connect(self.path)

    def _expire(self, connection, now):
        connection.execute(
            """UPDATE agent_tasks SET state='queued', claimed_at=NULL, lease_until=NULL
               WHERE state='claimed' AND lease_until < ?""",
            (now,),
        )

    def assign(self, to_agent, goal, *, from_agent="external", lease_seconds=None):
        to_agent = _identifier(to_agent, "target agent")
        from_agent = _identifier(from_agent, "source agent")
        goal = _text(goal, "goal", MAX_GOAL)
        now = self._clock()
        task_id = "task-" + uuid4().hex
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._expire(connection, now)
            queued = connection.execute(
                "SELECT count(*) FROM agent_tasks WHERE state='queued'"
            ).fetchone()[0]
            if queued >= MAX_QUEUED_TOTAL:
                raise MailboxError("mailbox is full")
            per_agent = connection.execute(
                "SELECT count(*) FROM agent_tasks WHERE state='queued' AND to_agent=?",
                (to_agent,),
            ).fetchone()[0]
            if per_agent >= MAX_QUEUED_PER_AGENT:
                raise MailboxError("too many tasks for agent")
            connection.execute(
                """INSERT INTO agent_tasks(task_id, from_agent, to_agent, goal, state, created_at)
                   VALUES (?,?,?,?, 'queued', ?)""",
                (task_id, from_agent, to_agent, goal, now),
            )
        return self.get(task_id)

    def get(self, task_id):
        task_id = _identifier(task_id, "task id")
        with closing(self._connect()) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT * FROM agent_tasks WHERE task_id=?", (task_id,),
            ).fetchone()
        if row is None:
            raise MailboxError("task not found")
        return dict(row)

    def claim(self, agent_id, *, lease_seconds=DEFAULT_LEASE_SECONDS):
        agent_id = _identifier(agent_id, "agent id")
        if type(lease_seconds) is not int or not 5 <= lease_seconds <= 3600:
            raise MailboxError("invalid lease")
        now = self._clock()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._expire(connection, now)
            row = connection.execute(
                """SELECT task_id FROM agent_tasks
                   WHERE state='queued' AND to_agent=?
                   ORDER BY created_at, task_id LIMIT 1""",
                (agent_id,),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                """UPDATE agent_tasks SET state='claimed', claimed_at=?, lease_until=?
                   WHERE task_id=? AND state='queued'""",
                (now, now + lease_seconds, row[0]),
            )
        return self.get(row[0])

    def complete(self, task_id, agent_id, result_summary):
        return self._finish(task_id, agent_id, "completed", result_summary, None)

    def fail(self, task_id, agent_id, error):
        return self._finish(task_id, agent_id, "failed", None, error)

    def _finish(self, task_id, agent_id, state, result_summary, error):
        task_id = _identifier(task_id, "task id")
        agent_id = _identifier(agent_id, "agent id")
        if state == "completed":
            result_summary = _text(result_summary, "result", MAX_RESULT)
        elif error is not None:
            error = _text(error, "error", MAX_RESULT)
        now = self._clock()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._expire(connection, now)
            updated = connection.execute(
                """UPDATE agent_tasks SET state=?, finished_at=?, result_summary=?, error=?
                   WHERE task_id=? AND to_agent=? AND state='claimed'""",
                (state, now, result_summary, error, task_id, agent_id),
            ).rowcount
            if updated != 1:
                raise MailboxError("task is not claimed by agent")
        return self.get(task_id)

    def cancel(self, task_id):
        task_id = _identifier(task_id, "task id")
        now = self._clock()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            updated = connection.execute(
                "UPDATE agent_tasks SET state='cancelled', finished_at=? "
                "WHERE task_id=? AND state IN ('queued','claimed')",
                (now, task_id),
            ).rowcount
            if updated != 1:
                raise MailboxError("task cannot be cancelled")
        return self.get(task_id)

    def list_tasks(self, agent_id=None, *, limit=50):
        if type(limit) is not int or not 1 <= limit <= 200:
            raise MailboxError("invalid limit")
        now = self._clock()
        with closing(self._connect()) as connection, connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN IMMEDIATE")
            self._expire(connection, now)
            if agent_id is None:
                rows = connection.execute(
                    "SELECT * FROM agent_tasks ORDER BY created_at DESC, task_id LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                agent_id = _identifier(agent_id, "agent id")
                rows = connection.execute(
                    """SELECT * FROM agent_tasks WHERE to_agent=? OR from_agent=?
                       ORDER BY created_at DESC, task_id LIMIT ?""",
                    (agent_id, agent_id, limit),
                ).fetchall()
            connection.commit()
        return [dict(row) for row in rows]

    def status(self):
        now = self._clock()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._expire(connection, now)
            counts = dict(connection.execute(
                "SELECT state, count(*) FROM agent_tasks GROUP BY state"
            ).fetchall())
            connection.commit()
        return {
            "queued": counts.get("queued", 0),
            "claimed": counts.get("claimed", 0),
            "completed": counts.get("completed", 0),
            "failed": counts.get("failed", 0),
            "cancelled": counts.get("cancelled", 0),
        }
