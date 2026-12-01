"""Universal project-facing gateway service.

The service exposes only project-scoped control-plane records. It never opens
the calling project's database and never executes provider requests. A trusted
worker claims tasks, executes its own tools and returns a result.

This is an additive layer over IntegrationGateway: authentication, replay
protection and project budgets stay there.
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

from src.agent_permissions import SCOPES as AGENT_SCOPES
from src.classifier import TaskClassifier
from src.integration_gateway import (
    GatewayDenied, GatewayError, IntegrationGateway, SCOPES as GATEWAY_SCOPES,
    _identifier,
)

DB_NAME = "model-router-gateway-service.sqlite3"
SERVICE_VERSION = 1
MAX_TEXT = 8192
MAX_RESULT = 32768
LEASE_SECONDS = 300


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


def _integer(value, name, low=0, high=2**63 - 1):
    if type(value) is not int or not low <= value <= high:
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
    def __init__(self, gateway, *, catalog=None, router=None, clock=None):
        if not isinstance(gateway, IntegrationGateway):
            raise GatewayError("gateway required")
        self.gateway = gateway
        self.catalog = catalog
        self.router = router
        self.path = gateway.directory / DB_NAME
        self._clock = clock if callable(clock) else lambda: int(time.time())
        self.initialize()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS tasks(
                    task_id TEXT PRIMARY KEY NOT NULL,
                    project_id TEXT NOT NULL,
                    external_id TEXT,
                    agent_id TEXT NOT NULL,
                    parent_task_id TEXT,
                    goal TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN
                        ('queued','claimed','done','failed','cancelled')),
                    priority INTEGER NOT NULL,
                    max_cost_kopecks INTEGER NOT NULL,
                    reserved_kopecks INTEGER NOT NULL DEFAULT 0,
                    cost_kopecks INTEGER NOT NULL DEFAULT 0,
                    routing_json TEXT,
                    result_json TEXT,
                    error TEXT,
                    claimed_at INTEGER,
                    lease_until INTEGER,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )"""
            )
            task_columns = {row[1] for row in connection.execute(
                "PRAGMA table_info(tasks)")}
            for column in ("claimed_at", "lease_until"):
                if column not in task_columns:
                    connection.execute(
                        f"ALTER TABLE tasks ADD COLUMN {column} INTEGER")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS employees(
                    project_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    parent_id TEXT,
                    role TEXT NOT NULL,
                    models_json TEXT NOT NULL,
                    tools_json TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    budget_kopecks INTEGER NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('active','disabled')),
                    expires_at INTEGER,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY(project_id, agent_id)
                )"""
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

    @staticmethod
    def _task(row):
        if row is None:
            return None
        item = dict(row)
        for field in ("routing_json", "result_json"):
            if item.get(field):
                try:
                    item[field[:-5]] = json.loads(item[field])
                except ValueError:
                    item[field[:-5]] = None
            item.pop(field, None)
        return item

    @staticmethod
    def _employee(row):
        item = dict(row)
        for field in ("models_json", "tools_json", "scopes_json"):
            item[field[:-5]] = json.loads(item.pop(field))
        return item

    @staticmethod
    def _employee_active_row(row, now):
        if row["status"] != "active":
            return False
        return row["expires_at"] is None or row["expires_at"] > now

    def _request_hash(self, body):
        encoded = json.dumps(body, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _idempotent(self, principal, path, body, idempotency_key, action):
        if idempotency_key is None:
            return None, None
        key = _text(idempotency_key, "idempotency key", 128)
        digest = self._request_hash(body)
        project = principal["project_id"]

        def existing():
            with closing(self._connect()) as connection:
                return connection.execute(
                    "SELECT path,request_hash,response_json FROM idempotency "
                    "WHERE project_id=? AND idempotency_key=?", (project, key),
                ).fetchone()

        row = existing()
        if row is not None:
            if row["path"] != path or row["request_hash"] != digest:
                raise GatewayDenied("idempotency conflict")
            return json.loads(row["response_json"]), key
        response = action()
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "INSERT INTO idempotency(project_id,idempotency_key,path,request_hash,"
                    "response_json,created_at) VALUES(?,?,?,?,?,?)",
                    (project, key, path, digest,
                     json.dumps(response, ensure_ascii=False, sort_keys=True), self._clock()),
                )
                self._audit(connection, project, "idempotent_replay_store", key)
            return response, key
        except sqlite3.IntegrityError:
            row = existing()
            if row is None or row["path"] != path or row["request_hash"] != digest:
                raise GatewayDenied("idempotency conflict") from None
            return json.loads(row["response_json"]), key

    def status(self, principal, body=None):
        project = principal["project_id"]
        with closing(self._connect()) as connection:
            counts = {row["status"]: row["count"] for row in connection.execute(
                "SELECT status,COUNT(*) AS count FROM tasks WHERE project_id=? "
                "GROUP BY status", (project,))}
            employees = connection.execute(
                "SELECT COUNT(*) FROM employees WHERE project_id=?", (project,)
            ).fetchone()[0]
        return {"service_version": SERVICE_VERSION, "project_id": project,
                "tasks": counts, "employees": employees,
                "budget": self.gateway.budget_status(project),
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
                  "execution_allowed": False}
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
                "execution_allowed": False}

    def _employee_is_active(self, connection, project_id, agent_id, now):
        row = connection.execute(
            "SELECT * FROM employees WHERE project_id=? AND agent_id=?",
            (project_id, agent_id)).fetchone()
        if row is None:
            return None
        return self._employee_active_row(row, now)

    def create_employee(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        project = principal["project_id"]
        agent_id = _identifier(body.get("agent_id"), "agent id")
        parent_id = body.get("parent_id")
        if parent_id is not None:
            parent_id = _identifier(parent_id, "parent id")
        role = _text(body.get("role"), "role", 128)
        models = _list(body.get("models"), "models")
        tools = _list(body.get("tools"), "tools")
        scopes = _list(body.get("scopes"), "scopes")
        for item in models:
            _identifier(item, "model id")
        for item in tools:
            _identifier(item, "tool id")
        for item in scopes:
            _identifier(item.replace(".", "_"), "scope")
            if item not in AGENT_SCOPES | GATEWAY_SCOPES:
                raise GatewayError("unknown scope")
        budget = _integer(body.get("budget_kopecks", 0), "budget")
        expires = body.get("expires_at")
        if expires is not None:
            expires = _integer(expires, "expires at", 1)
        now = self._clock()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if parent_id is not None:
                parent = connection.execute(
                    "SELECT * FROM employees WHERE project_id=? AND agent_id=?",
                    (project, parent_id)).fetchone()
                if parent is None or not self._employee_active_row(parent, now):
                    raise GatewayDenied("parent unavailable")
                if budget > parent["budget_kopecks"]:
                    raise GatewayDenied("parent budget exceeded")
                if not set(models) <= set(json.loads(parent["models_json"])):
                    raise GatewayDenied("parent models exceeded")
                if not set(tools) <= set(json.loads(parent["tools_json"])):
                    raise GatewayDenied("parent tools exceeded")
                if not set(scopes) <= set(json.loads(parent["scopes_json"])):
                    raise GatewayDenied("parent scopes exceeded")
            connection.execute(
                """INSERT INTO employees(project_id,agent_id,parent_id,role,models_json,
                     tools_json,scopes_json,budget_kopecks,status,expires_at,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,'active',?,?,?)
                   ON CONFLICT(project_id,agent_id) DO UPDATE SET
                     parent_id=excluded.parent_id, role=excluded.role,
                     models_json=excluded.models_json, tools_json=excluded.tools_json,
                     scopes_json=excluded.scopes_json,
                     budget_kopecks=excluded.budget_kopecks, status='active',
                     expires_at=excluded.expires_at, updated_at=excluded.updated_at""",
                (project, agent_id, parent_id, role, json.dumps(list(models)),
                 json.dumps(list(tools)), json.dumps(list(scopes)), budget,
                 expires, now, now),
            )
            self._audit(connection, project, "employee_upsert", agent_id)
            row = connection.execute(
                "SELECT * FROM employees WHERE project_id=? AND agent_id=?",
                (project, agent_id)).fetchone()
        return {"employee": self._employee(row), "created": True}

    def list_employees(self, principal, body=None):
        project = principal["project_id"]
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM employees WHERE project_id=? ORDER BY agent_id",
                (project,)).fetchall()
        return {"employees": [self._employee(row) for row in rows]}

    def revoke_employee(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        project = principal["project_id"]
        agent_id = _identifier(body.get("agent_id"), "agent id")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE employees SET status='disabled',updated_at=? "
                "WHERE project_id=? AND agent_id=?",
                (self._clock(), project, agent_id)).rowcount
            if changed != 1:
                raise GatewayDenied("employee not found")
            self._audit(connection, project, "employee_revoke", agent_id)
        return {"agent_id": agent_id, "disabled": True}

    def _routing(self, body):
        if self.router is None or self.catalog is None:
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

    def create_task(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        project = principal["project_id"]
        goal = _text(body.get("goal"), "goal", MAX_TEXT)
        agent_id = _identifier(body.get("agent_id"), "agent id")
        external_id = _optional_text(body.get("external_id"), "external id", 256)
        priority = _integer(body.get("priority", 0), "priority", 0, 1000000)
        parent = body.get("parent_task_id")
        if parent is not None:
            parent = _identifier(parent, "parent task id")
        max_cost = _integer(body.get("max_cost_kopecks", 0), "max cost")
        idem = body.get("idempotency_key")

        def action():
            now = self._clock()
            with closing(self._connect()) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                employee = connection.execute(
                    "SELECT * FROM employees WHERE project_id=? AND agent_id=?",
                    (project, agent_id)).fetchone()
                if employee is not None and not self._employee_active_row(employee, now):
                    raise GatewayDenied("employee disabled")
                if parent is not None:
                    parent_row = connection.execute(
                        "SELECT project_id FROM tasks WHERE task_id=? AND project_id=?",
                        (parent, project)).fetchone()
                    if parent_row is None:
                        raise GatewayDenied("parent task not found")
                routing = self._routing({**body, "goal": goal})
                task_id = "gw-" + uuid4().hex
                connection.execute(
                    """INSERT INTO tasks(task_id,project_id,external_id,agent_id,
                         parent_task_id,goal,status,priority,max_cost_kopecks,
                         routing_json,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,'queued',?,?,?,?,?)""",
                    (task_id, project, external_id, agent_id, parent, goal, priority,
                     max_cost, json.dumps(routing, ensure_ascii=False)
                     if routing else None, now, now),
                )
                self._audit(connection, project, "task_create", task_id, agent_id)
                row = connection.execute(
                    "SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            item = self._task(row)
            return {"task": item, "idempotency_key": idem}

        result, key = self._idempotent(principal, "/v1/tasks", body, idem, action)
        if result is None:
            result = action()
        if key is not None:
            result = {**result, "idempotency_key": key}
        return result

    def task_status(self, principal, body):
        task_id = _identifier((body or {}).get("task_id"), "task id")
        project = principal["project_id"]
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM tasks WHERE task_id=? AND project_id=?",
                (task_id, project)).fetchone()
        if row is None:
            raise GatewayDenied("task not found")
        return {"task": self._task(row)}

    def list_tasks(self, principal, body=None):
        project = principal["project_id"]
        body = body or {}
        status = body.get("status")
        if status is not None and status not in {
                "queued", "claimed", "done", "failed", "cancelled"}:
            raise GatewayError("invalid status")
        with closing(self._connect()) as connection:
            if status is None:
                rows = connection.execute(
                    "SELECT * FROM tasks WHERE project_id=? ORDER BY created_at LIMIT 100",
                    (project,)).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM tasks WHERE project_id=? AND status=? "
                    "ORDER BY created_at LIMIT 100", (project, status)).fetchall()
        return {"tasks": [self._task(row) for row in rows]}

    def claim_task(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        project = principal["project_id"]
        agent_id = _identifier(body.get("agent_id"), "agent id")
        now = self._clock()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            employee = connection.execute(
                "SELECT * FROM employees WHERE project_id=? AND agent_id=?",
                (project, agent_id)).fetchone()
            if employee is not None and not self._employee_active_row(employee, now):
                raise GatewayDenied("employee disabled")
            row = connection.execute(
                "SELECT * FROM tasks WHERE project_id=? AND agent_id=? AND "
                "(status='queued' OR (status='claimed' AND lease_until IS NOT NULL "
                "AND lease_until<=?)) ORDER BY priority DESC, created_at LIMIT 1",
                (project, agent_id, now)).fetchone()
            if row is None:
                return {"task": None}
            if row["reserved_kopecks"] == 0 and row["max_cost_kopecks"] > 0:
                self.gateway.reserve_budget(project, row["max_cost_kopecks"])
            changed = connection.execute(
                "UPDATE tasks SET status='claimed',reserved_kopecks=?,claimed_at=?,"
                "lease_until=?,updated_at=? WHERE task_id=? AND "
                "(status='queued' OR (status='claimed' AND lease_until<=?))",
                (row["max_cost_kopecks"], now, now + LEASE_SECONDS, now,
                 row["task_id"], now)).rowcount
            if changed != 1:
                if row["reserved_kopecks"] == 0 and row["max_cost_kopecks"] > 0:
                    self.gateway.release_budget(project, row["max_cost_kopecks"])
                return {"task": None}
            self._audit(connection, project, "task_claim", row["task_id"], agent_id)
            claimed = connection.execute(
                "SELECT * FROM tasks WHERE task_id=?", (row["task_id"],)).fetchone()
        return {"task": self._task(claimed)}

    def complete_task(self, principal, body):
        if not isinstance(body, dict):
            raise GatewayError("invalid body")
        project = principal["project_id"]
        task_id = _identifier(body.get("task_id"), "task id")
        status = body.get("status", "done")
        if status not in {"done", "failed"}:
            raise GatewayError("invalid result status")
        cost = _integer(body.get("cost_kopecks", 0), "cost")
        result = _safe_result(body.get("result"))
        error = _optional_text(body.get("error"), "error", 2000)
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM tasks WHERE task_id=? AND project_id=?",
                (task_id, project)).fetchone()
            if row is None:
                raise GatewayDenied("task not found")
            if row["status"] != "claimed":
                raise GatewayDenied("task is not claimed")
            if cost > row["max_cost_kopecks"]:
                raise GatewayDenied("cost exceeds maximum")
            if row["reserved_kopecks"]:
                self.gateway.release_budget(
                    project, max(0, row["reserved_kopecks"] - cost))
            changed = connection.execute(
                "UPDATE tasks SET status=?,cost_kopecks=?,reserved_kopecks=0,"
                "result_json=?,error=?,claimed_at=NULL,lease_until=NULL,updated_at=? "
                "WHERE task_id=? AND status=?",
                (status, cost, result, error, self._clock(), task_id,
                 row["status"])).rowcount
            if changed != 1:
                raise GatewayDenied("task state changed")
            self._audit(connection, project, "task_" + status, task_id)
            finished = connection.execute(
                "SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        return {"task": self._task(finished)}

    def cancel_task(self, principal, body):
        task_id = _identifier((body or {}).get("task_id"), "task id")
        project = principal["project_id"]
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM tasks WHERE task_id=? AND project_id=?",
                (task_id, project)).fetchone()
            if row is None:
                raise GatewayDenied("task not found")
            if row["status"] not in {"queued", "claimed"}:
                raise GatewayDenied("task already finished")
            if row["reserved_kopecks"]:
                self.gateway.release_budget(project, row["reserved_kopecks"])
            connection.execute(
                "UPDATE tasks SET status='cancelled',reserved_kopecks=0,"
                "claimed_at=NULL,lease_until=NULL,updated_at=? WHERE task_id=?",
                (self._clock(), task_id))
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
            rows = connection.execute(
                "SELECT agent_id,status,COUNT(*) AS count,"
                "COALESCE(SUM(cost_kopecks),0) AS cost FROM tasks "
                "WHERE project_id=? GROUP BY agent_id,status ORDER BY agent_id,status",
                (project,)).fetchall()
            total = connection.execute(
                "SELECT COUNT(*) AS count,COALESCE(SUM(cost_kopecks),0) AS cost "
                "FROM tasks WHERE project_id=?", (project,)).fetchone()
        return {"project_id": project, "total": dict(total),
                "by_agent": [dict(row) for row in rows],
                "budget": self.gateway.budget_status(project)}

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
            ("POST", "/v1/analytics"): self.analytics,
        }
        for (method, path), handler in routes.items():
            endpoint.register(method, path, handler)
        return endpoint
