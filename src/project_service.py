"""Owner-facing service for external integration projects."""

from __future__ import annotations

import json
import secrets
from pathlib import Path

from src.integration_gateway import GatewayError, IntegrationGateway


class ProjectService:
    def __init__(self, directory):
        self.gateway = IntegrationGateway(Path(directory))
        self.gateway.initialize()

    @staticmethod
    def _project(row):
        project = dict(row)
        for field in ("scopes", "tools", "models_json", "agents_json"):
            value = project.pop(field)
            key = "models" if field == "models_json" else "agents" if field == "agents_json" else field
            project[key] = json.loads(value)
        return project

    def status(self):
        return {"projects": [self._project(row) for row in self.gateway.list_projects()]}

    def create(self, project_id, name, *, scopes=(), tools=(), models=(), agents=(),
               budget_kopecks=0, memory_scope=""):
        secret = secrets.token_urlsafe(32)
        self.gateway.register(
            project_id, name, secret, scopes=scopes, tools=tools, models=models,
            agents=agents, budget_kopecks=budget_kopecks, memory_scope=memory_scope,
        )
        return {"project_id": project_id, "secret": secret, "created": True}

    def rotate(self, project_id):
        rows = {row["project_id"]: row for row in self.gateway.list_projects()}
        if project_id not in rows:
            raise GatewayError("project not found")
        row = rows[project_id]
        secret = secrets.token_urlsafe(32)
        self.gateway.register(
            project_id, row["name"], secret,
            scopes=json.loads(row["scopes"]), tools=json.loads(row["tools"]),
            models=json.loads(row["models_json"]), agents=json.loads(row["agents_json"]),
            budget_kopecks=row["budget_kopecks"], memory_scope=row["memory_scope"],
        )
        if not row["active"]:
            self.gateway.set_active(project_id, False)
        return {"project_id": project_id, "secret": secret, "rotated": True}

    def set_active(self, project_id, active):
        return self.gateway.set_active(project_id, active)

    def revoke(self, project_id):
        return self.gateway.revoke(project_id)

    def check(self, project_id):
        return self.gateway.check_connection(project_id)

    def budget(self, project_id):
        return self.gateway.budget_status(project_id)
