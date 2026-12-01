"""Project-facing gateway service over the shared Agent Runtime.

There is one execution system: every external task becomes an Agent Runtime
job. This module only keeps the external link (task id, idempotency, routing
metadata, lease fencing) and never stores a second job/employee/budget ledger.

A trusted worker of the calling project claims a zero-cost job, runs its own
allowlisted tools and returns the result. Model execution stays inside the
router's AgentExecutor/FinanceController chain; paid external tasks are not
enabled here.
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import re
import sqlite3
import time
from uuid import uuid4

from src.agent_permissions import PermissionDenied as AgentPermissionDenied
from src.agent_permissions import SCOPES as AGENT_SCOPES
from src.agent_runtime import AgentRuntime, RuntimeError_
from src.classifier import TaskClassifier
from src.integration_gateway import GatewayDenied, GatewayError, SCOPES as GATEWAY_SCOPES

DB_NAME = "model-router-gateway-service.sqlite3"
SERVICE_VERSION = 2
MAX_TEXT = 8192
MAX_RESULT = 32768
LEASE_SECONDS = 300
STATUSES = {"queued", "claimed", "waiting", "done", "failed", "cancelled"}


def _text(value, name, maximum=MAX_TEXT):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise GatewayError("invalid " + name)
    if any(ord(character) < 32 and character not in "\n\t" for character in value):
        raise GatewayError("invalid " + name)
    return value.strip()


def _optional_text(value, name, maximum=MAX_TEXT):
    if value is None:
        return None
    return _text(value, name, maximum)


def _optional_instructions(value):
    """Instructions may be cleared, but never contain control characters."""
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 8000:
        raise GatewayError("invalid instructions")
    if any(ord(character) < 32 and character not in "\n\r\t" for character in value):
        raise GatewayError("invalid instructions")
    return value.strip()


def _integer(value, name, low=0, high=2**63 - 1):
    if type(value) is not int or not low <= value <= high:
        raise GatewayError("invalid " + name)
    return value


def _identifier(value, name):
    from src.integration_gateway import _identifier as validate
    return validate(value, name)


_TOOL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


def _tool_identifier(value, name):
    if not isinstance(value, str) or not _TOOL_ID.fullmatch(value):
        raise GatewayError("invalid " + name)
    return value


def _list(value, name, maximum=128):
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise GatewayError("invalid " + name)
    if len(value) > maximum or any(not isinstance(item, str) for item in value):
        raise GatewayError("invalid " + name)
    return tuple(sorted(set(value)))


def _safe_result(value):
    if value is None:
        return None
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    if len(encoded) > MAX_RESULT:
        raise GatewayError("result too large")
    return encoded


class GatewayService:
    def __init__(self, gateway, *, runtime, catalog=None, router=None,
                 shutdown=None, paid_execution=False, owner_authority=None,
                 clock=None):
        if runtime is None:
            raise GatewayError("agent runtime required")
        self.gateway = gateway
        self.runtime = runtime
        self.catalog = catalog
        self.router = router
        self.shutdown = shutdown
        if type(paid_execution) is not bool:
            raise GatewayError("invalid paid execution flag")
        self.paid_execution = paid_execution
        self.owner_authority = owner_authority
        self.path = gateway.directory / DB_NAME
        self._clock = clock if callable(clock) else lambda: int(time.time())
        self.initialize()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS task_links(
                    task_id TEXT PRIMARY KEY NOT NULL,
                    project_id TEXT NOT NULL,
                    job_id TEXT NOT NULL UNIQUE,
                    external_id TEXT,
                    agent_id TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    priority INTEGER NOT NULL,
                    parent_task_id TEXT,
                    max_cost_kopecks INTEGER NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'tool',
                    routing_json TEXT,
                    request_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )"""
            )
            link_columns = {row[1] for row in connection.execute(
                "PRAGMA table_info(task_links)")}
            if "kind" not in link_columns:
                connection.execute(
                    "ALTER TABLE task_links ADD COLUMN kind TEXT NOT NULL DEFAULT 'tool'")
            connection.execute(
                """CREATE INDEX IF NOT EXISTS task_links_project
                   ON task_links(project_id, created_at)"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS idempotency(
                    project_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    path TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    PRIMARY KEY(project_id, idempotency_key)
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS events(
                    event_id TEXT PRIMARY KEY NOT NULL,
                    project_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    subject_id TEXT,
                    detail TEXT,
                    created_at INTEGER NOT NULL
                )"""
            )

    def _connect(self):
        if not self.path.is_file():
            raise GatewayError("gateway service not initialized")
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    def _audit(self, connection, project_id, action, subject_id=None, detail=None):
        connection.execute(
            "INSERT INTO events(event_id,project_id,action,subject_id,detail,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (uuid4().hex, project_id, action, subject_id,
             (detail or "")[:500], self._clock()),
        )

    def _link(self, connection, project_id, task_id):
        return connection.execute(
            "SELECT * FROM task_links WHERE project_id=? AND task_id=?",
            (project_id, task_id)).fetchone()

    def _job(self, link):
        try:
            return self._ensure_job(link)
        except RuntimeError_:
            raise GatewayDenied("task job unavailable") from None

    def _task(self, link, job=None):
        job = job or self._job(link)
        state = {"running": "claimed"}.get(job["state"], job["state"])
        result = None
        if job["result"]:
            try:
                result = json.loads(job["result"])
            except ValueError:
                result = None
        routing = None
        if link["routing_json"]:
            try:
                routing = json.loads(link["routing_json"])
            except ValueError:
                routing = None
        return {
            "task_id": link["task_id"],
            "project_id": link["project_id"],
            "job_id": link["job_id"],
            "external_id": link["external_id"],
            "agent_id": job["agent_id"],
            "parent_task_id": link["parent_task_id"],
            "goal": job["goal"],
            "status": state,
            "priority": job["priority"],
            "attempts": job["attempts"],
            "max_cost_kopecks": link["max_cost_kopecks"],
            "kind": link["kind"],
            "cost_kopecks": job["cost_kopecks"],
            "result": result,
            "error": job["error"],
            "routing": routing,
            "lease_until": job["lease_until"],
            "created_at": link["created_at"],
            "updated_at": job["updated_at"],
        }

    @staticmethod
    def _employee(row):
        return {
            "agent_id": row["agent_id"], "project_id": row["project_id"],
            "parent_id": row["parent_id"], "role": row["role"],
            "instructions": row.get("instructions") or "",
            "models": row["models"], "tools": row["tools"],
            "scopes": row["scopes"], "policy": row.get("policy") or {},
            "budget_kopecks": row["budget_kopecks"],
            "spent_kopecks": row["spent_kopecks"],
            "status": "active" if row["active"] else "disabled",
            "temporary": bool(row["temporary"]), "expires_at": row["expires_at"],
            "max_steps": row["max_steps"], "max_tool_calls": row["max_tool_calls"],
            "max_seconds": row["max_seconds"], "max_tokens": row["max_tokens"],
            "depth": row["depth"], "created_at": row["created_at"],
        }

    def _request_hash(self, body):
        encoded = json.dumps(body, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def status(self, principal, body=None):
        project = principal["project_id"]
        jobs = self.runtime.list_jobs(project, limit=1000)
        counts = {}
        for job in jobs:
            if job.get("source") != "gateway":
                continue
            state = {"running": "claimed"}.get(job["state"], job["state"])
            counts[state] = counts.get(state, 0) + 1
        return {"service_version": SERVICE_VERSION, "project_id": project,
                "tasks": counts, "employees": len(self.runtime.list_agents(project)),
                "budget": self.gateway.budget_status(project),
                "paid_execution": self.paid_execution,
                "scopes": sorted(principal["scopes"])}

    def catalog_view(self, principal, body=None):
        if self.catalog is None:
            raise GatewayError("catalog unavailable")
        providers = [
            {"provider_id": item["provider_id"], "name": item["name"],
             "protocol": item["protocol"], "active": bool(item["is_active"]),
             "verified": bool(item["verified"])}
            for item in self.catalog.list_providers()
        ]
        models = []
        for item in self.catalog.list_models():
            configuration = self.catalog.model_configuration(item["model_id"])
            models.append({
                "model_id": item["model_id"], "provider_id": item["provider_id"],
                "name": item["name"], "complexity_level": item["complexity_level"],
                "context_window_tokens": item["context_window_tokens"],
                "max_output_tokens": item["max_output_tokens"],
                "capabilities": list(configuration.get("capabilities") or ()),
                "active": bool(item["is_active"]), "verified": bool(item["verified"]),
            })
        return {"providers": providers, "models": models}

    def estimate(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        goal = _text(body.get("goal"), "goal", MAX_TEXT)
        classification = TaskClassifier().classify(goal)
        result = {"project_id": principal["project_id"],
                  "complexity_level": body.get("complexity_level")
                  or classification["complexity_level"],
                  "classification": classification,
                  "execution_allowed": False,
                  "paid_execution": self.paid_execution}
        if self.catalog is None or self.router is None:
            return {**result, "reason": "routing_unavailable"}
        tokens = body.get("tokens")
        if tokens is None:
            input_tokens = _integer(body.get("input_tokens", 0), "input tokens")
            output_tokens = _integer(body.get("output_tokens", 0), "output tokens")
            tokens = [input_tokens, output_tokens, 0, 0, 0]
        if (not isinstance(tokens, list) or len(tokens) != 5
                or any(type(value) is not int or value < 0 for value in tokens)):
            raise GatewayError("invalid tokens")
        try:
            recommendation = self.router.recommend(
                goal, tokens=tokens,
                capabilities=_list(body.get("capabilities"), "capabilities"),
                complexity_level=result["complexity_level"],
                mode=body.get("mode", "balanced"),
                streaming=bool(body.get("streaming", False)),
            )
        except ValueError:
            raise GatewayError("invalid routing parameters") from None
        return {**result,
                "recommended_model_id": recommendation.get("recommended_model_id"),
                "recommended_provider_id": recommendation.get("recommended_provider_id"),
                "estimated_cost_kopecks": recommendation.get("estimated_cost_kopecks"),
                "max_cost_kopecks": recommendation.get("max_cost_kopecks"),
                "requires_approval": recommendation.get("requires_approval"),
                "reason": recommendation.get("reason"),
                "excluded_candidates": recommendation.get("excluded_candidates", []),
                "execution_allowed": False,
                "paid_execution": self.paid_execution}

    def _ensure_ai_allowed(self):
        if self.shutdown is None:
            return
        try:
            stopped = self.shutdown.is_stopped()
        except Exception:
            # Fail closed: an unreadable emergency state must not allow AI work.
            raise GatewayDenied("emergency state unavailable") from None
        if stopped:
            raise GatewayDenied("router emergency stop")

    def _employee_active(self, project_id, agent_id):
        try:
            agent = self.runtime.get_agent(project_id, agent_id)
        except RuntimeError_:
            raise GatewayDenied("employee not registered") from None
        if not agent["active"]:
            raise GatewayDenied("employee disabled")
        return agent

    def create_employee(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        project = principal["project_id"]
        agent_id = _identifier(body.get("agent_id"), "agent id")
        parent_id = body.get("parent_id")
        if parent_id is not None:
            parent_id = _identifier(parent_id, "parent id")
        role = _text(body.get("role"), "role", 128)
        instructions = _optional_instructions(body.get("instructions"))
        models = _list(body.get("models"), "models")
        tools = _list(body.get("tools"), "tools")
        scopes = _list(body.get("scopes"), "scopes")
        for item in models + tools:
            _tool_identifier(item, "model or tool id")
        for scope in scopes:
            _identifier(scope.replace(".", "_"), "scope")
            if scope in GATEWAY_SCOPES and scope not in AGENT_SCOPES:
                raise GatewayError("gateway scope belongs to the project, not an employee")
            if scope not in AGENT_SCOPES:
                raise GatewayError("unknown employee scope")
        model_policy = body.get("model_policy")
        if model_policy is not None and not isinstance(model_policy, dict):
            raise GatewayError("invalid model policy")
        budget = _integer(body.get("budget_kopecks", 0), "budget")
        if budget > principal.get("budget_kopecks", 0):
            raise GatewayDenied("employee budget exceeds project quota")
        expires = body.get("expires_at")
        if expires is not None:
            expires = _integer(expires, "expires at", 1)
        now = self._clock()
        existing = None
        try:
            existing = self.runtime.get_agent(project, agent_id)
        except RuntimeError_:
            pass
        try:
            if existing is None:
                ttl = None
                if expires is not None:
                    ttl = expires - now
                    if not 30 <= ttl <= 86400:
                        raise GatewayDenied("employee expiry must be within 30..86400 seconds")
                agent = self.runtime.register_agent(
                    agent_id, project, role, actor="owner", parent_id=parent_id,
                    models=models, tools=tools, budget_kopecks=budget,
                    temporary=expires is not None, ttl_seconds=ttl,
                    scopes=list(scopes), policy=model_policy,
                    instructions=instructions or "")
                created = True
            else:
                if existing["role"] != role or existing["parent_id"] != parent_id:
                    raise GatewayDenied("employee identity is immutable")
                if scopes and not set(scopes) <= set(existing["scopes"]):
                    raise GatewayDenied("employee scopes cannot be widened here")
                agent = self.runtime.update_agent(
                    project, agent_id, models=models, tools=tools,
                    budget_kopecks=budget, scopes=list(scopes) if scopes else None,
                    policy=model_policy, instructions=instructions)
                self.runtime.set_status(project, agent_id, True)
                agent = self.runtime.get_agent(project, agent_id)
                created = False
        except GatewayDenied:
            raise
        except (RuntimeError_, AgentPermissionDenied) as error:
            raise GatewayDenied(str(error) or "employee rejected") from None
        return {"employee": self._employee(agent), "created": created}

    def list_employees(self, principal, body=None):
        project = principal["project_id"]
        rows = self.runtime.list_agents(project)
        return {"employees": [self._employee(row) for row in rows]}

    def revoke_employee(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        project = principal["project_id"]
        agent_id = _identifier(body.get("agent_id"), "agent id")
        try:
            self.runtime.set_status(project, agent_id, False)
        except RuntimeError_:
            raise GatewayDenied("employee not found") from None
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._audit(connection, project, "employee_revoke", agent_id)
        return {"agent_id": agent_id, "disabled": True}

    def _routing(self, body):
        if self.router is None:
            return None
        tokens = body.get("tokens")
        if tokens is None:
            return None
        if (not isinstance(tokens, list) or len(tokens) != 5
                or any(type(value) is not int or value < 0 for value in tokens)):
            raise GatewayError("invalid tokens")
        try:
            result = self.router.recommend(
                _text(body.get("goal"), "goal", MAX_TEXT), tokens=tokens,
                capabilities=_list(body.get("capabilities"), "capabilities"),
                mode=body.get("mode", "balanced"),
            )
        except ValueError:
            return {"reason": "routing_unavailable"}
        return {key: result.get(key) for key in (
            "complexity_level", "recommended_model_id", "recommended_provider_id",
            "estimated_cost_kopecks", "max_cost_kopecks", "requires_approval",
            "reason", "excluded_candidates")}

    def _ensure_job(self, link):
        try:
            return self.runtime.get_job(link["project_id"], link["job_id"])
        except RuntimeError_:
            request = json.loads(link["request_json"])
            try:
                return self.runtime.submit(
                    link["project_id"], request["agent_id"], request["goal"],
                    priority=request["priority"], parent_job=request["parent_job"],
                    max_attempts=1,
                    source=request.get("source", "gateway"), job_id=link["job_id"])
            except RuntimeError_ as error:
                if "exists" in str(error):
                    return self.runtime.get_job(link["project_id"], link["job_id"])
                raise

    def create_task(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        self._ensure_ai_allowed()
        project = principal["project_id"]
        goal = _text(body.get("goal"), "goal", MAX_TEXT)
        agent_id = _identifier(body.get("agent_id"), "agent id")
        external_id = _optional_text(body.get("external_id"), "external id", 256)
        priority = _integer(body.get("priority", 0), "priority", 0, 1000000)
        parent = body.get("parent_task_id")
        if parent is not None:
            parent = _identifier(parent, "parent task id")
        max_cost = _integer(body.get("max_cost_kopecks", 0), "max cost")
        kind = "model" if max_cost > 0 else "tool"
        if kind == "model" and not self.paid_execution:
            raise GatewayDenied("paid execution is not enabled")
        source = "router" if kind == "model" else "gateway"
        idem = body.get("idempotency_key")
        idem_key = _text(idem, "idempotency key", 128) if idem is not None else None
        digest = self._request_hash(body)
        self._employee_active(project, agent_id)
        routing = self._routing({**body, "goal": goal})
        now = self._clock()
        task_id = "task-" + uuid4().hex
        job_id = "gwjob-" + uuid4().hex
        parent_job = None
        if parent is not None:
            parent_link = self._link_or_none(project, parent)
            if parent_link is None:
                raise GatewayDenied("parent task not found")
            parent_job = parent_link["job_id"]
        request = json.dumps({"agent_id": agent_id, "goal": goal,
                              "priority": priority, "parent_job": parent_job,
                              "source": source, "kind": kind},
                             ensure_ascii=False, sort_keys=True)
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                if idem_key is not None:
                    saved = connection.execute(
                        "SELECT path,request_hash,response_json FROM idempotency "
                        "WHERE project_id=? AND idempotency_key=?",
                        (project, idem_key)).fetchone()
                    if saved is not None:
                        if saved["path"] != "/v1/tasks" or saved["request_hash"] != digest:
                            raise GatewayDenied("idempotency conflict")
                        return json.loads(saved["response_json"])
                connection.execute(
                    """INSERT INTO task_links(task_id,project_id,job_id,external_id,
                         agent_id,goal,priority,parent_task_id,max_cost_kopecks,kind,
                         routing_json,request_json,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (task_id, project, job_id, external_id, agent_id, goal, priority,
                     parent, max_cost, kind,
                     json.dumps(routing, ensure_ascii=False) if routing else None,
                     request, now, now),
                )
                try:
                    self.runtime.submit(
                        project, agent_id, goal, priority=priority, parent_job=parent_job,
                        max_attempts=1, source=source, job_id=job_id)
                except RuntimeError_ as error:
                    connection.rollback()
                    raise GatewayDenied("task submit denied: " + str(error)) from None
                self._audit(connection, project, "task_create", task_id, agent_id)
                link = self._link(connection, project, task_id)
                response = {"task": self._task(link), "idempotency_key": idem_key,
                            "paid_execution": kind == "model"}
                if idem_key is not None:
                    connection.execute(
                        "INSERT INTO idempotency(project_id,idempotency_key,path,"
                        "request_hash,response_json,created_at) VALUES(?,?,?,?,?,?)",
                        (project, idem_key, "/v1/tasks", digest,
                         json.dumps(response, ensure_ascii=False, sort_keys=True),
                         now),
                    )
                    self._audit(connection, project, "idempotent_replay_store", idem_key)
                return response
        except sqlite3.IntegrityError:
            if idem_key is None:
                raise GatewayError("task conflict") from None
            with closing(self._connect()) as connection:
                saved = connection.execute(
                    "SELECT path,request_hash,response_json FROM idempotency "
                    "WHERE project_id=? AND idempotency_key=?",
                    (project, idem_key)).fetchone()
            if saved is None or saved["path"] != "/v1/tasks" or saved["request_hash"] != digest:
                raise GatewayDenied("idempotency conflict") from None
            return json.loads(saved["response_json"])

    def _link_or_none(self, project_id, task_id):
        with closing(self._connect()) as connection:
            return self._link(connection, project_id, task_id)

    def task_status(self, principal, body):
        task_id = _identifier((body or {}).get("task_id"), "task id")
        link = self._link_or_none(principal["project_id"], task_id)
        if link is None:
            raise GatewayDenied("task not found")
        return {"task": self._task(link)}

    def list_tasks(self, principal, body=None):
        project = principal["project_id"]
        body = body or {}
        status = body.get("status")
        if status is not None and status not in STATUSES:
            raise GatewayError("invalid status")
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM task_links WHERE project_id=? "
                "ORDER BY created_at LIMIT 100", (project,)).fetchall()
        tasks = []
        for link in rows:
            try:
                task = self._task(link)
            except GatewayDenied:
                continue
            if status is None or task["status"] == status:
                tasks.append(task)
        return {"tasks": tasks}

    def claim_task(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        self._ensure_ai_allowed()
        project = principal["project_id"]
        agent_id = _identifier(body.get("agent_id"), "agent id")
        self._employee_active(project, agent_id)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            # Fencing: only jobs whose lease has expired are returned to the
            # queue. A live worker keeps its lease and its result token.
            self.runtime.recover(project, older_than=0, source="gateway")
            try:
                job = self.runtime.claim(
                    project, agent_id, source="gateway", lease_seconds=LEASE_SECONDS)
            except RuntimeError_:
                raise GatewayDenied("employee unavailable") from None
            if job is None:
                return {"task": None}
            link = self._link_by_job(connection, project, job["job_id"])
            if link is None:
                # An orphan gateway job (link commit failed) must not starve
                # the queue by being requeued forever.
                try:
                    self.runtime.finish(project, job["job_id"],
                                        actor=job["agent_id"],
                                        error="orphan task")
                except RuntimeError_:
                    pass
                return {"task": None}
            self._audit(connection, project, "task_claim", link["task_id"], agent_id)
            return {"task": self._task(link, job), "lease_token": job["lease_token"]}

    def _link_by_job(self, connection, project_id, job_id):
        return connection.execute(
            "SELECT * FROM task_links WHERE project_id=? AND job_id=?",
            (project_id, job_id)).fetchone()

    def complete_task(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        project = principal["project_id"]
        task_id = _identifier(body.get("task_id"), "task id")
        status = body.get("status", "done")
        if status not in {"done", "failed"}:
            raise GatewayError("invalid result status")
        if body.get("cost_kopecks") not in (None, 0):
            raise GatewayError("cost is assigned by the router, not the client")
        token = _integer(body.get("lease_token"), "lease token", 1)
        result = _safe_result(body.get("result"))
        error = _optional_text(body.get("error"), "error", 2000)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            link = self._link(connection, project, task_id)
            if link is None:
                raise GatewayDenied("task not found")
            if link["kind"] == "model":
                raise GatewayDenied("model task is completed by the router")
            job = self.runtime.get_job(project, link["job_id"])
            if job["state"] in {"done", "failed", "cancelled"}:
                return {"task": self._task(link, job)}
            if job["state"] != "running":
                raise GatewayDenied("task is not claimed")
            try:
                self.runtime.finish(
                    project, link["job_id"], actor=link["agent_id"],
                    result=json.loads(result) if result is not None else None,
                    error=error, cost_kopecks=0, lease_token=token)
            except RuntimeError_ as failure:
                if "stale lease" in str(failure):
                    raise GatewayDenied("stale lease") from None
                raise GatewayDenied("result rejected") from None
            self._audit(connection, project, "task_" + status, task_id)
            if status == "done":
                try:
                    self.runtime.remember(
                        project, "agent:" + link["agent_id"],
                        f"task {task_id}: {str(result or '')[:400]}",
                        actor=link["agent_id"])
                except Exception:
                    pass
            job = self.runtime.get_job(project, link["job_id"])
            return {"task": self._task(link, job)}

    def cancel_task(self, principal, body):
        task_id = _identifier((body or {}).get("task_id"), "task id")
        project = principal["project_id"]
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            link = self._link(connection, project, task_id)
            if link is None:
                raise GatewayDenied("task not found")
            job = self.runtime.get_job(project, link["job_id"])
            if job["state"] in {"done", "failed", "cancelled"}:
                raise GatewayDenied("task already finished")
            try:
                self.runtime.cancel(project, link["job_id"], actor="owner")
            except RuntimeError_:
                raise GatewayDenied("task cannot be cancelled") from None
            self._audit(connection, project, "task_cancel", task_id)
        return {"task_id": task_id, "cancelled": True}

    def delegate_task(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        parent = _identifier(body.get("parent_task_id"), "parent task id")
        child_body = {
            "goal": body.get("goal"), "agent_id": body.get("agent_id"),
            "priority": body.get("priority", 0),
            "max_cost_kopecks": body.get("max_cost_kopecks", 0),
            "external_id": body.get("external_id"),
            "parent_task_id": parent,
            "idempotency_key": body.get("idempotency_key"),
            "tokens": body.get("tokens"),
            "capabilities": body.get("capabilities"),
            "mode": body.get("mode", "balanced"),
        }
        return self.create_task(principal, child_body)

    def analytics(self, principal, body=None):
        project = principal["project_id"]
        with closing(self._connect()) as connection:
            links = connection.execute(
                "SELECT * FROM task_links WHERE project_id=?", (project,)).fetchall()
        by_agent, total = {}, {"count": 0, "cost_kopecks": 0}
        for link in links:
            try:
                job = self.runtime.get_job(project, link["job_id"])
            except RuntimeError_:
                continue
            bucket = by_agent.setdefault(
                job["agent_id"], {"agent_id": job["agent_id"], "count": 0,
                                  "cost_kopecks": 0, "statuses": {}})
            bucket["count"] += 1
            bucket["cost_kopecks"] += job["cost_kopecks"]
            bucket["statuses"][job["state"]] = bucket["statuses"].get(job["state"], 0) + 1
            total["count"] += 1
            total["cost_kopecks"] += job["cost_kopecks"]
        return {"project_id": project, "total": total,
                "by_agent": sorted(by_agent.values(), key=lambda item: item["agent_id"]),
                "budget": self.gateway.budget_status(project),
                "paid_execution": self.paid_execution}

    def admin_action(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        if self.owner_authority is None:
            raise GatewayDenied("owner assertion unavailable")
        action = body.get("action")
        if action not in {"assign_model", "set_budget", "set_permissions",
                          "stop_employee", "emergency_stop"}:
            raise GatewayError("unsupported admin action")
        params = body.get("params") or {}
        if not isinstance(params, dict):
            raise GatewayError("invalid admin parameters")
        token = body.get("assertion")
        project = principal["project_id"]
        try:
            self.owner_authority.verify(token, project, action, params)
        except Exception:
            raise GatewayDenied("owner assertion rejected") from None
        agent_id = params.get("agent_id")
        try:
            if action == "assign_model":
                self.runtime.update_agent(
                    project, _identifier(agent_id, "agent id"),
                    models=_list(params.get("models"), "models"), actor="owner")
            elif action == "set_budget":
                self.runtime.update_agent(
                    project, _identifier(agent_id, "agent id"),
                    budget_kopecks=_integer(params.get("budget_kopecks"),
                                            "budget"), actor="owner")
            elif action == "set_permissions":
                self.runtime.update_agent(
                    project, _identifier(agent_id, "agent id"),
                    scopes=_list(params.get("scopes"), "scopes"), actor="owner")
            elif action == "stop_employee":
                self.runtime.set_status(project, _identifier(agent_id, "agent id"),
                                        False)
            else:
                if self.shutdown is None:
                    raise GatewayDenied("emergency shutdown unavailable")
                self.shutdown.trigger()
        except GatewayDenied:
            raise
        except Exception as error:
            raise GatewayDenied("admin action denied: " + type(error).__name__) from None
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            self._audit(connection, project, "owner_" + action, agent_id)
        return {"action": action, "applied": True}

    def claim_tool(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        self._ensure_ai_allowed()
        project = principal["project_id"]
        agent_id = _identifier(body.get("agent_id"), "agent id")
        self._employee_active(project, agent_id)
        self.runtime.expire_tool_requests(project, older_than=LEASE_SECONDS)
        try:
            request = self.runtime.claim_tool(project, agent_id)
        except RuntimeError_:
            raise GatewayDenied("employee unavailable") from None
        if request is None:
            return {"tool": None}
        return {"tool": {
            "request_id": request["request_id"],
            "job_id": request["job_id"],
            "agent_id": request["agent_id"],
            "tool": request["tool"],
            "arguments": request.get("arguments") or {},
            "lease_token": request["lease_token"],
            "created_at": request["created_at"],
        }}

    def complete_tool(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        project = principal["project_id"]
        request_id = _identifier(body.get("request_id"), "request id")
        token = _integer(body.get("lease_token"), "lease token", 1)
        error = _optional_text(body.get("error"), "error", 2000)
        result = body.get("result")
        try:
            request = self.runtime.complete_tool(
                project, request_id, token, result=result, error=error)
        except RuntimeError_ as failure:
            if "stale" in str(failure):
                raise GatewayDenied("stale tool lease") from None
            raise GatewayDenied("tool result rejected") from None
        return {"tool": {"request_id": request["request_id"],
                         "status": request["status"],
                         "job_id": request["job_id"]}}

    def cancel_tool(self, principal, body):
        request_id = _identifier((body or {}).get("request_id"), "request id")
        try:
            self.runtime.cancel_tool(principal["project_id"], request_id,
                                     actor="owner")
        except RuntimeError_:
            raise GatewayDenied("tool request cannot be cancelled") from None
        return {"request_id": request_id, "cancelled": True}

    def register(self, endpoint):
        """Register every universal route on an IntegrationEndpoint."""
        routes = {
            ("POST", "/v1/status"): self.status,
            ("POST", "/v1/catalog"): self.catalog_view,
            ("POST", "/v1/route/estimate"): self.estimate,
            ("POST", "/v1/tasks"): self.create_task,
            ("POST", "/v1/tasks/status"): self.task_status,
            ("POST", "/v1/tasks/list"): self.list_tasks,
            ("POST", "/v1/tasks/claim"): self.claim_task,
            ("POST", "/v1/tasks/result"): self.complete_task,
            ("POST", "/v1/tasks/cancel"): self.cancel_task,
            ("POST", "/v1/tasks/delegate"): self.delegate_task,
            ("POST", "/v1/employees"): self.create_employee,
            ("POST", "/v1/employees/list"): self.list_employees,
            ("POST", "/v1/employees/revoke"): self.revoke_employee,
            ("POST", "/v1/tools/claim"): self.claim_tool,
            ("POST", "/v1/tools/result"): self.complete_tool,
            ("POST", "/v1/tools/cancel"): self.cancel_tool,
            ("POST", "/v1/admin/action"): self.admin_action,
            ("POST", "/v1/analytics"): self.analytics,
        }
        for (method, path), handler in routes.items():
            endpoint.register(method, path, handler)
        return endpoint
