import tempfile
import unittest
from pathlib import Path

from src.database import DatabaseManager
from src.provider_catalog import ProviderCatalog
from src.timeweb_gateway import (
    SyntheticTimewebTransport, TimewebGateway, TimewebService,
)


class TimewebGatewayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = DatabaseManager(str(Path(directory.name) / "router.sqlite3"))
        self.db.initialize(110000)
        self.catalog = ProviderCatalog(self.db)
        self.catalog.add_provider("timeweb", "Timeweb AI Gateway", "openai_compatible",
                                  "https://api.timeweb.ai/v1")
        self.gateway = TimewebGateway(self.catalog, SyntheticTimewebTransport())

    def test_01_synthetic_connection(self):
        result = self.gateway.check_connection("timeweb")
        self.assertTrue(result["ok"])
        self.assertTrue(result["synthetic"])
        self.assertEqual(result["models"], 2)
        with self.assertRaises(ValueError):
            self.gateway.check_connection("missing")

    def test_02_import_models_inactive_and_idempotent(self):
        first = self.gateway.import_models("timeweb")
        self.assertEqual(len(first["created"]), 2)
        self.assertFalse(first["activated"])
        models = self.catalog.list_models()
        self.assertTrue(all(not model["is_active"] for model in models))
        self.assertTrue(all(not model["verified"] for model in models))
        again = self.gateway.import_models("timeweb")
        self.assertEqual(again["created"], [])

    def test_03_tariff_comparison_unknown_not_zero(self):
        self.gateway.import_models("timeweb")
        model_id = self.catalog.list_models()[0]["model_id"]
        comparison = self.gateway.compare()
        self.assertTrue(all(item["sample_cost_kopecks"] is None for item in comparison))
        self.gateway.set_tariff(model_id, input_per_million_kopecks=15000,
                                output_per_million_kopecks=30000)
        comparison = {item["model_id"]: item for item in self.gateway.compare()}
        self.assertEqual(comparison[model_id]["sample_cost_kopecks"], 30)

    def test_04_selection_requires_verified_active_model(self):
        self.gateway.import_models("timeweb")
        self.assertIsNone(self.gateway.select_model("L3", [1000, 500, 0, 0, 0]))
        model_id = self.catalog.list_models()[0]["model_id"]
        self.gateway.set_tariff(model_id, input_per_million_kopecks=15000,
                                output_per_million_kopecks=30000)
        self.catalog.update_provider("timeweb", name="Timeweb AI Gateway",
                                     protocol="openai_compatible",
                                     base_url="https://api.timeweb.ai/v1",
                                     daily_limit_kopecks=100000,
                                     individual_limit_kopecks=100000)
        self.catalog.set_verified("model", model_id, True)
        self.catalog.set_model_state(model_id, active=True)
        self.catalog.set_verified("provider", "timeweb", True)
        self.catalog.set_provider_state("timeweb", active=True)
        chosen = self.gateway.select_model("L3", [1000, 500, 0, 0, 0],
                                           max_cost_kopecks=1000)
        self.assertEqual(chosen["model_id"], model_id)
        self.assertFalse(chosen["execution_allowed"])

    def test_05_service_status(self):
        service = TimewebService(self.db.db_path)
        view = service.status()
        self.assertTrue(view["synthetic"])
        self.assertIn("comparison", view)
        self.assertTrue(any(row["provider_id"] == "timeweb" for row in view["providers"]))
        self.assertFalse(service.status()["providers"][0]["has_api_key"])
        self.assertTrue(any(row["provider_id"] == "timeweb" for row in view["readiness"]))


if __name__ == "__main__":
    unittest.main()
