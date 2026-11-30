"""Anna's team-management tools.

Every method is scoped to one project and uses AgentRuntime's server-side
hierarchy checks. Anna can only delegate within her own granted models, tools
and budget; she cannot change global limits or approve spending.
"""

from __future__ import annotations

from src.agent_runtime import AgentRuntime


class AnnaTools:
    def __init__(self, runtime, anna_id="anna"):
        self.runtime, self.anna_id = runtime, anna_id

    def _anna(self, project_id):
        self.runtime.authorize(project_id, self.anna_id, "job.delegate")
        return self.runtime.get_agent(project_id, self.anna_id)

    def _subordinate(self, project_id, agent_id):
        anna = self._anna(project_id)
        target = self.runtime.get_agent(project_id, agent_id)
        lineage, current = [], target
        while current is not None:
            lineage.append(current["agent_id"])
            current = (self.runtime.get_agent(project_id, current["parent_id"])
                       if current["parent_id"] else None)
        if anna["agent_id"] not in lineage or target["agent_id"] == anna["agent_id"]:
            raise PermissionError("not a subordinate")
        return target

    def list_subordinates(self, project_id):
        anna = self._anna(project_id)
        return [agent for agent in self.runtime.list_agents(project_id)
                if agent["parent_id"] == anna["agent_id"] and agent["active"]]

    def assign_task(self, project_id, agent_id, goal, *, priority=0, parent_job=None):
        self._subordinate(project_id, agent_id)
        return self.runtime.submit(project_id, agent_id, goal, actor=self.anna_id,
                                   priority=priority, parent_job=parent_job)

    def create_temp_agent(self, project_id, agent_id, role, *, models=(), tools=(),
                          budget_kopecks=0, ttl_seconds=600):
        self._anna(project_id)
        return self.runtime.register_agent(
            agent_id, project_id, role, actor=self.anna_id, parent_id=self.anna_id,
            models=models, tools=tools, budget_kopecks=budget_kopecks,
            temporary=True, ttl_seconds=ttl_seconds,
        )

    def select_model(self, project_id, agent_id):
        anna = self._anna(project_id)
        target = self._subordinate(project_id, agent_id)
        allowed = [model for model in target["models"] if model in anna["models"]]
        if not allowed:
            raise PermissionError("no shared model")
        return allowed[0]

    def _job(self, project_id, job_id):
        job = self.runtime.get_job(project_id, job_id)
        self._subordinate(project_id, job["agent_id"])
        return job

    def get_task_status(self, project_id, job_id):
        return self._job(project_id, job_id)

    def get_task_result(self, project_id, job_id):
        job = self._job(project_id, job_id)
        return {"job_id": job_id, "state": job["state"],
                "result": job["result"], "error": job["error"]}

    def cancel_task(self, project_id, job_id):
        self._job(project_id, job_id)
        return self.runtime.cancel(project_id, job_id, actor=self.anna_id)

    def reassign_task(self, project_id, job_id, agent_id):
        old = self._job(project_id, job_id)
        if old["state"] not in {"queued", "running"}:
            raise ValueError("task is not active")
        self.runtime.cancel(project_id, job_id, actor=self.anna_id)
        return self.assign_task(project_id, agent_id, old["goal"])

    def delegate_tool(self, project_id, agent_id, tool):
        anna = self._anna(project_id)
        target = self._subordinate(project_id, agent_id)
        if tool not in anna["tools"] or tool not in target["tools"]:
            raise PermissionError("tool is not granted to both")
        return {"project_id": project_id, "agent_id": agent_id, "tool": tool, "granted": True}

    def report_owner(self, project_id):
        agents = self.runtime.list_agents(project_id)
        jobs = self.runtime.list_jobs(project_id, limit=100)
        return {
            "project_id": project_id,
            "agents": len(agents),
            "active_agents": sum(1 for a in agents if a["active"]),
            "jobs": len(jobs),
            "done": sum(1 for j in jobs if j["state"] == "done"),
            "failed": sum(1 for j in jobs if j["state"] == "failed"),
            "spent_kopecks": sum(a["spent_kopecks"] for a in agents),
        }
