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

from src.agent_permissions import (
    DEFAULT_SCOPES, DIRECTOR_SCOPES, PermissionDenied, can_message,
    descendants, lineage, normalize_scopes, parse_scopes, require_scope,
)

DB_NAME = "model-router-agents-runtime.sqlite3"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
MAX_DEPTH = 4


class RuntimeError_(ValueError):
    pass


class AgentRoleError(RuntimeError_):
    """Owner-facing role is free text, not an identifier."""


class AgentListError(RuntimeError_):
    pass


class AgentBudgetError(RuntimeError_):
    pass


class AgentTtlError(RuntimeError_):
    pass


class AgentLimitError(RuntimeError_):
    pass


class AgentParentError(RuntimeError_):
    pass


class AgentConflictError(RuntimeError_):
    pass


class AgentNotFoundError(RuntimeError_):
    pass


ROLE_MAX_LENGTH = 128


def _id(value, name):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise RuntimeError_("invalid " + name)
    return value


def _role(value):
    """A human-readable role such as "Главный ИИ-диспетчер CLINER24.RU"."""
    if not isinstance(value, str):
        raise AgentRoleError("invalid role")
    value = value.strip()
    if not value or len(value) > ROLE_MAX_LENGTH or any(
            ord(character) < 32 or ord(character) == 127 for character in value):
        raise AgentRoleError("invalid role")
    return value


def _instructions(value):
    """Role instructions are trusted owner/project configuration, not model output."""
    if not isinstance(value, str):
        raise AgentRoleError("invalid instructions")
    value = value.strip()
    if len(value) > 8000 or any(
            ord(character) < 32 and character not in "\n\r\t"
            or ord(character) == 127 for character in value):
        raise AgentRoleError("invalid instructions")
    return value


def _list(value, name):
    if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)):
        raise AgentListError("invalid " + name)
    if any(not isinstance(item, str) or not _ID.fullmatch(item) for item in value):
        raise AgentListError("invalid " + name)
    return tuple(sorted(set(value)))


def _models(value):
    if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)):
        raise AgentListError("invalid models")
    if any(not isinstance(item, str) or not _ID.fullmatch(item) for item in value):
        raise AgentListError("invalid models")
    return tuple(dict.fromkeys(value))


POLICY_KEYS = frozenset({
    "model_mode", "routing_mode", "allowed_providers", "local_models",
    "local_only", "max_cost_kopecks", "required_capabilities", "min_quality",
})


