"""Тесты загрузки и валидации конфигурации."""

import os
import sys
import unittest

# Добавляем корень проекта в путь
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from router_mcp.config import RouterConfig, CONFIG_PATH


class TestConfig(unittest.TestCase):
    def test_load_defaults(self):
        config = RouterConfig.load(CONFIG_PATH)
        self.assertEqual(config.name, "model-router")
        self.assertEqual(config.version, "1.1.0")
        self.assertEqual(config.daily_limit_kopecks, 110000)
        self.assertEqual(config.timezone, "Europe/Moscow")
        self.assertEqual(config.max_failed_attempts, 3)
        self.assertTrue(config.required_for_paid)
        self.assertFalse(config.paid_requests_allowed)
        self.assertFalse(config.unknown_cost_allowed)
        self.assertEqual(config.panel_host, "127.0.0.1")

    def test_get_provider(self):
        config = RouterConfig.load(CONFIG_PATH)
        provider = config.get_provider("clinerpass_builtin")
        self.assertIsNotNone(provider)
        self.assertEqual(provider["id"], "clinerpass_builtin")
        self.assertIsNone(config.get_provider("nonexistent"))

    def test_get_model(self):
        config = RouterConfig.load(CONFIG_PATH)
        model = config.get_model("nemotron-lightning")
        self.assertIsNotNone(model)
        self.assertEqual(model["complexity_level"], "L1")
        self.assertIsNone(config.get_model("nonexistent"))

    def test_get_models_by_level(self):
        config = RouterConfig.load(CONFIG_PATH)
        l1_models = config.get_models_by_level("L1")
        self.assertGreaterEqual(len(l1_models), 1)
        self.assertTrue(all(m["complexity_level"] == "L1" for m in l1_models))


if __name__ == "__main__":
    unittest.main()
