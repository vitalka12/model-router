"""Persistent synthetic Agent Runtime.

Agents are confined to one project. A child cannot exceed its parent's models,
tools, budget or delegation depth. Execution is performed by an injected
synthetic executor; this module never calls a provider or approves spending.
"""

from __future__ import annotations

from contextlib import closing
import json
import re
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

DB_NAME = "model-router-agents-runtime.sqlite3"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
MAX_DEPTH = 4


class RuntimeError_(ValueError):
    pass


def _id(value, name):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise RuntimeError_("invalid " + name)
    return value


def _list(value, name):
    if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)):
        raise RuntimeError_("invalid " + name)
    if any(not isinstance(item, str) or not _ID.fullmatch(item) for item in value):
        raise RuntimeError_("invalid " + name)
    return tuple(sorted(set(value)))


class AgentRuntime:
    def __init__(self, directory, *, max_parallel=4, clock=None):
        self.directory = Path(directory)
        self.path = self.directory / DB_NAME
        if type(max_parallel) is not int or not 1 <= max_parallel <= 64:
            raise RuntimeError_("invalid parallelism")
        self.max_parallel = max_parallel
        self._clock = clock if callable(clock) else lambda: int(time.time())

    def initialize(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("""CREATE TABLE IF NOT EXISTS agents(
                agent_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, parent_id TEXT,
                role TEXT NOT NULL, models TEXT NOT NULL, tools TEXT NOT NULL,
                budget_kopecks INTEGER NOT NULL, spent_kopecks INTEGER NOT NULL DEFAULT 0,
                depth INTEGER NOT NULL, temporary INTEGER NOT NULL, status TEXT NOT NULL,
                expires_at INTEGER, max_steps INTEGER NOT NULL DEFAULT 5,
                max_tool_calls INTEGER NOT NULL DEFAULT 10,
                max_seconds INTEGER NOT NULL DEFAULT 300,
                max_tokens INTEGER NOT NULL DEFAULT 100000,
                created_at INTEGER NOT NULL) STRICT""")
            existing = {row[1] for row in c.execute("PRAGMA table_info(agents)")}
            for column, default in (("max_steps", 5), ("max_tool_calls", 10),
                                    ("max_seconds", 300), ("max_tokens", 100000)):
                if column not in existing:
                    c.execute(f"ALTER TABLE agents ADD COLUMN {column} INTEGER NOT NULL DEFAULT {default}")
            c.execute("""CREATE TABLE IF NOT EXISTS jobs(
                job_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, agent_id TEXT NOT NULL,
                parent_job TEXT, goal TEXT NOT NULL, state TEXT NOT NULL,
                priority INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL, deadline INTEGER, result TEXT, error TEXT,
                cost_kopecks INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL) STRICT""")
            c.execute("""CREATE TABLE IF NOT EXISTS memory(
                memory_id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
                scope_key TEXT NOT NULL, content TEXT NOT NULL, created_at INTEGER NOT NULL) STRICT""")
            c.execute("""CREATE TABLE IF NOT EXISTS messages(
                message_id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
                sender TEXT NOT NULL, recipient TEXT NOT NULL, body TEXT NOT NULL,
                created_at INTEGER NOT NULL) STRICT""")
            c.execute("""CREATE TABLE IF NOT EXISTS actions(
                id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
                actor TEXT NOT NULL, action TEXT NOT NULL, job_id TEXT,
                detail TEXT, created_at INTEGER NOT NULL) STRICT""")

    def _db(self):
        if not self.path.is_file():
            raise RuntimeError_("runtime not initialized")
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        return c

    @staticmethod
    def _audit(c, project, actor, action, job, detail, now):
        c.execute("INSERT INTO actions(project_id,actor,action,job_id,detail,created_at) VALUES(?,?,?,?,?,?)",
                  (project, actor, action, job, detail, now))

    def register_agent(self, agent_id, project_id, role, *, actor="owner", parent_id=None,
                       models=(), tools=(), budget_kopecks=0, temporary=False, ttl_seconds=None,
                       max_steps=5, max_tool_calls=10, max_seconds=300, max_tokens=100000):
        agent_id, project_id, role = _id(agent_id, "agent"), _id(project_id, "project"), _id(role, "role")
        models, tools = _list(models, "models"), _list(tools, "tools")
        if type(budget_kopecks) is not int or budget_kopecks < 0:
            raise RuntimeError_("invalid budget")
        if type(temporary) is not bool:
            raise RuntimeError_("invalid temporary flag")
        if ttl_seconds is not None and (type(ttl_seconds) is not int or not 30 <= ttl_seconds <= 86400):
            raise RuntimeError_("invalid ttl")
        for value, name, low, high in ((max_steps, "steps", 1, 32),
                                       (max_tool_calls, "tool calls", 0, 128),
                                       (max_seconds, "seconds", 1, 86400),
                                       (max_tokens, "tokens", 0, 2**63 - 1)):
            if type(value) is not int or not low <= value <= high:
                raise RuntimeError_("invalid " + name)
        now = self._clock()
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            depth = 0
            if parent_id is not None:
                parent_id = _id(parent_id, "parent")
                parent = c.execute("SELECT * FROM agents WHERE agent_id=? AND project_id=?",
                                   (parent_id, project_id)).fetchone()
                if parent is None or parent["status"] != "active":
                    raise RuntimeError_("parent unavailable")
                if parent["temporary"] and parent["expires_at"] is not None and parent["expires_at"] <= now:
                    raise RuntimeError_("parent expired")
                if actor not in {"owner", parent_id}:
                    raise RuntimeError_("delegation denied")
                depth = parent["depth"] + 1
                if depth > MAX_DEPTH:
                    raise RuntimeError_("delegation depth exceeded")
                if not set(models) <= set(json.loads(parent["models"])) or not set(tools) <= set(json.loads(parent["tools"])):
                    raise RuntimeError_("parent scope exceeded")
                if budget_kopecks > parent["budget_kopecks"] - parent["spent_kopecks"]:
                    raise RuntimeError_("parent budget exceeded")
            expires = now + ttl_seconds if ttl_seconds is not None else None
            try:
                c.execute("""INSERT INTO agents(agent_id,project_id,parent_id,role,models,tools,
                    budget_kopecks,spent_kopecks,depth,temporary,status,expires_at,
                    max_steps,max_tool_calls,max_seconds,max_tokens,created_at)
                    VALUES(?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?,?)""",
                    (agent_id, project_id, parent_id, role, json.dumps(list(models)),
                     json.dumps(list(tools)), budget_kopecks, depth, int(temporary),
                     "active", expires, max_steps, max_tool_calls, max_seconds, max_tokens, now))
            except sqlite3.IntegrityError:
                raise RuntimeError_("agent already exists") from None
            self._audit(c, project_id, actor, "agent_register", None, role, now)
        return self.get_agent(project_id, agent_id)

    def get_agent(self, project_id, agent_id):
        project_id, agent_id = _id(project_id, "project"), _id(agent_id, "agent")
        with closing(self._db()) as c:
            row = c.execute("SELECT * FROM agents WHERE project_id=? AND agent_id=?",
                            (project_id, agent_id)).fetchone()
        if row is None:
            raise RuntimeError_("agent not found")
        result = dict(row)
        result["models"], result["tools"] = json.loads(result["models"]), json.loads(result["tools"])
        result["active"] = result["status"] == "active" and (
            result["expires_at"] is None or result["expires_at"] > self._clock())
        return result

    def update_agent(self, project_id, agent_id, *, models=None, tools=None,
                     budget_kopecks=None, max_steps=None, max_tool_calls=None,
                     max_seconds=None, max_tokens=None):
        project_id, agent_id = _id(project_id, "project"), _id(agent_id, "agent")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT * FROM agents WHERE project_id=? AND agent_id=?",
                            (project_id, agent_id)).fetchone()
            if row is None:
                raise RuntimeError_("agent not found")
            parent = (c.execute("SELECT * FROM agents WHERE agent_id=? AND project_id=?",
                                (row["parent_id"], project_id)).fetchone()
                      if row["parent_id"] else None)
            models = json.loads(row["models"]) if models is None else _list(models, "models")
            tools = json.loads(row["tools"]) if tools is None else _list(tools, "tools")
            budget = row["budget_kopecks"] if budget_kopecks is None else budget_kopecks
            if type(budget) is not int or budget < row["spent_kopecks"]:
                raise RuntimeError_("invalid budget")
            if parent is not None and (
                not set(models) <= set(json.loads(parent["models"]))
                or not set(tools) <= set(json.loads(parent["tools"]))
                or budget > parent["budget_kopecks"] - parent["spent_kopecks"]
            ):
                raise RuntimeError_("parent scope exceeded")
            values = {
                "max_steps": row["max_steps"] if max_steps is None else max_steps,
                "max_tool_calls": row["max_tool_calls"] if max_tool_calls is None else max_tool_calls,
                "max_seconds": row["max_seconds"] if max_seconds is None else max_seconds,
                "max_tokens": row["max_tokens"] if max_tokens is None else max_tokens,
            }
            for value, name, low, high in ((values["max_steps"], "steps", 1, 32),
                                           (values["max_tool_calls"], "tool calls", 0, 128),
                                           (values["max_seconds"], "seconds", 1, 86400),
                                           (values["max_tokens"], "tokens", 0, 2**63 - 1)):
                if type(value) is not int or not low <= value <= high:
                    raise RuntimeError_("invalid " + name)
            c.execute("""UPDATE agents SET models=?,tools=?,budget_kopecks=?,max_steps=?,
                max_tool_calls=?,max_seconds=?,max_tokens=? WHERE project_id=? AND agent_id=?""",
                (json.dumps(list(models)), json.dumps(list(tools)), budget,
                 values["max_steps"], values["max_tool_calls"], values["max_seconds"],
                 values["max_tokens"], project_id, agent_id))
            self._audit(c, project_id, "owner", "agent_update", None, agent_id, self._clock())
        return self.get_agent(project_id, agent_id)

    def list_agents(self, project_id):
        project_id = _id(project_id, "project")
        with closing(self._db()) as c:
            rows = c.execute("SELECT * FROM agents WHERE project_id=? ORDER BY agent_id",
                             (project_id,)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["models"], item["tools"] = json.loads(item["models"]), json.loads(item["tools"])
            item["active"] = item["status"] == "active" and (
                item["expires_at"] is None or item["expires_at"] > self._clock())
            result.append(item)
        return result

    def set_status(self, project_id, agent_id, active):
        project_id, agent_id = _id(project_id, "project"), _id(agent_id, "agent")
        if type(active) is not bool:
            raise RuntimeError_("invalid status")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            changed = c.execute(
                "UPDATE agents SET status=? WHERE project_id=? AND agent_id=?",
                ("active" if active else "disabled", project_id, agent_id),
            ).rowcount
            if changed != 1:
                raise RuntimeError_("agent not found")
            self._audit(c, project_id, "owner", "agent_" + ("enable" if active else "disable"),
                        None, agent_id, self._clock())
        return True

    def submit(self, project_id, agent_id, goal, *, actor=None, priority=0, parent_job=None,
               max_attempts=2, deadline=None):
        project_id, agent_id = _id(project_id, "project"), _id(agent_id, "agent")
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 8192:
            raise RuntimeError_("invalid goal")
        if type(priority) is not int or not 0 <= priority <= 1000000:
            raise RuntimeError_("invalid priority")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 5:
            raise RuntimeError_("invalid attempts")
        agent = self.get_agent(project_id, agent_id)
        if not agent["active"]:
            raise RuntimeError_("agent unavailable")
        now = self._clock()
        job_id = "job-" + uuid4().hex
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            if parent_job is not None:
                parent = c.execute("SELECT agent_id FROM jobs WHERE job_id=? AND project_id=?",
                                   (parent_job, project_id)).fetchone()
                if parent is None:
                    raise RuntimeError_("parent job not found")
                lineage, current = {parent["agent_id"]}, agent["parent_id"]
                while current:
                    lineage.add(current)
                    row = c.execute("SELECT parent_id FROM agents WHERE agent_id=? AND project_id=?",
                                    (current, project_id)).fetchone()
                    current = row["parent_id"] if row else None
                if parent["agent_id"] not in lineage:
                    raise RuntimeError_("delegation denied")
            c.execute("""INSERT INTO jobs(job_id,project_id,agent_id,parent_job,goal,state,priority,
                attempts,max_attempts,deadline,cost_kopecks,created_at,updated_at)
                VALUES(?,?,?,?,?,'queued',?,0,?,?,0,?,?)""",
                (job_id, project_id, agent_id, parent_job, goal, priority,
                 max_attempts, deadline, now, now))
            self._audit(c, project_id, actor or agent_id, "job_submit", job_id, goal[:120], now)
        return self.get_job(project_id, job_id)

    def get_job(self, project_id, job_id):
        project_id, job_id = _id(project_id, "project"), _id(job_id, "job")
        with closing(self._db()) as c:
            row = c.execute("SELECT * FROM jobs WHERE project_id=? AND job_id=?", (project_id, job_id)).fetchone()
        if row is None:
            raise RuntimeError_("job not found")
        return dict(row)

    def list_jobs(self, project_id, *, state=None, limit=50):
        project_id = _id(project_id, "project")
        with closing(self._db()) as c:
            if state:
                rows = c.execute("SELECT * FROM jobs WHERE project_id=? AND state=? ORDER BY priority DESC, created_at LIMIT ?",
                                 (project_id, state, limit)).fetchall()
            else:
                rows = c.execute("SELECT * FROM jobs WHERE project_id=? ORDER BY created_at DESC LIMIT ?",
                                 (project_id, limit)).fetchall()
        return [dict(row) for row in rows]

    def claim(self, project_id, agent_id):
        project_id, agent_id = _id(project_id, "project"), _id(agent_id, "agent")
        now = self._clock()
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            agent = c.execute("SELECT * FROM agents WHERE project_id=? AND agent_id=?",
                              (project_id, agent_id)).fetchone()
            if agent is None or agent["status"] != "active":
                raise RuntimeError_("agent unavailable")
            if agent["temporary"] and agent["expires_at"] is not None and agent["expires_at"] <= now:
                c.execute("UPDATE agents SET status='expired' WHERE agent_id=? AND project_id=?", (agent_id, project_id))
                return None
            running = c.execute("SELECT count(*) FROM jobs WHERE project_id=? AND state='running'", (project_id,)).fetchone()[0]
            if running >= self.max_parallel:
                return None
            row = c.execute("""SELECT job_id FROM jobs WHERE project_id=? AND agent_id=? AND state='queued'
                ORDER BY priority DESC, created_at LIMIT 1""", (project_id, agent_id)).fetchone()
            if row is None:
                return None
            c.execute("UPDATE jobs SET state='running', attempts=attempts+1, updated_at=? WHERE job_id=?",
                      (now, row[0]))
            self._audit(c, project_id, agent_id, "job_claim", row[0], None, now)
        return self.get_job(project_id, row[0])

    def finish(self, project_id, job_id, *, actor, result=None, error=None, cost_kopecks=0):
        project_id, job_id = _id(project_id, "project"), _id(job_id, "job")
        if type(cost_kopecks) is not int or cost_kopecks < 0:
            raise RuntimeError_("invalid cost")
        now = self._clock()
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            job = c.execute("SELECT * FROM jobs WHERE project_id=? AND job_id=?", (project_id, job_id)).fetchone()
            if job is None or job["state"] != "running":
                raise RuntimeError_("job not running")
            agent = c.execute("SELECT * FROM agents WHERE project_id=? AND agent_id=?",
                              (project_id, job["agent_id"])).fetchone()
            lineage, current = {job["agent_id"]}, agent["parent_id"]
            while current:
                lineage.add(current)
                row = c.execute("SELECT parent_id FROM agents WHERE agent_id=? AND project_id=?",
                                (current, project_id)).fetchone()
                current = row["parent_id"] if row else None
            if actor not in lineage:
                raise RuntimeError_("finish denied")
            if cost_kopecks > agent["budget_kopecks"] - agent["spent_kopecks"]:
                raise RuntimeError_("agent budget exceeded")
            state = "failed" if error else "done"
            if error and job["attempts"] < job["max_attempts"]:
                state = "queued"
            if state == "queued":
                c.execute("UPDATE jobs SET state='queued', error=?, updated_at=? WHERE job_id=?",
                          (error[:500], now, job_id))
            else:
                c.execute("""UPDATE jobs SET state=?, result=?, error=?, cost_kopecks=?, updated_at=?
                    WHERE job_id=?""",
                    (state, json.dumps(result) if result is not None else None,
                     error[:500] if error else None, cost_kopecks, now, job_id))
                c.execute("UPDATE agents SET spent_kopecks=spent_kopecks+? WHERE agent_id=? AND project_id=?",
                          (cost_kopecks, job["agent_id"], project_id))
            self._audit(c, project_id, actor, "job_" + state, job_id,
                        error[:120] if error else None, now)
        return self.get_job(project_id, job_id)

    def cancel(self, project_id, job_id, *, actor):
        project_id, job_id = _id(project_id, "project"), _id(job_id, "job")
        now = self._clock()
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            changed = c.execute("""UPDATE jobs SET state='cancelled', updated_at=?
                WHERE project_id=? AND job_id=? AND state IN ('queued','running')""",
                (now, project_id, job_id)).rowcount
            if changed != 1:
                raise RuntimeError_("job cannot be cancelled")
            self._audit(c, project_id, actor, "job_cancel", job_id, None, now)
        return self.get_job(project_id, job_id)

    def requeue(self, project_id, job_id):
        project_id, job_id = _id(project_id, "project"), _id(job_id, "job")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            updated = c.execute(
                "UPDATE jobs SET state='queued', updated_at=? WHERE project_id=? AND job_id=? AND state='running'",
                (self._clock(), project_id, job_id),
            ).rowcount
            if updated != 1:
                raise RuntimeError_("job cannot be requeued")
            self._audit(c, project_id, "system", "job_requeue", job_id, None, self._clock())

    def recover(self, project_id, *, older_than=300):
        project_id = _id(project_id, "project")
        now = self._clock()
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            changed = c.execute(
                """UPDATE jobs SET state='queued', error='recovered', updated_at=?
                   WHERE project_id=? AND state='running' AND updated_at<=?""",
                (now, project_id, now - older_than),
            ).rowcount
            self._audit(c, project_id, "system", "job_recover", None, str(changed), now)
        return changed

    def remember(self, project_id, scope_key, content):
        project_id = _id(project_id, "project")
        if not isinstance(scope_key, str) or not scope_key or len(scope_key) > 128:
            raise RuntimeError_("invalid memory scope")
        if not isinstance(content, str) or not content.strip() or len(content) > 8192:
            raise RuntimeError_("invalid memory content")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT INTO memory(project_id,scope_key,content,created_at) VALUES(?,?,?,?)",
                      (project_id, scope_key, content, self._clock()))
        return True

    def recall(self, project_id, scope_key, *, limit=20):
        project_id = _id(project_id, "project")
        with closing(self._db()) as c:
            rows = c.execute("""SELECT scope_key,content,created_at FROM memory
                WHERE project_id=? AND scope_key IN (?, 'project')
                ORDER BY memory_id DESC LIMIT ?""", (project_id, scope_key, limit)).fetchall()
        return [dict(row) for row in rows]

    def send_message(self, project_id, sender, recipient, body):
        project_id, sender, recipient = _id(project_id, "project"), _id(sender, "sender"), _id(recipient, "recipient")
        if not isinstance(body, str) or not body.strip() or len(body) > 8192:
            raise RuntimeError_("invalid message")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT INTO messages(project_id,sender,recipient,body,created_at) VALUES(?,?,?,?,?)",
                      (project_id, sender, recipient, body, self._clock()))
        return True

    def list_messages(self, project_id, agent_id=None, *, limit=100):
        project_id = _id(project_id, "project")
        with closing(self._db()) as c:
            if agent_id is None:
                rows = c.execute("SELECT * FROM messages WHERE project_id=? ORDER BY message_id DESC LIMIT ?",
                                 (project_id, limit)).fetchall()
            else:
                agent_id = _id(agent_id, "agent")
                rows = c.execute("""SELECT * FROM messages WHERE project_id=?
                    AND (sender=? OR recipient=?) ORDER BY message_id DESC LIMIT ?""",
                    (project_id, agent_id, agent_id, limit)).fetchall()
        return [dict(row) for row in rows]

    def actions(self, project_id, limit=100):
        project_id = _id(project_id, "project")
        with closing(self._db()) as c:
            return [dict(row) for row in c.execute(
                "SELECT * FROM actions WHERE project_id=? ORDER BY id DESC LIMIT ?", (project_id, limit))]
