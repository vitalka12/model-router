from contextlib import closing
from pathlib import Path
import sqlite3

from src.database import DatabaseError, DatabaseManager, SchemaVersionError
from src.finance import FinanceController
from src.model_effectiveness import ModelEffectiveness

_DB_SECTIONS = {"tasks", "errors", "finance", "statistics", "scores", "analytics", "approvals"}


def format_money(value):
    if value is None:
        return "—"

    sign = "-" if value < 0 else ""
    rubles, kopecks = divmod(abs(value), 100)
    rubles_text = f"{rubles:,}".replace(",", " ")

    return f"{sign}{rubles_text},{kopecks:02d} ₽"


class DashboardService:

    def __init__(self, db_path, daily_limit_kopecks, *, financial_policy=None,
                 memory_directory=None, mcp_db_path=None, mcp_transport="stdio",
                 panel_host="127.0.0.1", panel_port=8765, agent_registry_directory=None):
        self.path = Path(db_path)
        self.memory_directory = Path(memory_directory) if memory_directory is not None else None
        self.agent_registry_directory = (
            Path(agent_registry_directory) if agent_registry_directory is not None
            else self.path.parent / "agents"
        )
        self.mcp_db_path = Path(mcp_db_path) if mcp_db_path else None
        self.mcp_transport = mcp_transport or "stdio"
        self.panel_host = panel_host
        self.panel_port = panel_port
        self.db = DatabaseManager(str(db_path))
        self.finance = FinanceController(
            self.db,
            daily_limit_kopecks,
            financial_policy=financial_policy,
        )

    @staticmethod
    def _schema_versions(path):
        try:
            with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as connection:
                return [row[0] for row in connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )]
        except Exception:
            return None

    def _schema_label(self):
        versions = self._schema_versions(self.path)
        if versions is None:
            return "недоступна"
        if versions == list(range(1, 10)):
            return "v9"
        return ", ".join("v" + str(version) for version in versions) or "пустая"

    def _schema_notice(self):
        return {
            "summary": [
                ("База данных", "несовместимая или недоступная схема"),
                ("Версии", self._schema_label()),
                ("Требуется", "v9"),
                ("Действие", "используйте копию БД v9; рабочую БД не мигрируйте автоматически"),
            ],
            "columns": (),
            "rows": [],
        }

    def get_section(self, section):
        if section == "localhost":
            queue_path = self.path.parent / "model-router-queue.sqlite3"
            match = "не передана панели"
            if self.mcp_db_path is not None:
                match = "да" if self.mcp_db_path.resolve() == self.path.resolve() else "нет"
            return {
                "summary": [
                    ("Панель", f"{self.panel_host}:{self.panel_port}"),
                    ("БД панели", str(self.path)),
                    ("Схема панели", self._schema_label()),
                    ("MCP транспорт", self.mcp_transport),
                    ("MCP БД", str(self.mcp_db_path) if self.mcp_db_path else "не передана панели"),
                    ("БД панели и MCP совпадают", match),
                    ("Каталог памяти", str(self.memory_directory) if self.memory_directory else "не настроен"),
                    ("Файл очереди", "есть" if queue_path.is_file() else "нет"),
                ],
                "columns": (),
                "rows": [],
            }
        if section == "network":
            if self.agent_registry_directory is None:
                return {"summary": [("Реестр агентов", "не настроен")],
                        "columns": (), "rows": []}
            registry_path = self.agent_registry_directory / "model-router-agents.sqlite3"
            if not registry_path.is_file():
                return {"summary": [("Реестр агентов", "не инициализирован")],
                        "columns": (), "rows": []}
            try:
                from src.agent_registry import AgentRegistry
                agents = AgentRegistry(self.agent_registry_directory).list_agents()
            except Exception:
                return {"summary": [("Реестр агентов", "недоступен")],
                        "columns": (), "rows": []}
            online = sum(1 for agent in agents if agent["online"])
            return {
                "summary": [("Всего", len(agents)), ("Онлайн", online),
                            ("Офлайн", len(agents) - online)],
                "columns": ("Агент", "Роль", "Тип", "Статус", "PID", "Возможности",
                            "БД", "Последняя активность, с"),
                "rows": [
                    (agent["agent_id"], agent["role"], agent["kind"],
                     "online" if agent["online"] else "offline",
                     agent["pid"] if agent["pid"] is not None else "—",
                     ", ".join(agent["capabilities"]) or "—",
                     agent["db_path"] or "—", agent["age_seconds"])
                    for agent in agents
                ],
            }
        if section in _DB_SECTIONS:
            try:
                with closing(self.db.connect()):
                    pass
            except (SchemaVersionError, DatabaseError):
                return self._schema_notice()
        if section == "finance":
            budget = self.finance.get_budget()
            operations = self.finance.get_transaction_history(limit=50)
            return {
                "summary": [
                    ("Финансовая дата (Москва)", budget["financial_date_msk"]),
                    ("Лимит", format_money(budget["limit_kopecks"])),
                    ("Потрачено", format_money(budget["spent_kopecks"])),
                    ("В резерве", format_money(budget["reserved_kopecks"])),
                    ("Доступно", format_money(budget["available_kopecks"])),
                    ("Финансовая блокировка", "Активна" if budget["financial_lock_active"] else "Не активна"),
                ],
                "columns": ("ID операции", "Дата (Москва)", "Операция", "Результат", "Проводки"),
                "rows": [
                    (op["operation_id"], op["financial_date_msk"], op["operation_type"],
                     op["result_code"],
                     ", ".join(format_money(tx["amount_kopecks"]) for tx in op["transactions"]))
                    for op in operations
                ],
            }
        if section == "analytics":
            with closing(self.db.connect()) as connection:
                connection.execute("PRAGMA query_only=ON")
                rows = connection.execute(
                    """SELECT model_id, source, count(*) AS observations,
                              sum(COALESCE(json_extract(metrics,'$.input_tokens'),0)),
                              sum(COALESCE(json_extract(metrics,'$.output_tokens'),0)),
                              sum(COALESCE(json_extract(metrics,'$.cache_read_tokens'),0)),
                              sum(COALESCE(json_extract(metrics,'$.cache_write_tokens'),0)),
                              sum(COALESCE(json_extract(metrics,'$.reasoning_tokens'),0)),
                              sum(COALESCE(json_extract(metrics,'$.cost_kopecks'),0))
                       FROM model_quality_observations
                       GROUP BY model_id, source ORDER BY model_id, source"""
                ).fetchall()
            return {
                "summary": [("Строк", len(rows)),
                            ("Наблюдений", sum(row[2] for row in rows))],
                "columns": ("Модель", "Источник", "Наблюдений", "Вход", "Выход",
                            "Кеш чтение", "Кеш запись", "Reasoning", "Расход, коп."),
                "rows": [tuple(row) for row in rows],
            }
        if section == "memory":
            memory_path = (self.memory_directory / "model-router-memory.sqlite3"
                           if self.memory_directory is not None else None)
            if memory_path is None or not memory_path.is_file():
                return {"summary": [("Память", "не настроена")], "columns": (), "rows": []}
            with closing(sqlite3.connect(memory_path)) as connection:
                connection.execute("PRAGMA query_only=ON")
                entries = connection.execute("SELECT count(*) FROM entries").fetchone()[0]
                artifacts = connection.execute("SELECT count(*) FROM text_artifacts").fetchone()[0]
                bodies = connection.execute("SELECT count(*) FROM artifact_contents").fetchone()[0]
                bounds = connection.execute(
                    "SELECT min(created_at_utc), max(created_at_utc) FROM text_artifacts"
                ).fetchone()
            return {
                "summary": [
                    ("События", entries),
                    ("Версии артефактов", artifacts),
                    ("Уникальных тел", bodies),
                    ("Старейшая метка", bounds[0] or "—"),
                    ("Новейшая метка", bounds[1] or "—"),
                    ("Защищены", "goal, constraints, decisions, architecture"),
                ],
                "columns": (), "rows": [],
            }
        if section == "scores":
            with closing(self.db.connect()) as connection:
                connection.execute("PRAGMA query_only=ON")
                rows = connection.execute(
                    """SELECT model_id, model_version, category, source, count(*) AS observations,
                              sum(CASE WHEN json_extract(metrics,'$.correctness') IS NOT NULL
                                       THEN 1 ELSE 0 END) AS scored
                       FROM model_quality_observations
                       GROUP BY model_id, model_version, category, source
                       ORDER BY model_id, model_version, category, source"""
                ).fetchall()
            return {
                "summary": [("Строк оценок", len(rows))],
                "columns": ("Модель", "Версия", "Категория", "Источник", "Наблюдений", "Оценено"),
                "rows": [tuple(row) for row in rows],
            }
        if section == "queue":
            queue_path = self.path.parent / "model-router-queue.sqlite3"
            if not queue_path.is_file():
                return {"summary": [("Очередь", "не инициализирована")],
                        "columns": (), "rows": []}
            with closing(sqlite3.connect(queue_path)) as connection:
                connection.execute("PRAGMA query_only=ON")
                rows = connection.execute(
                    """SELECT operation_id, agent_id, task_id, priority, state,
                              created_at, lease_until FROM queue
                       ORDER BY created_at DESC, operation_id LIMIT 100"""
                ).fetchall()
                counts = dict(connection.execute(
                    "SELECT state, count(*) FROM queue GROUP BY state"
                ).fetchall())
            return {
                "summary": [("Ожидают", counts.get("queued", 0)),
                            ("Выполняются", counts.get("running", 0)),
                            ("Неопределённые", counts.get("uncertain", 0))],
                "columns": ("Операция", "Агент", "Задача", "Приоритет", "Состояние",
                            "Создано", "Аренда до"),
                "rows": [tuple(row) for row in rows],
            }
        if section == "statistics":
            statistics = ModelEffectiveness(self.db).get_model_effectiveness()
            return {
                "summary": [("Попыток для достаточной выборки", statistics["minimum_sample"])],
                "columns": ("Модель", "Провайдер", "Попытки", "Успешные", "Ошибки", "Успех, %", "Среднее, с"),
                "rows": [
                    (m["model_id"], m["provider_id"], m["total_attempts"],
                     m["successful_attempts"], m["failed_attempts"],
                     m["success_rate_percent"], m["average_duration_seconds"])
                    for m in statistics["models"]
                ],
            }

        queries = {
            "tasks": (
                ("Задача", "Сложность", "Статус", "Создана (UTC)"),
                """SELECT task_id, complexity_level, status, created_at_utc FROM tasks
                   ORDER BY created_at_utc DESC, task_id LIMIT 100""",
            ),
            "errors": (
                ("Задача", "Попытка", "Тип", "Время (UTC)"),
                """SELECT task_id, attempt_id, error_type, created_at_utc FROM task_errors
                   ORDER BY created_at_utc DESC, error_id LIMIT 100""",
            ),
            "approvals": (
                ("Запрос", "Задача", "Провайдер", "Модель", "Лимит, коп.", "Действует до (UTC)", "Статус"),
                """SELECT approval_id, task_id, provider_id, model_id, max_cost_kopecks,
                          expires_at_utc, status FROM approvals JOIN approval_bindings USING (approval_id, task_id)
                   ORDER BY created_at_utc DESC, approval_id LIMIT 100""",
            ),
        }
        columns, query = queries[section]
        with closing(self.db.connect()) as connection:
            connection.execute("PRAGMA query_only=ON")
            return {"columns": columns, "rows": [tuple(row) for row in connection.execute(query)]}

    def get_snapshot(self):
        result = {
            "database_available": False,
            "budget_available": False,
            "budget": None,
            "providers_count": None,
            "models_count": None,
            "tasks_count": None,
            "active_tasks_count": None,
            "completed_tasks_count": None,
            "blocked_tasks_count": None,
            "errors_count": None,
            "attempts_count": None,
            "events": [],
            "warnings": [],
            "paid_requests_allowed": False,
            "management_enabled": False,
            "budget_percent": None,
        }

        try:
            budget = self.finance.get_budget()

            result["budget"] = budget
            result["budget_available"] = True
            try:
                result["paid_requests_allowed"] = bool(
                    self.finance.paid_requests_state()["enabled"]
                )
            except Exception:
                pass

            limit = budget["limit_kopecks"]

            if limit > 0:
                used = (
                    budget["spent_kopecks"]
                    + budget["reserved_kopecks"]
                )

                result["budget_percent"] = round(
                    used * 100 / limit, 2
                )

            if budget["financial_lock_active"]:
                result["warnings"].append(
                    "Активна финансовая блокировка."
                )

            if budget["clock_rollback_detected"]:
                result["warnings"].append(
                    "Обнаружено изменение системного времени."
                )

            if budget["available_kopecks"] < 0:
                result["warnings"].append(
                    "Финансовый лимит превышен."
                )

        except Exception:
            result["warnings"].append(
                "Финансовые данные недоступны."
            )

        try:
            with closing(self.db.connect()) as conn:
                conn.execute("PRAGMA query_only = ON")
                conn.execute("BEGIN")

                queries = {
                    "providers_count":
                        "SELECT COUNT(*) FROM providers",

                    "models_count":
                        "SELECT COUNT(*) FROM model_registry",

                    "tasks_count":
                        "SELECT COUNT(*) FROM tasks",

                    "active_tasks_count":
                        "SELECT COUNT(*) FROM tasks "
                        "WHERE status IN ('pending', 'in_progress')",

                    "completed_tasks_count":
                        "SELECT COUNT(*) FROM tasks "
                        "WHERE status = 'completed'",

                    "blocked_tasks_count":
                        "SELECT COUNT(*) FROM tasks "
                        "WHERE status = 'blocked'",

                    "errors_count":
                        "SELECT COUNT(*) FROM task_errors",

                    "attempts_count":
                        "SELECT COUNT(*) FROM task_attempts",
                }

                counts = {
                    key: conn.execute(sql).fetchone()[0]
                    for key, sql in queries.items()
                }

                events = [
                    dict(row)
                    for row in conn.execute(
                        """
                        SELECT action, entity_type, result,
                               amount_kopecks, created_at_utc
                        FROM audit_events
                        ORDER BY created_at_utc DESC, rowid DESC
                        LIMIT 10
                        """
                    )
                ]

                conn.commit()

                result.update(counts)
                result["events"] = events
                result["database_available"] = True

        except Exception:
            result["warnings"].append(
                "Данные системы недоступны. "
                "Проверьте состояние SQLite."
            )

        return result
