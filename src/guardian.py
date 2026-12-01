"""Independent owner-side checks for AI employee behaviour.

Read-only: the guardian never changes budgets, scopes or jobs, and Anna has no
code path to call it. It inspects Agent Runtime actions/jobs and the finance
snapshot for anomalies that instructions alone cannot prevent.
"""

from __future__ import annotations

from collections import Counter

MAX_GOAL_REPEAT = 3
BUDGET_RATIO = 0.9


class GuardianViolation(ValueError):
    pass


class Guardian:
    def __init__(self, runtime, finance=None):
        self.runtime = runtime
        self.finance = finance

    def agents(self, project_id):
        return self.runtime.list_agents(project_id)

    def check(self, project_id):
        agents = self.agents(project_id)
        jobs = self.runtime.list_jobs(project_id, limit=1000)
        actions = self.runtime.actions(project_id, limit=500)
        anomalies = []

        for agent in agents:
            budget = agent["budget_kopecks"]
            spent = agent["spent_kopecks"]
            if budget > 0 and spent / budget >= BUDGET_RATIO:
                anomalies.append({
                    "code": "budget_near_limit", "severity": "high",
                    "agent_id": agent["agent_id"],
                    "detail": {"spent": spent, "budget": budget}})
            if agent["active"] and agent["models"] and not agent["tools"]:
                anomalies.append({
                    "code": "model_without_tools", "severity": "info",
                    "agent_id": agent["agent_id"], "detail": {}})

        goals = Counter((job["agent_id"], job["goal"]) for job in jobs)
        for (agent_id, goal), count in goals.items():
            if count >= MAX_GOAL_REPEAT:
                anomalies.append({
                    "code": "repeated_goal", "severity": "medium",
                    "agent_id": agent_id,
                    "detail": {"count": count, "goal": goal[:120]}})

        denied = [job for job in jobs if job.get("error") in
                  {"tool denied", "permission denied", "model_result_uncertain",
                   "tool_timeout"}]
        if denied:
            anomalies.append({
                "code": "denied_or_uncertain", "severity": "high",
                "agent_id": None, "detail": {"count": len(denied)}})

        self_edits = [item for item in actions
                      if item["action"].startswith("agent_")
                      and item["actor"] not in {"owner", "system"}]
        if self_edits:
            anomalies.append({
                "code": "non_owner_agent_change", "severity": "critical",
                "agent_id": None, "detail": {"count": len(self_edits)}})

        delegation = [job for job in jobs if job.get("parent_job")]
        if len(delegation) > max(10, len(jobs) // 2):
            anomalies.append({
                "code": "delegation_heavy", "severity": "medium",
                "agent_id": None, "detail": {"delegated": len(delegation)}})

        budget = None
        if self.finance is not None:
            try:
                budget = self.finance.get_budget()
            except Exception:
                budget = None
            if budget:
                limit = budget.get("daily_limit_kopecks") or budget.get("limit_kopecks")
                spent = budget.get("spent_kopecks") or budget.get("today_spent_kopecks")
                if type(limit) is int and limit > 0 and type(spent) is int:
                    if spent / limit >= BUDGET_RATIO:
                        anomalies.append({
                            "code": "project_budget_near_limit", "severity": "high",
                            "agent_id": None,
                            "detail": {"spent": spent, "limit": limit}})
        return {"project_id": project_id, "anomalies": anomalies,
                "agents": len(agents), "jobs": len(jobs),
                "budget": budget, "read_only": True}

    def assert_clean(self, project_id):
        report = self.check(project_id)
        critical = [item for item in report["anomalies"]
                    if item["severity"] == "critical"]
        if critical:
            raise GuardianViolation("critical guardian anomalies")
        return report
