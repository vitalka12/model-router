"""Owner-facing service for Agent Runtime employees.

The service is used by the trusted local panel and by synthetic acceptance
scenarios. It never calls a provider and never approves spending.
"""

from __future__ import annotations

import json
from pathlib import Path

from src.agent_context import AgentContextBuilder
from src.agent_runtime import AgentRuntime


def _job_view(row):
    item = dict(row)
    result = None
    if item.get("result"):
        try:
            result = json.loads(item["result"])
        except ValueError:
            result = None
    text = result.get("text") if isinstance(result, dict) else None
    item["result_text"] = str(text)[:800] if text is not None else None
    tokens = result.get("tokens") if isinstance(result, dict) else None
    item["tokens"] = (sum(value for value in tokens.values() if type(value) is int)
                      if isinstance(tokens, dict) and tokens else None)
    history = result.get("tool_history") if isinstance(result, dict) else None
    item["tool_history"] = history[:20] if isinstance(history, list) else []
    return item


def _message_view(row):
    item = dict(row)
    item["body"] = item["body"][:500]
    return item


class EmployeeService:
    def __init__(self, directory, *, max_parallel=4):
        self.runtime = AgentRuntime(Path(directory), max_parallel=max_parallel)
        self.runtime.initialize()
        self.context_builder = AgentContextBuilder(self.runtime)

    def status(self, project_id):
        agents = self.runtime.list_agents(project_id)
        jobs = [_job_view(row) for row in self.runtime.list_jobs(project_id, limit=50)]
        by_id = {agent["agent_id"]: agent for agent in agents}
        delegations = []
        for job in jobs:
            if job.get("parent_job"):
                delegations.append({
                    "job_id": job["job_id"], "agent_id": job["agent_id"],
                    "parent_job": job["parent_job"], "state": job["state"],
                    "goal": job["goal"][:200],
                })
        tools = [
            {"job_id": job["job_id"], "agent_id": job["agent_id"],
             "tool_calls": len(job["tool_history"]), "tool_history": job["tool_history"]}
            for job in jobs if job["tool_history"]
        ]
        messages = [_message_view(row) for row in self.runtime.list_messages(project_id, limit=50)]
        messages.reverse()
        memory = self.runtime.list_memory(project_id)[:20]
        stats = self.runtime.usage(project_id)
        for item in stats:
            agent = by_id.get(item["agent_id"])
            item["budget_kopecks"] = agent["budget_kopecks"] if agent else 0
            item["remaining_kopecks"] = max(
                0, item["budget_kopecks"] - (agent["spent_kopecks"] if agent else 0))
        budget_total = sum(agent["budget_kopecks"] for agent in agents)
        spent_total = sum(agent["spent_kopecks"] for agent in agents)
        return {
            "project_id": project_id,
            "agents": agents,
            "jobs": jobs,
            "actions": self.runtime.actions(project_id, limit=50),
            "memory": memory,
            "messages": messages,
            "delegations": delegations,
            "tool_history": tools,
            "results": [job for job in jobs if job["state"] == "done"],
            "stats": stats,
            "summary": [
                ("Бюджет сотрудников, коп.", budget_total),
                ("Потрачено, коп.", spent_total),
                ("Остаток, коп.", max(0, budget_total - spent_total)),
                ("Активных сотрудников", sum(1 for a in agents if a["active"])),
            ],
            "model_stats": self.runtime.usage_by_model(project_id),
            "parallel": self.runtime.get_parallel(project_id),
            "max_parallel": self.runtime.max_parallel,
            "agent_names": sorted(by_id),
        }

    def create(self, project_id, agent_id, role, *, parent_id=None, models=(), tools=(),
               budget_kopecks=0, temporary=False, ttl_seconds=None, max_steps=5,
               max_tool_calls=10, max_seconds=300, max_tokens=100000, scopes=None,
               instructions=""):
        return self.runtime.register_agent(
            agent_id, project_id, role, parent_id=parent_id, models=models, tools=tools,
            budget_kopecks=budget_kopecks, temporary=temporary, ttl_seconds=ttl_seconds,
            max_steps=max_steps, max_tool_calls=max_tool_calls, max_seconds=max_seconds,
            max_tokens=max_tokens, scopes=scopes, instructions=instructions,
        )

    def update(self, project_id, agent_id, **limits):
        return self.runtime.update_agent(project_id, agent_id, **limits)

    def set_active(self, project_id, agent_id, active):
        return self.runtime.set_status(project_id, agent_id, active)

    def cancel_job(self, project_id, job_id):
        return self.runtime.cancel(project_id, job_id, actor="owner")

    def set_parallel(self, project_id, value):
        return self.runtime.set_parallel(project_id, value)

    def memory_list(self, project_id, scope_key=None):
        return self.runtime.list_memory(project_id, scope_key)

    def memory_save(self, project_id, scope_key, content):
        return self.runtime.remember(project_id, scope_key, content)

    def memory_update(self, project_id, memory_id, content):
        return self.runtime.update_memory(project_id, memory_id, content)

    def memory_delete(self, project_id, memory_id):
        return self.runtime.delete_memory(project_id, memory_id)

    def chat(self, project_id, agent_id=None):
        return [_message_view(row)
                for row in self.runtime.list_messages(project_id, agent_id, limit=50)]

    def send_owner_message(self, project_id, recipient, body):
        return self.runtime.send_message(project_id, "owner", recipient, body)

    def create_task_from_message(self, project_id, message_id, *, priority=0):
        return self.runtime.submit_from_message(project_id, message_id, actor="owner",
                                                priority=priority)

    def delegate(self, project_id, from_agent, to_agent, goal, *, parent_job=None,
                 priority=0):
        return self.runtime.submit(project_id, to_agent, goal, actor=from_agent,
                                   parent_job=parent_job or None, priority=priority)

    def dispatch_inbox(self, project_id):
        """Turn direct owner/agent messages into queued jobs exactly once."""
        created = []
        for agent in self.runtime.list_agents(project_id):
            for message in self.runtime.list_messages(project_id, agent["agent_id"], status="sent"):
                if message["recipient"] != agent["agent_id"] or message["job_id"] is not None:
                    continue
                try:
                    created.append(self.runtime.submit_from_message(project_id, message["message_id"]))
                except Exception:
                    continue
        return created
