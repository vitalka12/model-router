"""MCP tools for local agent-to-agent task handoff.

The tools only enqueue, claim and report short task descriptions. They never
execute models, approve spending, change limits or call provider APIs. Cline,
Claude Code and Codex pull tasks themselves; nothing is pushed into an IDE chat.
"""

from __future__ import annotations

import os
from pathlib import Path

from src.agent_mailbox import AgentMailbox


def resolve_agent_id(explicit, configured):
    """Configured identity wins; explicit is a fallback for manual configs."""
    return configured or explicit


def register_coordination_tools(mcp, registry_directory, default_agent_id=None):
    directory = Path(registry_directory)
    mailbox = AgentMailbox(directory)

    def identity(value):
        agent_id = resolve_agent_id(
            value, os.environ.get("MODEL_ROUTER_AGENT_ID") or default_agent_id
        )
        if not agent_id:
            raise ValueError(
                "agent identity is not configured; set MODEL_ROUTER_AGENT_ID or pass agent_id"
            )
        return agent_id

    def safe(value):
        return {**value, "execution_allowed": False, "paid_requests_allowed": False}

    @mcp.tool()
    def assign_agent_task(to_agent: str, goal: str) -> dict:
        """Queue a short task for another local agent. No execution is started."""
        mailbox.initialize()
        source = os.environ.get("MODEL_ROUTER_AGENT_ID") or default_agent_id or "external"
        result = mailbox.assign(to_agent, goal, from_agent=source)
        return safe({"assigned": True, "task": result})

    @mcp.tool()
    def claim_agent_task(agent_id: str | None = None,
                         lease_seconds: int = 300) -> dict:
        """Claim the oldest queued task for this agent, if any."""
        mailbox.initialize()
        result = mailbox.claim(identity(agent_id), lease_seconds=lease_seconds)
        return safe({"task": result})

    @mcp.tool()
    def complete_agent_task(task_id: str, result_summary: str,
                            agent_id: str | None = None) -> dict:
        """Report a claimed task as completed with a short summary."""
        mailbox.initialize()
        result = mailbox.complete(task_id, identity(agent_id), result_summary)
        return safe({"task": result})

    @mcp.tool()
    def fail_agent_task(task_id: str, error: str,
                        agent_id: str | None = None) -> dict:
        """Report a claimed task as failed with a short reason."""
        mailbox.initialize()
        result = mailbox.fail(task_id, identity(agent_id), error)
        return safe({"task": result})

    @mcp.tool()
    def list_agent_tasks(agent_id: str | None = None, limit: int = 20) -> dict:
        """List tasks addressed to or sent by an agent. Read-only."""
        mailbox.initialize()
        agent = identity(agent_id) if (agent_id or default_agent_id
                                       or os.environ.get("MODEL_ROUTER_AGENT_ID")) else None
        tasks = mailbox.list_tasks(agent, limit=limit)
        return safe({
            "agent_id": agent,
            "status": mailbox.status(),
            "tasks": [
                {
                    "task_id": task["task_id"],
                    "from_agent": task["from_agent"],
                    "to_agent": task["to_agent"],
                    "goal": task["goal"],
                    "state": task["state"],
                    "created_at": task["created_at"],
                    "result_summary": task["result_summary"],
                    "error": task["error"],
                }
                for task in tasks
            ],
        })

    return {"mailbox": mailbox}
