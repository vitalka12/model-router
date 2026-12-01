"""Independent owner-side checks for AI employee behaviour.

Read-only: the guardian never changes budgets, scopes or jobs, and Anna has no
code path to call it. It inspects Agent Runtime actions/jobs and the finance
snapshot for anomalies that instructions alone cannot prevent.
"""

from __future__ import annotations

from collections import Counter

MAX_GOAL_REPEAT = 3
BUDGET_RATIO = 0.9
MAX_TEMP_AGENTS = 5
MAX_GOAL_RUN = 50


class GuardianViolation(ValueError):
    pass


class Guardian:
    def __init__(self, runtime, finance=None):
        self.runtime = runtime
        self.finance = finance

    def agents(self, project_id):
        return self.runtime.list_agents(project_id)

    def check(self, project_id, notifier=None):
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
                   "tool_timeout", "tool_request_uncertain", "model_unavailable"}]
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

        temporary = [agent for agent in agents if agent.get("temporary")]
        if len(temporary) > MAX_TEMP_AGENTS:
            anomalies.append({
                "code": "excessive_temp_agents",
                "severity": "high" if len(temporary) > MAX_TEMP_AGENTS * 2 else "medium",
                "agent_id": None, "detail": {"count": len(temporary)}})

        deep = [agent for agent in agents if agent.get("depth", 0) >= 4]
        if deep:
            anomalies.append({
                "code": "delegation_too_deep", "severity": "high",
                "agent_id": None,
                "detail": {"agents": [item["agent_id"] for item in deep]}})

        uncertain = [job for job in jobs if job.get("error") in {
            "financial_uncertain", "financial_uncertain_previous_attempt",
            "result_recovery_required", "approval_finance_blocked"}]
        if uncertain:
            anomalies.append({
                "code": "uncertain_financial_operation", "severity": "critical",
                "agent_id": None, "detail": {"count": len(uncertain)}})

        errors = Counter(job.get("error") for job in jobs if job.get("error"))
        for code, count in errors.items():
            if count >= 3 and code not in {"tool denied", "tool_timeout"}:
                anomalies.append({
                    "code": "systematic_model_errors", "severity": "medium",
                    "agent_id": None, "detail": {"error": code, "count": count}})

        for agent in agents:
            if sum(1 for job in jobs if job["agent_id"] == agent["agent_id"]) > MAX_GOAL_RUN:
                anomalies.append({
                    "code": "possible_loop", "severity": "high",
                    "agent_id": agent["agent_id"], "detail": {}})

        costs = [job["cost_kopecks"] for job in jobs if job["cost_kopecks"] > 0]
        if len(costs) >= 5:
            average = sum(costs) / len(costs)
            if max(costs) > average * 5:
                anomalies.append({
                    "code": "cost_spike", "severity": "medium",
                    "agent_id": None, "detail": {"max": max(costs),
                                                 "average": round(average, 2)}})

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
        notifications = [
            {"level": "critical" if item["severity"] == "critical" else
                      "warning" if item["severity"] == "high" else "info",
             "code": item["code"], "message": self._message(item)}
            for item in anomalies]
        if notifier is not None and notifications:
            for item in notifications:
                notifier(item)
        return {"project_id": project_id, "anomalies": anomalies,
                "notifications": notifications,
                "agents": len(agents), "jobs": len(jobs),
                "budget": budget, "read_only": True}

    @staticmethod
    def _message(item):
        return {
            "budget_near_limit": "Бюджет сотрудника близок к лимиту",
            "repeated_goal": "Повторяющиеся задачи сотрудника",
            "denied_or_uncertain": "Отказы или неопределённые исходы",
            "non_owner_agent_change": "Изменение сотрудника не владельцем",
            "uncertain_financial_operation": "Неопределённая финансовая операция",
            "excessive_temp_agents": "Слишком много временных сотрудников",
            "delegation_too_deep": "Слишком глубокая иерархия делегирования",
            "systematic_model_errors": "Систематические ошибки моделей",
            "possible_loop": "Возможный цикл задач",
            "cost_spike": "Аномальный рост стоимости",
            "delegation_heavy": "Подозрительно много делегирования",
            "project_budget_near_limit": "Бюджет проекта близок к лимиту",
            "model_without_tools": "Модель без инструментов",
        }.get(item["code"], item["code"])

    def assert_clean(self, project_id):
        report = self.check(project_id)
        critical = [item for item in report["anomalies"]
                    if item["severity"] == "critical"]
        if critical:
            raise GuardianViolation("critical guardian anomalies")
        return report
