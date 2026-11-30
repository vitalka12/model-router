"""Тесты MCP-инструментов: get_router_status, list_models, get_budget."""

import os
import sys
import unittest
import tempfile
from pathlib import Path
from src.database import DatabaseManager
from src.provider_catalog import ProviderCatalog
from src.finance import FinanceController

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from router_mcp.config import RouterConfig, CONFIG_PATH
from router_mcp.tools import make_tools


class TestTools(unittest.TestCase):
    def setUp(self):
        self.config = RouterConfig.load(CONFIG_PATH)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = DatabaseManager(str(Path(directory.name) / "test.sqlite3"))
        self.db.initialize(self.config.daily_limit_kopecks)
        cat = ProviderCatalog(self.db)
        cat.add_provider("fixture-provider", "Fixture provider", "builtin")
        cat.add_model("fixture-model", "fixture-provider", "Fixture model", "fixture-api", "L1")
        self.tools = make_tools(self.config, FinanceController(self.db))

    def test_missing_database_fails_closed(self):
        missing = DatabaseManager(str(Path(self.db.db_path).with_name("missing.sqlite3")))
        tools = make_tools(self.config, FinanceController(missing))
        self.assertEqual(tools["get_router_status"]()["status"], "financial_unavailable")
        from src.database import DatabaseNotFoundError
        with self.assertRaises(DatabaseNotFoundError):
            tools["get_budget"]()
        self.assertFalse(Path(missing.db_path).exists())

    def test_get_router_status(self):
        result = self.tools["get_router_status"]()
        self.assertEqual(result["name"], "model-router")
        self.assertEqual(result["version"], "1.1.0")
        self.assertEqual(result["status"], "running")
        self.assertEqual(result["daily_limit_kopecks"], 110000)
        self.assertFalse(result["paid_requests_allowed"])
        self.assertTrue(result["required_for_paid"])
        self.assertFalse(result["unknown_cost_allowed"])
        self.assertEqual(result["local_panel_host"], "127.0.0.1")

    def test_list_models_all(self):
        result = self.tools["list_models"]()
        self.assertGreaterEqual(result["count"], 1)
        for m in result["models"]:
            self.assertIn("id", m)
            self.assertIn("name", m)
            self.assertIn("complexity_level", m)
            self.assertIn("verified", m)

    def test_list_models_filter_l1(self):
        result = self.tools["list_models"](complexity_level="L1")
        for m in result["models"]:
            self.assertEqual(m["complexity_level"], "L1")

    def test_list_models_filter_invalid(self):
        result = self.tools["list_models"](complexity_level="L99")
        self.assertEqual(result["count"], 0)

    def test_get_budget(self):
        result = self.tools["get_budget"]()
        self.assertEqual(result["daily_limit_kopecks"], 110000)
        self.assertEqual(result["spent_kopecks"], 0)
        self.assertEqual(result["reserved_kopecks"], 0)
        self.assertEqual(result["remaining_kopecks"], 110000)
        self.assertEqual(result["timezone"], "Europe/Moscow")
        self.assertFalse(result["paid_requests_allowed"])
        self.assertTrue(result["recovery"]["healthy"])


if __name__ == "__main__":
    unittest.main()
class TestDynamicCatalog(unittest.TestCase):
    setUp = TestTools.setUp
    def test_live_catalog(self):
        cat = ProviderCatalog(self.db)
        cat.add_model('second', 'fixture-provider', 'Second', 'second-api', 'L2')
        self.assertEqual(self.tools['list_models']()['count'], 2)
        self.assertEqual(self.tools['get_model_info']('second')['complexity_level'], 'L2')
        self.assertEqual(self.tools['list_providers']()['count'], 1)
        self.assertNotIn('base_url', self.tools['get_provider_info']('fixture-provider'))

    def test_estimate(self):
        estimate = self.tools['estimate_request_cost']
        self.assertFalse(estimate('fixture-model', 1000, 0)['cost_known'])
        ProviderCatalog(self.db).set_tariff('fixture-model', [120000, 0, 0, 0, 0])
        result = estimate('fixture-model', 1000, 0)
        self.assertEqual(result['max_cost_kopecks'], 120000)
        self.assertFalse(result['within_router_budget'])
        self.assertFalse(result['execution_allowed'])
        with self.assertRaises(ValueError): estimate('fixture-model', -1, 0)

