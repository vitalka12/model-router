import sqlite3
import tempfile
import unittest

from pathlib import Path
from contextlib import closing

from panel.dashboard import DashboardService, format_money
from src.database import DatabaseManager
from src.task_queue import TaskQueue


class TestDashboard(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        self.path = Path(directory.name) / "router.sqlite3"
        self.db = DatabaseManager(str(self.path))
        self.db.initialize(110000)

        self.service = DashboardService(self.path, 110000)

    def test_01_money_format(self):
        self.assertEqual(format_money(110000), "1 100,00 ₽")
        self.assertEqual(format_money(12345), "123,45 ₽")

    def test_02_negative_money(self):
        self.assertEqual(format_money(-150), "-1,50 ₽")

    def test_03_unknown_money(self):
        self.assertEqual(format_money(None), "—")

    def test_04_budget_available(self):
        result = self.service.get_snapshot()

        self.assertTrue(result["budget_available"])
        self.assertEqual(
            result["budget"]["limit_kopecks"], 110000
        )

    def test_05_database_available(self):
        result = self.service.get_snapshot()
        self.assertTrue(result["database_available"])

    def test_06_paid_requests_disabled(self):
        result = self.service.get_snapshot()
        self.assertFalse(result["paid_requests_allowed"])
        self.assertFalse(result["management_enabled"])

    def test_07_empty_tasks(self):
        result = self.service.get_snapshot()

        self.assertEqual(result["tasks_count"], 0)
        self.assertEqual(result["active_tasks_count"], 0)

    def test_08_real_task_counts(self):
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO tasks
                (task_id, user_query_hash, complexity_level,
                 financial_date_msk, status)
                VALUES (?, ?, ?, ?, ?)
                """,
                ("t1", "hash", "L2", "2026-01-01", "pending")
            )

        result = self.service.get_snapshot()

        self.assertEqual(result["tasks_count"], 1)
        self.assertEqual(result["active_tasks_count"], 1)

    def test_09_missing_database(self):
        missing = self.path.parent / "missing.sqlite3"

        result = DashboardService(
            missing, 110000
        ).get_snapshot()

        self.assertFalse(result["database_available"])
        self.assertFalse(result["budget_available"])
        self.assertIsNone(result["tasks_count"])
        self.assertFalse(missing.exists())

    def test_10_corrupt_database(self):
        corrupt = self.path.parent / "corrupt.sqlite3"
        corrupt.write_bytes(b"invalid database")

        result = DashboardService(
            corrupt, 110000
        ).get_snapshot()

        self.assertFalse(result["database_available"])
        self.assertFalse(result["budget_available"])

        self.assertEqual(
            corrupt.read_bytes(), b"invalid database"
        )

    def test_11_read_only_snapshot(self):
        def counts():
            with closing(self.db.connect()) as conn:
                return tuple(
                    conn.execute(
                        "SELECT COUNT(*) FROM " + table
                    ).fetchone()[0]
                    for table in (
                        "daily_budget",
                        "financial_operations",
                        "financial_transactions",
                        "reservations",
                        "audit_events",
                    )
                )

        before = counts()

        self.service.get_snapshot()
        self.service.get_snapshot()

        self.assertEqual(before, counts())

    def test_12_budget_percentage(self):
        result = self.service.get_snapshot()
        self.assertEqual(result["budget_percent"], 0)

    def test_13_scores_section_counts_without_metric_body(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                """INSERT INTO model_quality_observations
                   (attempt_id, source, model_id, model_version, category, metrics, created_at_utc)
                   VALUES (?,?,?,?,?,?,?)""",
                ("attempt-1", "synthetic", "model-a", "v1", "programming",
                 '{"correctness": 90}', "2026-11-30T00:00:00Z"),
            )
        result = self.service.get_section("scores")
        self.assertEqual(result["columns"][0], "Модель")
        self.assertEqual(len(result["rows"]), 1)
        self.assertEqual(result["rows"][0][4], 1)
        self.assertEqual(result["rows"][0][5], 1)
        self.assertNotIn("correctness", str(result["rows"]))

    def test_14_queue_section_handles_missing_and_present_queue(self):
        missing = self.service.get_section("queue")
        self.assertEqual(missing["rows"], [])
        self.assertEqual(missing["summary"][0][1], "не инициализирована")
        queue = TaskQueue(self.path.parent)
        queue.initialize()
        queue.enqueue("op1", "agent-a", "task-1")
        result = self.service.get_section("queue")
        self.assertEqual(result["summary"][0][1], 1)
        self.assertEqual(result["rows"][0][0], "op1")
        self.assertEqual(result["rows"][0][4], "queued")

    def test_15_unknown_section_is_rejected(self):
        with self.assertRaises(KeyError):
            self.service.get_section("unknown")

    def test_16_memory_section_reports_counts(self):
        from src.memory_adapter import MemoryAdapter

        with tempfile.TemporaryDirectory() as memory_directory:
            memory = MemoryAdapter(memory_directory, role="controller")
            memory.initialize()
            memory.save_text_artifact(b"task", b"attempt", "result", "body")
            service = DashboardService(self.path, 110000, memory_directory=memory_directory)
            result = service.get_section("memory")
            self.assertEqual(result["summary"][0][1], 0)
            self.assertEqual(result["summary"][1][1], 1)
            self.assertEqual(result["summary"][2][1], 1)
            self.assertEqual(result["rows"], [])
        missing = self.service.get_section("memory")
        self.assertEqual(missing["summary"][0][1], "не настроена")

    def test_17_analytics_section_sums_without_secrets(self):
        metrics = ('{"input_tokens":10,"output_tokens":2,"cache_read_tokens":1,'
                   '"cache_write_tokens":0,"reasoning_tokens":1,"cost_kopecks":5}')
        with closing(sqlite3.connect(self.path)) as connection, connection:
            for attempt in ("attempt-1", "attempt-2"):
                connection.execute(
                    """INSERT INTO model_quality_observations
                       (attempt_id, source, model_id, model_version, category, metrics, created_at_utc)
                       VALUES (?,?,?,?,?,?,?)""",
                    (attempt, "synthetic", "model-a", "v1", "programming", metrics,
                     "2026-11-30T00:00:00Z"),
                )
        result = self.service.get_section("analytics")
        self.assertEqual(result["summary"], [("Строк", 1), ("Наблюдений", 2)])
        self.assertEqual(result["rows"][0], (
            "model-a", "synthetic", 2, 20, 4, 2, 0, 2, 10,
        ))
        self.assertNotIn("secret", str(result).lower())
        self.assertNotIn("key", str(result).lower())

    def test_18_localhost_section_reports_paths(self):
        service = DashboardService(
            self.path, 110000, memory_directory=str(self.path.parent / "memory"),
            mcp_db_path=str(self.path), mcp_transport="stdio",
        )
        values = dict(service.get_section("localhost")["summary"])
        self.assertEqual(values["Панель"], "127.0.0.1:8765")
        self.assertEqual(values["Схема панели"], "v9")
        self.assertEqual(values["MCP транспорт"], "stdio")
        self.assertEqual(values["БД панели и MCP совпадают"], "да")
        self.assertEqual(values["Файл очереди"], "нет")

    def test_19_localhost_reports_mcp_mismatch(self):
        service = DashboardService(
            self.path, 110000, mcp_db_path=str(self.path.parent / "other.sqlite3"),
        )
        values = dict(service.get_section("localhost")["summary"])
        self.assertEqual(values["БД панели и MCP совпадают"], "нет")

    def test_20_old_schema_returns_notice_not_503(self):
        old = self.path.parent / "old.sqlite3"
        with closing(sqlite3.connect(old)) as connection, connection:
            connection.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY)")
            connection.execute("INSERT INTO schema_migrations VALUES (1)")
            connection.execute("INSERT INTO schema_migrations VALUES (2)")
        result = DashboardService(old, 110000).get_section("tasks")
        values = dict(result["summary"])
        self.assertEqual(values["База данных"], "несовместимая или недоступная схема")
        self.assertEqual(values["Версии"], "v1, v2")
        self.assertEqual(values["Требуется"], "v9")
        self.assertEqual(result["rows"], [])

    def test_21_missing_db_returns_notice_not_503(self):
        missing = self.path.parent / "missing2.sqlite3"
        result = DashboardService(missing, 110000).get_section("finance")
        values = dict(result["summary"])
        self.assertEqual(values["База данных"], "несовместимая или недоступная схема")
        self.assertEqual(result["rows"], [])

    def test_22_network_section_lists_agents(self):
        from src.agent_registry import AgentRegistry

        with tempfile.TemporaryDirectory() as registry_directory:
            registry = AgentRegistry(registry_directory)
            registry.initialize()
            registry.register(
                "cline-1", "cline", "ide",
                capabilities=("execute", "review"), pid=321, ttl_seconds=300,
            )
            service = DashboardService(
                self.path, 110000, agent_registry_directory=registry_directory,
            )
            result = service.get_section("network")
            self.assertEqual(result["summary"], [("Всего", 1), ("Онлайн", 1), ("Офлайн", 0)])
            self.assertEqual(result["rows"][0][0], "cline-1")
            self.assertEqual(result["rows"][0][3], "online")
        missing = self.service.get_section("network")
        self.assertEqual(missing["summary"][0][1], "не инициализирован")


if __name__ == "__main__":
    unittest.main()
