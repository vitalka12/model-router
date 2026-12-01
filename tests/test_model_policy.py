"""Employee model policy: auto/manual, fallback, cost, capabilities, cooldown."""

import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from src.database import DatabaseManager
from src.finance import FinanceController
from src.model_policy import ModelPolicy, ModelPolicyError
from src.provider_catalog import ProviderCatalog
from src.router import TaskRouter


class ModelPolicyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = DatabaseManager(str(Path(directory.name) / "router.sqlite3"))
        self.db.initialize(110000)
        self.finance = FinanceController(self.db, 110000)
        self.finance.set_paid_requests(True, self.finance.paid_requests_state()["revision"])
        self.catalog = ProviderCatalog(self.db)
        for provider, model, tariff, caps in (
                ("p1", "m1", (10, 20, 0, 0, 0), ["tools"]),
                ("p2", "m2", (1, 2, 0, 0, 0), ["tools"]),
                ("p3", "m3", (1, 1, 0, 0, 0), ["vision"])):
            self.catalog.add_provider(provider, provider, "builtin")
            self.catalog.update_provider(provider, name=provider, protocol="builtin",
                                         daily_limit_kopecks=100000,
                                         individual_limit_kopecks=100000)
            self.catalog.set_verified("provider", provider, True)
            self.catalog.set_provider_state(provider, active=True)
            self.catalog.add_model(model, provider, model, "api", "L3",
                                   context_window_tokens=65536,
                                   max_output_tokens=8192, capabilities=caps)
            self.catalog.set_tariff(model, tariff, "1")
            self.catalog.set_verified("model", model, True)
            self.catalog.set_model_state(model, active=True)
        self.policy = ModelPolicy(TaskRouter(None, self.finance), self.catalog,
                                  self.finance)

    def agent(self, models=("m1", "m2"), **policy):
        return {"models": list(models), "policy": policy}

    def test_01_manual_uses_primary(self):
        chosen = self.policy.choose(self.agent(model_mode="manual"), "test sql database")
        self.assertEqual(chosen["model_id"], "m1")
        self.assertEqual(chosen["mode"], "manual")

    def test_02_manual_falls_back_when_primary_inactive(self):
        self.catalog.set_model_state("m1", active=False)
        chosen = self.policy.choose(self.agent(model_mode="manual"), "test sql database")
        self.assertEqual(chosen["model_id"], "m2")

    def test_03_auto_respects_allowed_and_capabilities(self):
        chosen = self.policy.choose(self.agent(model_mode="auto"),
                                    "test sql database", input_tokens=10)
        self.assertIn(chosen["model_id"], {"m1", "m2"})
        vision = self.policy.choose(
            self.agent(models=("m3",), model_mode="auto",
                       required_capabilities=["vision"]), "test sql database", input_tokens=10)
        self.assertEqual(vision["model_id"], "m3")

    def test_04_provider_restriction_and_quality(self):
        chosen = self.policy.choose(
            self.agent(model_mode="auto", allowed_providers=["p2"]),
            "test sql database", input_tokens=10)
        self.assertEqual(chosen["model_id"], "m2")
        with self.assertRaises(ModelPolicyError):
            self.policy.choose(
                self.agent(model_mode="auto", min_quality=5), "test sql database",
                input_tokens=10)

    def test_05_max_cost_falls_back(self):
        chosen = self.policy.choose(
            self.agent(model_mode="auto", max_cost_kopecks=60),
            "test sql database", input_tokens=1000)
        self.assertEqual(chosen["model_id"], "m2")
        self.assertLessEqual(chosen["max_cost_kopecks"], 60)

    def test_06_provider_cooldown_is_skipped(self):
        with closing(self.db.connect()) as connection, connection:
            connection.execute(
                "INSERT INTO provider_cooldowns(provider_id,until_utc) VALUES (?,?)",
                ("p1", "2999-01-01T00:00:00Z"))
        chosen = self.policy.choose(self.agent(model_mode="auto"), "test sql database",
                                    input_tokens=10)
        self.assertEqual(chosen["model_id"], "m2")

    def test_08_escalates_only_upward(self):
        chosen = self.policy.choose(self.agent(model_mode="auto"),
                                    "обычная задача", input_tokens=10)
        self.assertEqual(chosen["complexity_level"], "L3")
        with self.assertRaises(ModelPolicyError):
            self.policy.choose(self.agent(model_mode="auto"),
                               "security migration production", input_tokens=10)

    def test_07_no_granted_model(self):
        with self.assertRaises(ModelPolicyError):
            self.policy.choose({"models": [], "policy": {}}, "test sql database")
        with self.assertRaises(ModelPolicyError):
            self.policy.choose(self.agent(model_mode="bad"), "test sql database")


if __name__ == "__main__":
    unittest.main()
