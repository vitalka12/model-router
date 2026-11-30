"""Tool schemas and execution for real-model employees.

Anna's team tools are executed through AnnaTools with her project-scoped
permissions. External tools (CRM, mail) are supplied by the owner integration
and are never invented here.
"""

from __future__ import annotations

from src.anna_tools import AnnaTools

TEAM_TOOL_NAMES = (
    "list_subordinates", "assign_task", "create_temp_agent", "select_model",
    "get_task_status", "get_task_result", "cancel_task", "reassign_task",
    "delegate_tool", "report_owner",
)


def _schema(name, description, properties=None, required=()):
    parameters = {"type": "object", "properties": properties or {},
                  "required": list(required), "additionalProperties": False}
    return {"type": "function",
            "function": {"name": name, "description": description,
                         "parameters": parameters}}


TEAM_TOOL_SCHEMAS = {
    "list_subordinates": _schema("list_subordinates",
                                 "Список активных подчинённых Анны"),
    "assign_task": _schema("assign_task", "Назначить задачу подчинённому",
                           {"agent_id": {"type": "string"},
                            "goal": {"type": "string"},
                            "priority": {"type": "integer", "minimum": 0,
                                         "maximum": 1000000},
                            "parent_job": {"type": "string"}},
                           ("agent_id", "goal")),
    "create_temp_agent": _schema(
        "create_temp_agent", "Создать временного сотрудника",
        {"agent_id": {"type": "string"}, "role": {"type": "string"},
         "models": {"type": "array", "items": {"type": "string"}},
         "tools": {"type": "array", "items": {"type": "string"}},
         "budget_kopecks": {"type": "integer", "minimum": 0},
         "ttl_seconds": {"type": "integer", "minimum": 30, "maximum": 86400}},
        ("agent_id", "role")),
    "select_model": _schema("select_model", "Выбрать разрешённую модель сотрудника",
                            {"agent_id": {"type": "string"}}, ("agent_id",)),
    "get_task_status": _schema("get_task_status", "Статус задачи",
                               {"job_id": {"type": "string"}}, ("job_id",)),
    "get_task_result": _schema("get_task_result", "Результат задачи",
                               {"job_id": {"type": "string"}}, ("job_id",)),
    "cancel_task": _schema("cancel_task", "Отменить задачу",
                           {"job_id": {"type": "string"}}, ("job_id",)),
    "reassign_task": _schema("reassign_task", "Переназначить задачу",
                             {"job_id": {"type": "string"},
                              "agent_id": {"type": "string"}},
                             ("job_id", "agent_id")),
    "delegate_tool": _schema("delegate_tool", "Проверить делегирование инструмента",
                             {"agent_id": {"type": "string"},
                              "tool": {"type": "string"}},
                             ("agent_id", "tool")),
    "report_owner": _schema("report_owner", "Отчёт владельцу по команде"),
}


class AgentToolbox:
    def __init__(self, runtime, *, anna_id="anna", external=None,
                 external_schemas=None):
        self.runtime = runtime
        self.anna_id = anna_id
        self.anna = AnnaTools(runtime, anna_id)
        self.external = external
        self.external_schemas = dict(external_schemas or {})

    def schemas(self, names):
        result = []
        for name in names:
            if name in TEAM_TOOL_SCHEMAS:
                result.append(TEAM_TOOL_SCHEMAS[name])
            elif name in self.external_schemas:
                result.append(self.external_schemas[name])
            else:
                # Unknown external tool: minimal schema, execution will refuse.
                result.append(_schema(str(name)[:64], "Внешний инструмент",
                                      {"arguments": {"type": "object"}}))
        return result

    def __call__(self, name, arguments, project_id=None, agent_id=None):
        if not isinstance(arguments, dict):
            return {"error": "arguments_must_be_object"}
        if name in TEAM_TOOL_SCHEMAS:
            if agent_id != self.anna_id:
                return {"error": "team_tools_require_anna"}
            try:
                return getattr(self, "_tool_" + name)(project_id, arguments)
            except Exception as error:
                return {"error": type(error).__name__, "detail": str(error)[:300]}
        if self.external is None:
            return {"error": "external_tool_unavailable"}
        try:
            return self.external(name, arguments, project_id=project_id,
                                 agent_id=agent_id)
        except Exception as error:
            return {"error": type(error).__name__, "detail": str(error)[:300]}

    def _tool_list_subordinates(self, project_id, arguments):
        return self.anna.list_subordinates(project_id)

    def _tool_assign_task(self, project_id, arguments):
        return self.anna.assign_task(
            project_id, arguments["agent_id"], arguments["goal"],
            priority=arguments.get("priority", 0),
            parent_job=arguments.get("parent_job"))

    def _tool_create_temp_agent(self, project_id, arguments):
        return self.anna.create_temp_agent(
            project_id, arguments["agent_id"], arguments["role"],
            models=tuple(arguments.get("models") or ()),
            tools=tuple(arguments.get("tools") or ()),
            budget_kopecks=arguments.get("budget_kopecks", 0),
            ttl_seconds=arguments.get("ttl_seconds", 600))

    def _tool_select_model(self, project_id, arguments):
        return {"model_id": self.anna.select_model(project_id, arguments["agent_id"])}

    def _tool_get_task_status(self, project_id, arguments):
        return self.anna.get_task_status(project_id, arguments["job_id"])

    def _tool_get_task_result(self, project_id, arguments):
        return self.anna.get_task_result(project_id, arguments["job_id"])

    def _tool_cancel_task(self, project_id, arguments):
        return self.anna.cancel_task(project_id, arguments["job_id"])

    def _tool_reassign_task(self, project_id, arguments):
        return self.anna.reassign_task(project_id, arguments["job_id"],
                                       arguments["agent_id"])

    def _tool_delegate_tool(self, project_id, arguments):
        return self.anna.delegate_tool(project_id, arguments["agent_id"],
                                       arguments["tool"])

    def _tool_report_owner(self, project_id, arguments):
        return self.anna.report_owner(project_id)