def _policy(value):
    if value is None:
        return {}
    if not isinstance(value, dict) or not set(value) <= POLICY_KEYS:
        raise AgentLimitError("invalid model policy")
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        raise AgentLimitError("invalid model policy") from None
    if len(encoded) > 16384:
        raise AgentLimitError("invalid model policy")
    return value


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
                agent_id TEXT NOT NULL, project_id TEXT NOT NULL, parent_id TEXT,
                role TEXT NOT NULL, models TEXT NOT NULL, tools TEXT NOT NULL,
                budget_kopecks INTEGER NOT NULL, spent_kopecks INTEGER NOT NULL DEFAULT 0,
                depth INTEGER NOT NULL, temporary INTEGER NOT NULL, status TEXT NOT NULL,
                expires_at INTEGER, max_steps INTEGER NOT NULL DEFAULT 5,
                max_tool_calls INTEGER NOT NULL DEFAULT 10,
                max_seconds INTEGER NOT NULL DEFAULT 300,
                max_tokens INTEGER NOT NULL DEFAULT 100000,
                scopes TEXT NOT NULL DEFAULT '[]',
                instructions TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                PRIMARY KEY(project_id, agent_id)) STRICT""")
            existing = {row[1] for row in c.execute("PRAGMA table_info(agents)")}
            primary = [row[1] for row in c.execute("PRAGMA table_info(agents)") if row[5]]
            if primary == ["agent_id"]:
                c.execute("ALTER TABLE agents RENAME TO agents_legacy")
                legacy_columns = {row[1] for row in c.execute("PRAGMA table_info(agents_legacy)")}
                for column, ddl in (
                    ("max_steps", "INTEGER NOT NULL DEFAULT 5"),
                    ("max_tool_calls", "INTEGER NOT NULL DEFAULT 10"),
                    ("max_seconds", "INTEGER NOT NULL DEFAULT 300"),
                    ("max_tokens", "INTEGER NOT NULL DEFAULT 100000"),
                    ("scopes", "TEXT NOT NULL DEFAULT '[]'"),
                ):
                    if column not in legacy_columns:
                        c.execute(f"ALTER TABLE agents_legacy ADD COLUMN {column} {ddl}")
                c.execute("UPDATE agents_legacy SET scopes=? WHERE scopes='[]'",
                          (json.dumps(sorted(DEFAULT_SCOPES)),))
                c.execute("""CREATE TABLE agents(
                    agent_id TEXT NOT NULL, project_id TEXT NOT NULL, parent_id TEXT,
                    role TEXT NOT NULL, models TEXT NOT NULL, tools TEXT NOT NULL,
                    budget_kopecks INTEGER NOT NULL, spent_kopecks INTEGER NOT NULL DEFAULT 0,
                    depth INTEGER NOT NULL, temporary INTEGER NOT NULL, status TEXT NOT NULL,
                    expires_at INTEGER, max_steps INTEGER NOT NULL DEFAULT 5,
                    max_tool_calls INTEGER NOT NULL DEFAULT 10,
                    max_seconds INTEGER NOT NULL DEFAULT 300,
                    max_tokens INTEGER NOT NULL DEFAULT 100000,
                    scopes TEXT NOT NULL DEFAULT '[]',
                    created_at INTEGER NOT NULL,
                    PRIMARY KEY(project_id, agent_id)) STRICT""")
                c.execute("""INSERT INTO agents(agent_id,project_id,parent_id,role,models,tools,
                    budget_kopecks,spent_kopecks,depth,temporary,status,expires_at,max_steps,
                    max_tool_calls,max_seconds,max_tokens,scopes,created_at)
                    SELECT agent_id,project_id,parent_id,role,models,tools,budget_kopecks,
                    spent_kopecks,depth,temporary,status,expires_at,max_steps,max_tool_calls,
                    max_seconds,max_tokens,scopes,created_at FROM agents_legacy""")
                c.execute("DROP TABLE agents_legacy")
                existing = {row[1] for row in c.execute("PRAGMA table_info(agents)")}
            for column, ddl in (
                ("max_steps", "INTEGER NOT NULL DEFAULT 5"),
                ("max_tool_calls", "INTEGER NOT NULL DEFAULT 10"),
                ("max_seconds", "INTEGER NOT NULL DEFAULT 300"),
                ("max_tokens", "INTEGER NOT NULL DEFAULT 100000"),
                ("scopes", "TEXT NOT NULL DEFAULT '[]'"),
                ("policy_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("instructions", "TEXT NOT NULL DEFAULT ''"),
            ):
                if column not in existing:
                    c.execute(f"ALTER TABLE agents ADD COLUMN {column} {ddl}")
            if "scopes" not in existing:
                c.execute("UPDATE agents SET scopes=? WHERE scopes='[]'",
                          (json.dumps(sorted(DEFAULT_SCOPES)),))
            c.execute("""CREATE TABLE IF NOT EXISTS jobs(
                job_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, agent_id TEXT NOT NULL,
                parent_job TEXT, goal TEXT NOT NULL, state TEXT NOT NULL,
                priority INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL, deadline INTEGER, result TEXT, error TEXT,
                cost_kopecks INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL) STRICT""")
            job_columns = {row[1] for row in c.execute("PRAGMA table_info(jobs)")}
            for column, ddl in (
                ("source", "TEXT NOT NULL DEFAULT 'internal'"),
                ("lease_until", "INTEGER"),
                ("lease_token", "INTEGER NOT NULL DEFAULT 0"),
                ("state_json", "TEXT"),
                ("kind", "TEXT NOT NULL DEFAULT 'local'"),
            ):
                if column not in job_columns:
                    c.execute(f"ALTER TABLE jobs ADD COLUMN {column} {ddl}")
            c.execute("""CREATE TABLE IF NOT EXISTS tool_requests(
                request_id TEXT PRIMARY KEY NOT NULL,
                project_id TEXT NOT NULL,
                job_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                call_id TEXT NOT NULL,
                tool TEXT NOT NULL,
                arguments_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN
                    ('pending','claimed','done','failed','cancelled')),
                attempts INTEGER NOT NULL DEFAULT 0,
                lease_until INTEGER,
                lease_token INTEGER NOT NULL DEFAULT 0,
                result_json TEXT,
                error TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                UNIQUE(job_id, call_id)
            ) STRICT""")
            c.execute("""CREATE INDEX IF NOT EXISTS tool_requests_agent
                ON tool_requests(project_id, agent_id, status)""")
            c.execute("""CREATE TABLE IF NOT EXISTS memory(
                memory_id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
                scope_key TEXT NOT NULL, content TEXT NOT NULL, created_at INTEGER NOT NULL) STRICT""")
            c.execute("""CREATE TABLE IF NOT EXISTS messages(
                message_id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
                sender TEXT NOT NULL, recipient TEXT NOT NULL, body TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'sent', job_id TEXT, reply_to INTEGER,
                read_at INTEGER, created_at INTEGER NOT NULL) STRICT""")
            message_columns = {row[1] for row in c.execute("PRAGMA table_info(messages)")}
            for column, ddl in (("status", "TEXT NOT NULL DEFAULT 'sent'"),
                                ("job_id", "TEXT"), ("reply_to", "INTEGER"),
                                ("read_at", "INTEGER")):
                if column not in message_columns:
                    c.execute(f"ALTER TABLE messages ADD COLUMN {column} {ddl}")
            c.execute("""CREATE TABLE IF NOT EXISTS actions(
                id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
                actor TEXT NOT NULL, action TEXT NOT NULL, job_id TEXT,
                detail TEXT, created_at INTEGER NOT NULL) STRICT""")
            c.execute("""CREATE TABLE IF NOT EXISTS settings(
                project_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
                PRIMARY KEY (project_id, key)) STRICT""")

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
                       max_steps=5, max_tool_calls=10, max_seconds=300, max_tokens=100000,
                       scopes=None, policy=None, instructions=""):
        agent_id, project_id, role = _id(agent_id, "agent"), _id(project_id, "project"), _role(role)
        models, tools = _models(models), _list(tools, "tools")
        policy = _policy(policy)
        instructions = _instructions(instructions)
        base_scopes = DIRECTOR_SCOPES if role == "director" else DEFAULT_SCOPES
        explicit_scopes = scopes is not None
        scopes = normalize_scopes(base_scopes if scopes is None else scopes)
        if type(budget_kopecks) is not int or budget_kopecks < 0:
            raise AgentBudgetError("invalid budget")
        if type(temporary) is not bool:
            raise AgentBudgetError("invalid temporary flag")
        if ttl_seconds is not None and (type(ttl_seconds) is not int or not 30 <= ttl_seconds <= 86400):
            raise AgentTtlError("invalid ttl")
        for value, name, low, high in ((max_steps, "steps", 1, 32),
                                       (max_tool_calls, "tool calls", 0, 128),
                                       (max_seconds, "seconds", 1, 86400),
                                       (max_tokens, "tokens", 0, 2**63 - 1)):
            if type(value) is not int or not low <= value <= high:
                raise AgentLimitError("invalid " + name)
        now = self._clock()
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            depth = 0
            if parent_id is not None:
                parent_id = _id(parent_id, "parent")
                parent = c.execute("SELECT * FROM agents WHERE agent_id=? AND project_id=?",
                                   (parent_id, project_id)).fetchone()
                if parent is None or parent["status"] != "active":
                    raise AgentParentError("parent unavailable")
                if parent["temporary"] and parent["expires_at"] is not None and parent["expires_at"] <= now:
                    raise AgentParentError("parent expired")
                if actor not in {"owner", parent_id}:
                    raise AgentParentError("delegation denied")
                depth = parent["depth"] + 1
                if depth > MAX_DEPTH:
                    raise AgentParentError("delegation depth exceeded")
                if not set(models) <= set(json.loads(parent["models"])) or not set(tools) <= set(json.loads(parent["tools"])):
                    raise AgentParentError("parent scope exceeded")
                if budget_kopecks > parent["budget_kopecks"] - parent["spent_kopecks"]:
                    raise AgentParentError("parent budget exceeded")
                parent_scopes = parse_scopes(parent["scopes"])
                if explicit_scopes:
                    normalize_scopes(scopes, parent=parent_scopes)
                else:
                    scopes = tuple(sorted(set(base_scopes) & set(parent_scopes)))
            expires = now + ttl_seconds if ttl_seconds is not None else None
            try:
                c.execute("""INSERT INTO agents(agent_id,project_id,parent_id,role,models,tools,
                    budget_kopecks,spent_kopecks,depth,temporary,status,expires_at,
                    max_steps,max_tool_calls,max_seconds,max_tokens,scopes,policy_json,
                    instructions,created_at)
                    VALUES(?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (agent_id, project_id, parent_id, role, json.dumps(list(models)),
                     json.dumps(list(tools)), budget_kopecks, depth, int(temporary),
                     "active", expires, max_steps, max_tool_calls, max_seconds, max_tokens,
                     json.dumps(list(scopes)), json.dumps(policy, ensure_ascii=False),
                     instructions, now))
            except sqlite3.IntegrityError:
                raise AgentConflictError("agent already exists") from None
            self._audit(c, project_id, actor, "agent_register", None, role, now)
        return self.get_agent(project_id, agent_id)

    def get_agent(self, project_id, agent_id):
        project_id, agent_id = _id(project_id, "project"), _id(agent_id, "agent")
        with closing(self._db()) as c:
            row = c.execute("SELECT * FROM agents WHERE project_id=? AND agent_id=?",
                            (project_id, agent_id)).fetchone()
        if row is None:
            raise AgentNotFoundError("agent not found")
        result = dict(row)
        result["models"], result["tools"] = json.loads(result["models"]), json.loads(result["tools"])
        result["scopes"] = list(parse_scopes(result["scopes"]))
        try:
            result["policy"] = json.loads(result.pop("policy_json", "{}") or "{}")
        except ValueError:
            result["policy"] = {}
        result["active"] = result["status"] == "active" and (
            result["expires_at"] is None or result["expires_at"] > self._clock())
        return result

    def update_agent(self, project_id, agent_id, *, models=None, tools=None,
                     budget_kopecks=None, max_steps=None, max_tool_calls=None,
                     max_seconds=None, max_tokens=None, scopes=None,
                     policy=None, instructions=None, actor="owner"):
        project_id, agent_id = _id(project_id, "project"), _id(agent_id, "agent")
        if actor == agent_id:
            raise PermissionDenied("agents cannot modify their own grant")
        policy_value = None if policy is None else _policy(policy)
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT * FROM agents WHERE project_id=? AND agent_id=?",
                            (project_id, agent_id)).fetchone()
            if row is None:
                raise AgentNotFoundError("agent not found")
            parent = (c.execute("SELECT * FROM agents WHERE agent_id=? AND project_id=?",
                                (row["parent_id"], project_id)).fetchone()
                      if row["parent_id"] else None)
            models = json.loads(row["models"]) if models is None else _models(models)
            if policy_value is None:
                try:
                    policy_value = json.loads(row["policy_json"] or "{}")
                except ValueError:
                    policy_value = {}
            tools = json.loads(row["tools"]) if tools is None else _list(tools, "tools")
            budget = row["budget_kopecks"] if budget_kopecks is None else budget_kopecks
            instructions_value = (row["instructions"] if instructions is None
                                  else _instructions(instructions))
            if type(budget) is not int or budget < row["spent_kopecks"]:
                raise AgentBudgetError("invalid budget")
            if parent is not None and (
                not set(models) <= set(json.loads(parent["models"]))
                or not set(tools) <= set(json.loads(parent["tools"]))
                or budget > parent["budget_kopecks"] - parent["spent_kopecks"]
            ):
                raise AgentParentError("parent scope exceeded")
            if scopes is None:
                scopes = parse_scopes(row["scopes"])
            else:
                scopes = normalize_scopes(scopes, parent=parse_scopes(parent["scopes"])
                                          if parent is not None else None)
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
                    raise AgentLimitError("invalid " + name)
            c.execute("""UPDATE agents SET models=?,tools=?,budget_kopecks=?,max_steps=?,
                max_tool_calls=?,max_seconds=?,max_tokens=?,scopes=?,policy_json=?,
                instructions=? WHERE project_id=? AND agent_id=?""",
                (json.dumps(list(models)), json.dumps(list(tools)), budget,
                 values["max_steps"], values["max_tool_calls"], values["max_seconds"],
                 values["max_tokens"], json.dumps(list(scopes)),
                 json.dumps(policy_value, ensure_ascii=False), instructions_value,
                 project_id, agent_id))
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
            item["scopes"] = list(parse_scopes(item["scopes"]))
            try:
                item["policy"] = json.loads(item.pop("policy_json", "{}") or "{}")
            except ValueError:
                item["policy"] = {}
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
                raise AgentNotFoundError("agent not found")
            self._audit(c, project_id, "owner", "agent_" + ("enable" if active else "disable"),
                        None, agent_id, self._clock())
        return True

    def submit(self, project_id, agent_id, goal, *, actor=None, priority=0, parent_job=None,
               max_attempts=2, deadline=None, source="internal", job_id=None):
        project_id, agent_id = _id(project_id, "project"), _id(agent_id, "agent")
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 8192:
            raise RuntimeError_("invalid goal")
        if type(priority) is not int or not 0 <= priority <= 1000000:
            raise RuntimeError_("invalid priority")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 5:
            raise RuntimeError_("invalid attempts")
        if source not in {"internal", "gateway", "router"}:
            raise RuntimeError_("invalid source")
        if job_id is not None:
            job_id = _id(job_id, "job")
        agent = self.get_agent(project_id, agent_id)
        if not agent["active"]:
            raise RuntimeError_("agent unavailable")
        now = self._clock()
        job_id = job_id or "job-" + uuid4().hex
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            if actor not in (None, "owner", "system", agent_id):
                delegator = self._agent_or_deny(c, project_id, actor)
                require_scope(delegator, "job.delegate")
                if agent_id not in descendants(c, project_id, actor):
                    raise PermissionDenied("task assignment outside authority")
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
            try:
                c.execute("""INSERT INTO jobs(job_id,project_id,agent_id,parent_job,goal,state,
                    priority,attempts,max_attempts,deadline,cost_kopecks,source,created_at,updated_at)
                    VALUES(?,?,?,?,?,'queued',?,0,?,?,0,?,?,?)""",
                    (job_id, project_id, agent_id, parent_job, goal, priority,
                     max_attempts, deadline, source, now, now))
            except sqlite3.IntegrityError:
                raise RuntimeError_("job exists") from None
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

    def claim(self, project_id, agent_id, *, source="internal", lease_seconds=None):
        project_id, agent_id = _id(project_id, "project"), _id(agent_id, "agent")
        if source is not None and source not in {"internal", "gateway", "router"}:
            raise RuntimeError_("invalid source")
        if lease_seconds is not None and (
                type(lease_seconds) is not int or not 30 <= lease_seconds <= 3600):
            raise RuntimeError_("invalid lease")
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
            setting = c.execute("SELECT value FROM settings WHERE project_id=? AND key='parallel'",
                                (project_id,)).fetchone()
            parallel = min(self.max_parallel, max(1, int(setting[0]))) if setting else self.max_parallel
            running_sql = "SELECT count(*) FROM jobs WHERE project_id=? AND state='running'"
            running_values = [project_id]
            if source is not None:
                running_sql += " AND source=?"
                running_values.append(source)
            running = c.execute(running_sql, running_values).fetchone()[0]
            if running >= parallel:
                return None
            queued_sql = """SELECT job_id FROM jobs WHERE project_id=? AND agent_id=? AND state='queued'"""
            queued_values = [project_id, agent_id]
            if source is not None:
                queued_sql += " AND source=?"
                queued_values.append(source)
            queued_sql += " ORDER BY priority DESC, created_at LIMIT 1"
            row = c.execute(queued_sql, queued_values).fetchone()
            if row is None:
                return None
            lease_until = now + lease_seconds if lease_seconds is not None else None
            c.execute("""UPDATE jobs SET state='running', attempts=attempts+1,
                lease_until=?, lease_token=lease_token+1, updated_at=? WHERE job_id=?""",
                      (lease_until, now, row[0]))
            self._audit(c, project_id, agent_id, "job_claim", row[0], None, now)
        return self.get_job(project_id, row[0])

    def finish(self, project_id, job_id, *, actor, result=None, error=None, cost_kopecks=0,
               lease_token=None):
        project_id, job_id = _id(project_id, "project"), _id(job_id, "job")
        if type(cost_kopecks) is not int or cost_kopecks < 0:
            raise RuntimeError_("invalid cost")
        now = self._clock()
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            job = c.execute("SELECT * FROM jobs WHERE project_id=? AND job_id=?", (project_id, job_id)).fetchone()
            if job is None or job["state"] != "running":
                raise RuntimeError_("job not running")
            if job["lease_until"] is not None and lease_token != job["lease_token"]:
                raise RuntimeError_("stale lease")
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
                c.execute("""UPDATE jobs SET state='queued', error=?, lease_until=NULL,
                    updated_at=? WHERE job_id=?""", (error[:500], now, job_id))
            else:
                c.execute("""UPDATE jobs SET state=?, result=?, error=?, cost_kopecks=?,
                    lease_until=NULL, updated_at=? WHERE job_id=?""",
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
            job = c.execute("SELECT agent_id FROM jobs WHERE project_id=? AND job_id=?",
                            (project_id, job_id)).fetchone()
            if job is None:
                raise RuntimeError_("job not found")
            if actor not in {"owner", "system"} and actor != job["agent_id"]:
                delegator = self._agent_or_deny(c, project_id, actor)
                require_scope(delegator, "job.delegate")
                if job["agent_id"] not in descendants(c, project_id, actor):
                    raise PermissionDenied("cancel outside authority")
            changed = c.execute("""UPDATE jobs SET state='cancelled', lease_until=NULL,
                updated_at=? WHERE project_id=? AND job_id=?
                AND state IN ('queued','running','waiting')""",
                (now, project_id, job_id)).rowcount
            if changed != 1:
                raise RuntimeError_("job cannot be cancelled")
            self._audit(c, project_id, actor, "job_cancel", job_id, None, now)
        return self.get_job(project_id, job_id)

    def wait_for_approval(self, project_id, job_id):
        project_id, job_id = _id(project_id, "project"), _id(job_id, "job")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            updated = c.execute(
                "UPDATE jobs SET state='waiting', updated_at=? "
                "WHERE project_id=? AND job_id=? AND state='running'",
                (self._clock(), project_id, job_id),
            ).rowcount
            if updated != 1:
                raise RuntimeError_("job cannot wait")
            self._audit(c, project_id, "system", "job_wait_approval", job_id, None,
                        self._clock())

    def resume_waiting(self, project_id, job_id):
        project_id, job_id = _id(project_id, "project"), _id(job_id, "job")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            updated = c.execute(
                """UPDATE jobs SET state='queued', attempts=max(attempts-1,0),
                   updated_at=? WHERE project_id=? AND job_id=? AND state='waiting'""",
                (self._clock(), project_id, job_id),
            ).rowcount
            if updated != 1:
                raise RuntimeError_("job cannot resume")
            self._audit(c, project_id, "system", "job_resume_approval", job_id, None,
                        self._clock())

    def requeue(self, project_id, job_id):
        project_id, job_id = _id(project_id, "project"), _id(job_id, "job")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            updated = c.execute(
                "UPDATE jobs SET state='queued', lease_until=NULL, updated_at=? "
                "WHERE project_id=? AND job_id=? AND state='running'",
                (self._clock(), project_id, job_id),
            ).rowcount
            if updated != 1:
                raise RuntimeError_("job cannot be requeued")
            self._audit(c, project_id, "system", "job_requeue", job_id, None, self._clock())

    def recover(self, project_id, *, older_than=300, source="internal"):
        project_id = _id(project_id, "project")
        if source is not None and source not in {"internal", "gateway", "router"}:
            raise RuntimeError_("invalid source")
        now = self._clock()
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            sql = """UPDATE jobs SET state='queued', error='recovered',
                lease_until=NULL, updated_at=? WHERE project_id=? AND state='running'
                AND COALESCE(lease_until, updated_at)<=?"""
            values = [now, project_id, now - older_than]
            if source is not None:
                sql += " AND source=?"
                values.append(source)
            changed = c.execute(sql, values).rowcount
            self._audit(c, project_id, "system", "job_recover", None, str(changed), now)
        return changed

    @staticmethod
    def _execution_value(state):
        if not isinstance(state, dict):
            raise RuntimeError_("invalid execution state")
        try:
            encoded = json.dumps(state, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            raise RuntimeError_("invalid execution state") from None
        if len(encoded) > 262144:
            raise RuntimeError_("execution state too large")
        return encoded

    def save_execution(self, project_id, job_id, state):
        project_id, job_id = _id(project_id, "project"), _id(job_id, "job")
        encoded = self._execution_value(state)
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT state FROM jobs WHERE project_id=? AND job_id=?",
                            (project_id, job_id)).fetchone()
            if row is None:
                raise RuntimeError_("job not found")
            if row[0] in {"done", "failed", "cancelled"}:
                raise RuntimeError_("job finished")
            c.execute("UPDATE jobs SET state_json=?, updated_at=? WHERE job_id=?",
                      (encoded, self._clock(), job_id))
        return True

    def execution(self, project_id, job_id):
        project_id, job_id = _id(project_id, "project"), _id(job_id, "job")
        with closing(self._db()) as c:
            row = c.execute("SELECT state_json FROM jobs WHERE project_id=? AND job_id=?",
                            (project_id, job_id)).fetchone()
        if row is None:
            raise RuntimeError_("job not found")
        if not row[0]:
            return None
        try:
            value = json.loads(row[0])
        except ValueError:
            raise RuntimeError_("invalid execution state") from None
        return value if isinstance(value, dict) else None

    def request_tool(self, project_id, job_id, agent_id, tool, arguments, call_id,
                     *, timeout_seconds=300):
        project_id = _id(project_id, "project")
        job_id, agent_id, call_id = (_id(job_id, "job"), _id(agent_id, "agent"),
                                     _id(call_id, "call"))
        tool = _id(tool, "tool")
        if type(timeout_seconds) is not int or not 30 <= timeout_seconds <= 3600:
            raise RuntimeError_("invalid tool timeout")
        if not isinstance(arguments, dict):
            raise RuntimeError_("invalid tool arguments")
        try:
            args = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            raise RuntimeError_("invalid tool arguments") from None
        if len(args) > 32768:
            raise RuntimeError_("tool arguments too large")
        now = self._clock()
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            job = c.execute("SELECT agent_id,state FROM jobs WHERE project_id=? AND job_id=?",
                            (project_id, job_id)).fetchone()
            if job is None or job["agent_id"] != agent_id:
                raise RuntimeError_("job not found")
            if job["state"] in {"done", "failed", "cancelled"}:
                raise RuntimeError_("job finished")
            existing = c.execute(
                "SELECT request_id FROM tool_requests WHERE job_id=? AND call_id=?",
                (job_id, call_id)).fetchone()
            if existing is not None:
                return self.get_tool_request(project_id, existing[0])
            request_id = "tool-" + uuid4().hex
            c.execute("""INSERT INTO tool_requests(request_id,project_id,job_id,agent_id,
                call_id,tool,arguments_json,status,attempts,lease_until,lease_token,
                created_at,updated_at) VALUES(?,?,?,?,?,?,?,'pending',0,NULL,0,?,?)""",
                (request_id, project_id, job_id, agent_id, call_id, tool, args, now, now))
            c.execute("""UPDATE jobs SET state='waiting_tool', lease_until=NULL,
                updated_at=? WHERE job_id=?""", (now, job_id))
            self._audit(c, project_id, agent_id, "tool_request", job_id, tool, now)
        return self.get_tool_request(project_id, request_id)

    def tool_request_for_call(self, project_id, job_id, call_id):
        project_id = _id(project_id, "project")
        job_id, call_id = _id(job_id, "job"), _id(call_id, "call")
        with closing(self._db()) as c:
            row = c.execute(
                "SELECT request_id FROM tool_requests WHERE project_id=? AND job_id=? "
                "AND call_id=?", (project_id, job_id, call_id)).fetchone()
        if row is None:
            return None
        return self.get_tool_request(project_id, row[0])

    def get_tool_request(self, project_id, request_id):
        project_id, request_id = _id(project_id, "project"), _id(request_id, "tool")
        with closing(self._db()) as c:
            row = c.execute(
                "SELECT * FROM tool_requests WHERE project_id=? AND request_id=?",
                (project_id, request_id)).fetchone()
        if row is None:
            raise RuntimeError_("tool request not found")
        item = dict(row)
        for field in ("arguments_json", "result_json"):
            if item.get(field):
                try:
                    item[field[:-5]] = json.loads(item[field])
                except ValueError:
                    item[field[:-5]] = None
            item.pop(field, None)
        return item

    def claim_tool(self, project_id, agent_id, *, lease_seconds=300):
        project_id, agent_id = _id(project_id, "project"), _id(agent_id, "agent")
        if type(lease_seconds) is not int or not 30 <= lease_seconds <= 3600:
            raise RuntimeError_("invalid lease")
        now = self._clock()
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                """SELECT request_id FROM tool_requests WHERE project_id=? AND agent_id=?
                   AND (status='pending' OR (status='claimed' AND lease_until<=?))
                   ORDER BY created_at LIMIT 1""",
                (project_id, agent_id, now)).fetchone()
            if row is None:
                return None
            c.execute("""UPDATE tool_requests SET status='claimed', attempts=attempts+1,
                lease_until=?, lease_token=lease_token+1, updated_at=?
                WHERE request_id=?""",
                (now + lease_seconds, now, row[0]))
            self._audit(c, project_id, agent_id, "tool_claim", row[0], None, now)
        return self.get_tool_request(project_id, row[0])

    def complete_tool(self, project_id, request_id, lease_token, *, result=None,
                      error=None):
        project_id, request_id = _id(project_id, "project"), _id(request_id, "tool")
        if type(lease_token) is not int or lease_token < 1:
            raise RuntimeError_("invalid lease token")
        if error is not None and (not isinstance(error, str) or len(error) > 2000):
            raise RuntimeError_("invalid tool error")
        encoded = None
        if result is not None:
            try:
                encoded = json.dumps(result, ensure_ascii=False, sort_keys=True)
            except (TypeError, ValueError):
                raise RuntimeError_("invalid tool result") from None
            if len(encoded) > 65536:
                raise RuntimeError_("tool result too large")
        now = self._clock()
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT * FROM tool_requests WHERE project_id=? AND request_id=?",
                (project_id, request_id)).fetchone()
            if row is None:
                raise RuntimeError_("tool request not found")
            if row["status"] in {"done", "failed", "cancelled"}:
                return self.get_tool_request(project_id, request_id)
            if row["status"] != "claimed" or row["lease_token"] != lease_token:
                raise RuntimeError_("stale tool lease")
            status = "failed" if error else "done"
            c.execute("""UPDATE tool_requests SET status=?, result_json=?, error=?,
                lease_until=NULL, updated_at=? WHERE request_id=?""",
                (status, encoded, error, now, request_id))
            c.execute("""UPDATE jobs SET state='queued', lease_until=NULL, updated_at=?
                WHERE project_id=? AND job_id=? AND state='waiting_tool'""",
                (now, project_id, row["job_id"]))
            self._audit(c, project_id, row["agent_id"], "tool_" + status,
                        row["job_id"], row["tool"], now)
        return self.get_tool_request(project_id, request_id)

    def cancel_tool(self, project_id, request_id, *, actor="owner"):
        project_id, request_id = _id(project_id, "project"), _id(request_id, "tool")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            changed = c.execute(
                """UPDATE tool_requests SET status='cancelled', lease_until=NULL,
                   updated_at=? WHERE project_id=? AND request_id=?
                   AND status IN ('pending','claimed')""",
                (self._clock(), project_id, request_id)).rowcount
            if changed != 1:
                raise RuntimeError_("tool request cannot be cancelled")
            self._audit(c, project_id, actor, "tool_cancel", request_id, None,
                        self._clock())
        return True

    def expire_tool_requests(self, project_id, *, older_than=300):
        """Fail timed-out tool requests; queue jobs so the executor can settle safely."""
        project_id = _id(project_id, "project")
        if type(older_than) is not int or older_than < 30:
            raise RuntimeError_("invalid tool timeout")
        now = self._clock()
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            rows = c.execute(
                """SELECT request_id, job_id FROM tool_requests WHERE project_id=?
                   AND status IN ('pending','claimed') AND created_at<=?""",
                (project_id, now - older_than)).fetchall()
            for request_id, job_id in rows:
                c.execute("""UPDATE tool_requests SET status='failed',
                    error='tool_timeout', lease_until=NULL, updated_at=?
                    WHERE request_id=?""", (now, request_id))
                c.execute("""UPDATE jobs SET state='queued', error='tool_timeout',
                    lease_until=NULL, updated_at=? WHERE project_id=? AND job_id=?
                    AND state='waiting_tool'""", (now, project_id, job_id))
            if rows:
                self._audit(c, project_id, "system", "tool_timeout", None,
                            str(len(rows)), now)
        return len(rows)

    def _agent_or_deny(self, c, project_id, agent_id):
        row = c.execute("SELECT * FROM agents WHERE project_id=? AND agent_id=?",
                        (project_id, agent_id)).fetchone()
        if row is None:
            raise PermissionDenied("agent not found")
        agent = dict(row)
        agent["active"] = agent["status"] == "active" and (
            agent["expires_at"] is None or agent["expires_at"] > self._clock())
        return agent

    def authorize(self, project_id, agent_id, action):
        project_id, agent_id = _id(project_id, "project"), _id(agent_id, "agent")
        with closing(self._db()) as c:
            agent = self._agent_or_deny(c, project_id, agent_id)
        return require_scope(agent, action)

    @staticmethod
    def _scope_owner(scope_key):
        if scope_key == "project":
            return None
        if isinstance(scope_key, str) and scope_key.startswith("agent:"):
            return scope_key.split(":", 1)[1]
        raise RuntimeError_("invalid memory scope")

    def remember(self, project_id, scope_key, content, *, actor=None, dedupe=True):
        project_id = _id(project_id, "project")
        owner = self._scope_owner(scope_key)
        if not isinstance(content, str) or not content.strip() or len(content) > 8192:
            raise RuntimeError_("invalid memory content")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            if owner is not None:
                agent = self._agent_or_deny(c, project_id, owner)
                if actor is not None:
                    if actor != owner:
                        raise PermissionDenied("memory write denied")
                    require_scope(agent, "memory.write.own")
            elif actor is not None:
                agent = self._agent_or_deny(c, project_id, actor)
                require_scope(agent, "memory.write.project")
            if dedupe and c.execute(
                "SELECT 1 FROM memory WHERE project_id=? AND scope_key=? AND content=? LIMIT 1",
                (project_id, scope_key, content),
            ).fetchone():
                return True
            c.execute("INSERT INTO memory(project_id,scope_key,content,created_at) VALUES(?,?,?,?)",
                      (project_id, scope_key, content, self._clock()))
        return True

    def recall(self, project_id, scope_key, *, limit=20, actor=None, include_project=True):
        project_id = _id(project_id, "project")
        owner = self._scope_owner(scope_key)
        with closing(self._db()) as c:
            if actor is None:
                scopes = [scope_key]
                if include_project and scope_key != "project":
                    scopes.append("project")
            else:
                agent = self._agent_or_deny(c, project_id, actor)
                scopes = []
                if owner is not None:
                    if owner != actor:
                        raise PermissionDenied("memory read denied")
                    require_scope(agent, "memory.read.own")
                    scopes.append(scope_key)
                if scope_key == "project" or include_project:
                    require_scope(agent, "memory.read.project")
                    if "project" not in scopes:
                        scopes.append("project")
            marks = ",".join("?" for _ in scopes)
            rows = c.execute(f"""SELECT memory_id,scope_key,content,created_at FROM memory
                WHERE project_id=? AND scope_key IN ({marks})
                ORDER BY memory_id DESC LIMIT ?""", (project_id, *scopes, limit)).fetchall()
        return [dict(row) for row in rows]

    def list_memory(self, project_id, scope_key=None, *, actor=None):
        project_id = _id(project_id, "project")
        with closing(self._db()) as c:
            if actor is not None:
                agent = self._agent_or_deny(c, project_id, actor)
                require_scope(agent, "memory.read.own")
                if scope_key and scope_key != f"agent:{actor}":
                    raise PermissionDenied("memory read denied")
                scope_key = f"agent:{actor}"
            if scope_key is None:
                rows = c.execute("SELECT * FROM memory WHERE project_id=? ORDER BY memory_id DESC",
                                 (project_id,)).fetchall()
            else:
                self._scope_owner(scope_key)
                rows = c.execute("SELECT * FROM memory WHERE project_id=? AND scope_key=? ORDER BY memory_id DESC",
                                 (project_id, scope_key)).fetchall()
        return [dict(row) for row in rows]

    def update_memory(self, project_id, memory_id, content):
        project_id = _id(project_id, "project")
        if type(memory_id) is not int or memory_id < 1:
            raise RuntimeError_("invalid memory id")
        if not isinstance(content, str) or not content.strip() or len(content) > 8192:
            raise RuntimeError_("invalid memory content")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("UPDATE memory SET content=? WHERE project_id=? AND memory_id=?",
                         (content, project_id, memory_id)).rowcount != 1:
                raise RuntimeError_("memory not found")
            self._audit(c, project_id, "owner", "memory_update", None, str(memory_id), self._clock())
        return True

    def delete_memory(self, project_id, memory_id):
        project_id = _id(project_id, "project")
        if type(memory_id) is not int or memory_id < 1:
            raise RuntimeError_("invalid memory id")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute("DELETE FROM memory WHERE project_id=? AND memory_id=?",
                         (project_id, memory_id)).rowcount != 1:
                raise RuntimeError_("memory not found")
            self._audit(c, project_id, "owner", "memory_delete", None, str(memory_id), self._clock())
        return True

    def send_message(self, project_id, sender, recipient, body, *, actor=None,
                     status="sent", job_id=None, reply_to=None):
        project_id, sender, recipient = _id(project_id, "project"), _id(sender, "sender"), _id(recipient, "recipient")
        if not isinstance(body, str) or not body.strip() or len(body) > 8192:
            raise RuntimeError_("invalid message")
        if status not in {"sent", "delivered", "processed", "failed"}:
            raise RuntimeError_("invalid message status")
        if actor is None:
            actor = sender
        if actor != sender:
            raise PermissionDenied("sender mismatch")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            if recipient not in {"owner", "group"}:
                self._agent_or_deny(c, project_id, recipient)
            if sender != "owner":
                agent = self._agent_or_deny(c, project_id, sender)
                require_scope(agent, "chat.send")
                if recipient == "group":
                    require_scope(agent, "chat.send.project")
                can_message(c, project_id, sender, recipient)
            if job_id is not None:
                _id(job_id, "job")
            cursor = c.execute("""INSERT INTO messages(project_id,sender,recipient,body,status,job_id,reply_to,created_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (project_id, sender, recipient, body, status, job_id, reply_to, self._clock()))
            message_id = cursor.lastrowid
            self._audit(c, project_id, sender, "message_send", job_id, recipient, self._clock())
        return self.message(project_id, message_id)

    def message(self, project_id, message_id):
        project_id = _id(project_id, "project")
        if type(message_id) is not int or message_id < 1:
            raise RuntimeError_("invalid message id")
        with closing(self._db()) as c:
            row = c.execute("SELECT * FROM messages WHERE project_id=? AND message_id=?",
                            (project_id, message_id)).fetchone()
        if row is None:
            raise RuntimeError_("message not found")
        return dict(row)

    def list_messages(self, project_id, agent_id=None, *, limit=100, actor=None, status=None):
        project_id = _id(project_id, "project")
        with closing(self._db()) as c:
            if actor is not None:
                agent = self._agent_or_deny(c, project_id, actor)
                require_scope(agent, "chat.read")
                if agent_id is not None and agent_id != actor:
                    raise PermissionDenied("chat read denied")
                agent_id = actor
            clauses, values = ["project_id=?"], [project_id]
            if agent_id is not None:
                agent_id = _id(agent_id, "agent")
                clauses.append("(sender=? OR recipient=? OR recipient='group')")
                values.extend([agent_id, agent_id])
            if status is not None:
                clauses.append("status=?")
                values.append(status)
            values.append(limit)
            rows = c.execute("SELECT * FROM messages WHERE " + " AND ".join(clauses) +
                             " ORDER BY message_id DESC LIMIT ?", values).fetchall()
        return [dict(row) for row in rows]

    def pending_messages(self, project_id, agent_id, *, limit=20):
        """Unread direct messages and recent group traffic for one agent."""
        project_id, agent_id = _id(project_id, "project"), _id(agent_id, "agent")
        with closing(self._db()) as c:
            agent = self._agent_or_deny(c, project_id, agent_id)
            require_scope(agent, "chat.read")
            rows = c.execute("""SELECT * FROM messages WHERE project_id=? AND status='sent'
                AND ((recipient=? AND sender<>?) OR (recipient='group' AND sender<>?))
                ORDER BY message_id LIMIT ?""",
                (project_id, agent_id, agent_id, agent_id, limit)).fetchall()
        return [dict(row) for row in rows]

    def set_message_status(self, project_id, message_id, status, *, actor=None):
        project_id = _id(project_id, "project")
        if status not in {"sent", "delivered", "processed", "failed"}:
            raise RuntimeError_("invalid message status")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT * FROM messages WHERE project_id=? AND message_id=?",
                            (project_id, message_id)).fetchone()
            if row is None:
                raise RuntimeError_("message not found")
            if actor is not None and actor not in {row["sender"], row["recipient"]}:
                raise PermissionDenied("message update denied")
            c.execute("UPDATE messages SET status=?, read_at=? WHERE project_id=? AND message_id=?",
                      (status, self._clock() if status == "processed" else None, project_id, message_id))
        return self.message(project_id, message_id)

    def submit_from_message(self, project_id, message_id, *, actor="owner", priority=0):
        project_id = _id(project_id, "project")
        message = self.message(project_id, message_id)
        if message["status"] != "sent" or message["job_id"] is not None:
            raise RuntimeError_("message already processed")
        recipient = message["recipient"]
        if recipient not in {"owner", "group"}:
            agent_id = recipient
        else:
            raise RuntimeError_("message has no employee recipient")
        job = self.submit(project_id, agent_id, message["body"], actor=actor, priority=priority)
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("UPDATE messages SET job_id=?, status='delivered' WHERE project_id=? AND message_id=?",
                      (job["job_id"], project_id, message_id))
        return self.get_job(project_id, job["job_id"])

    def reply_to_job(self, project_id, job_id, text, *, actor):
        project_id, job_id = _id(project_id, "project"), _id(job_id, "job")
        with closing(self._db()) as c:
            row = c.execute("SELECT * FROM messages WHERE project_id=? AND job_id=? ORDER BY message_id LIMIT 1",
                            (project_id, job_id)).fetchone()
        if row is None:
            return None
        recipient = "group" if row["recipient"] == "group" else row["sender"]
        reply = self.send_message(project_id, actor, recipient, text, actor=actor,
                                  reply_to=row["message_id"])
        self.set_message_status(project_id, row["message_id"], "processed", actor=actor)
        return reply

    def related_jobs(self, project_id, agent_id, goal, *, exclude=None, limit=3):
        project_id, agent_id = _id(project_id, "project"), _id(agent_id, "agent")
        words = {word for word in re.findall(r"[\w-]{3,}", goal.lower())}
        with closing(self._db()) as c:
            rows = c.execute("""SELECT job_id,goal,result,created_at FROM jobs
                WHERE project_id=? AND agent_id=? AND state='done' AND result IS NOT NULL
                AND job_id<>? ORDER BY created_at DESC LIMIT 50""",
                (project_id, agent_id, exclude or "")).fetchall()
        scored = []
        for row in rows:
            overlap = len(words & {word for word in re.findall(r"[\w-]{3,}", row["goal"].lower())})
            if overlap:
                scored.append((overlap, dict(row)))
        scored.sort(key=lambda item: (-item[0], -item[1]["created_at"]))
        return [item[1] for item in scored[:limit]]

    def usage(self, project_id):
        project_id = _id(project_id, "project")
        with closing(self._db()) as c:
            rows = c.execute("SELECT agent_id,state,cost_kopecks,result FROM jobs WHERE project_id=?",
                             (project_id,)).fetchall()
        agents = {}
        for row in rows:
            item = agents.setdefault(row["agent_id"], {
                "agent_id": row["agent_id"], "jobs": 0, "done": 0, "failed": 0,
                "cost_kopecks": 0, "tokens": None, "token_jobs": 0,
            })
            item["jobs"] += 1
            item["cost_kopecks"] += row["cost_kopecks"]
            if row["state"] == "done":
                item["done"] += 1
            elif row["state"] == "failed":
                item["failed"] += 1
            if row["result"]:
                try:
                    tokens = json.loads(row["result"]).get("tokens")
                except ValueError:
                    tokens = None
                if isinstance(tokens, dict) and tokens:
                    total = sum(value for value in tokens.values() if type(value) is int)
                    item["tokens"] = (item["tokens"] or 0) + total
                    item["token_jobs"] += 1
        return list(agents.values())

    def usage_by_model(self, project_id):
        project_id = _id(project_id, "project")
        with closing(self._db()) as c:
            rows = c.execute("SELECT cost_kopecks,result FROM jobs WHERE project_id=?",
                             (project_id,)).fetchall()
        models, unknown = {}, {"model_id": None, "jobs": 0, "cost_kopecks": 0,
                               "tokens": None, "token_jobs": 0}
        for row in rows:
            result = None
            if row["result"]:
                try:
                    result = json.loads(row["result"])
                except ValueError:
                    result = None
            model_id = result.get("model_id") if isinstance(result, dict) else None
            if not isinstance(model_id, str) or not model_id:
                item = unknown
            else:
                item = models.setdefault(model_id, {
                    "model_id": model_id, "jobs": 0, "cost_kopecks": 0,
                    "tokens": None, "token_jobs": 0,
                })
            item["jobs"] += 1
            item["cost_kopecks"] += row["cost_kopecks"]
            tokens = result.get("tokens") if isinstance(result, dict) else None
            if isinstance(tokens, dict) and tokens:
                item["tokens"] = (item["tokens"] or 0) + sum(
                    value for value in tokens.values() if type(value) is int)
                item["token_jobs"] += 1
        result = list(models.values())
        if unknown["jobs"]:
            result.append(unknown)
        return result

    def get_parallel(self, project_id):
        project_id = _id(project_id, "project")
        with closing(self._db()) as c:
            row = c.execute("SELECT value FROM settings WHERE project_id=? AND key='parallel'",
                            (project_id,)).fetchone()
        if row is None:
            return self.max_parallel
        return min(self.max_parallel, max(1, int(row[0])))

    def set_parallel(self, project_id, value):
        project_id = _id(project_id, "project")
        if type(value) is not int or not 1 <= value <= self.max_parallel:
            raise RuntimeError_("invalid parallelism")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT INTO settings(project_id,key,value) VALUES(?,'parallel',?) "
                      "ON CONFLICT(project_id,key) DO UPDATE SET value=excluded.value",
                      (project_id, str(value)))
            self._audit(c, project_id, "owner", "parallel_set", None, str(value), self._clock())
        return value

    def actions(self, project_id, limit=100):
        project_id = _id(project_id, "project")
        with closing(self._db()) as c:
            return [dict(row) for row in c.execute(
                "SELECT * FROM actions WHERE project_id=? ORDER BY id DESC LIMIT ?", (project_id, limit))]
