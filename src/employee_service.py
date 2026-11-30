"""Owner-facing service for Agent Runtime employees."""

from __future__ import annotations

from pathlib import Path

from src.agent_runtime import AgentRuntime


class EmployeeService:
    def __init__(self, directory):
        self.runtime = AgentRuntime(Path(directory))
        self.runtime.initialize()

    def status(self, project_id):
        return {
            "project_id": project_id,
            "agents": self.runtime.list_agents(project_id),
            "jobs": self.runtime.list_jobs(project_id, limit=50),
            "actions": self.runtime.actions(project_id, limit=50),
        }

    def create(self, project_id, agent_id, role, *, parent_id=None, models=(), tools=(),
               budget_kopecks=0, temporary=False, ttl_seconds=None):
        return self.runtime.register_agent(
            agent_id, project_id, role, parent_id=parent_id, models=models, tools=tools,
            budget_kopecks=budget_kopecks, temporary=temporary, ttl_seconds=ttl_seconds,
        )

    def update(self, project_id, agent_id, **limits):
        return self.runtime.update_agent(project_id, agent_id, **limits)

    def set_active(self, project_id, agent_id, active):
        return self.runtime.set_status(project_id, agent_id, active)

    def cancel_job(self, project_id, job_id):
        return self.runtime.cancel(project_id, job_id, actor="owner")
