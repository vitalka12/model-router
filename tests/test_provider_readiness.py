import tempfile
import unittest
from pathlib import Path

from src.database import DatabaseManager
from src.provider_catalog import ProviderCatalog
from src.provider_readiness import ProviderReadinessService, probe_protocol


class ProviderReadinessTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = DatabaseManager(str(self.root / "router.sqlite3"))
        self.db.initialize(110000)
        self.catalog = ProviderCatalog(self.db)
        self.service = ProviderReadinessService(self.db.db_path)

    def add_provider(self, provider_id, base_url="https://api.deepseek.com"):
        self.catalog.add_provider(provider_id, provider_id.title(), "openai_compatible",
                                  base_url)
        self.catalog.update_provider(provider_id, name=provider_id.title(),
                                     protocol="openai_compatible", base_url=base_url,
                                     daily_limit_kopecks=100000,
                                     individual_limit_kopecks=100000)
        self.catalog.add_model(provider_id + "-chat", provider_id, "Chat", "chat-model",
                               "L3", context_window_tokens=65536,
                               max_output_tokens=8192, capabilities=("tools", "streaming", "reasoning"))
        self.catalog.set_tariff(provider_id + "-chat", (1, 2, 0, 0, 0), "1")
        self.catalog.set_verified("model", provider_id + "-chat", True)
        self.catalog.set_model_state(provider_id + "-chat", active=True)
        self.catalog.set_verified("provider", provider_id, True)
        self.catalog.set_provider_state(provider_id, active=True)

    def add_key_reference(self, provider_id):
        with self.db.transaction() as c:
            c.execute("INSERT INTO provider_api_keys(provider_id,encrypted_key_reference) "
                      "VALUES(?,?)", (provider_id, "a" * 32))

    def test_01_probe_formats(self):
        probe = probe_protocol("openai_compatible", "https://api.deepseek.com",
                               "chat-model")
        self.assertTrue(probe["request_ok"])
        self.assertTrue(probe["reply_ok"])
        self.assertTrue(probe["tool_fixture_ok"])
        self.assertTrue(probe["usage_ok"])
        self.assertTrue(probe["streaming_fixture_ok"])
        self.assertTrue(probe["error_handling_ok"])
        self.assertFalse(probe["production_tools"])
        self.assertFalse(probe["production_streaming"])

    def test_02_deepseek_configuration(self):
        self.add_provider("deepseek")
        result = self.service.check("deepseek")
        self.assertFalse(result["configuration_ready"])
        self.assertIn("api_key_absent", result["reasons"])
        self.assertTrue(result["tariff_ready"])
        self.assertTrue(result["tools_ready"])
        self.assertTrue(result["streaming_ready"])
        self.assertTrue(result["models"][0]["tool_capable"])
        self.assertTrue(result["models"][0]["reasoning_capable"])
        self.assertTrue(result["probe"]["request_ok"])
        self.assertTrue(result["tool_calls_fixture"])
        self.assertFalse(result["network_used"])
        self.add_key_reference("deepseek")
        result = self.service.check("deepseek")
        self.assertTrue(result["configuration_ready"], result["reasons"])
        self.assertTrue(result["has_api_key"])

    def test_03_inactive_or_unverified_is_reported(self):
        self.add_provider("timeweb", "https://api.timeweb.ai/v1")
        self.catalog.set_provider_state("timeweb", active=False)
        self.catalog.set_verified("provider", "timeweb", False)
        result = self.service.check("timeweb")
        self.assertIn("provider_inactive", result["reasons"])
        self.assertIn("provider_unverified", result["reasons"])
        self.assertEqual(result["probe"]["request_ok"], True)

    def test_04_responses_streaming_capability(self):
        probe = probe_protocol("openai_responses", "https://api.timeweb.ai/v1", "model")
        self.assertTrue(probe["request_ok"])
        self.assertTrue(probe["reply_ok"])
        self.assertTrue(probe["usage_ok"])
        self.assertTrue(probe["production_streaming"])

    def test_05_status_skips_builtin_and_unknown(self):
        self.catalog.add_provider("builtin", "Builtin", "builtin")
        self.add_provider("deepseek")
        status = self.service.status()
        self.assertEqual([item["provider_id"] for item in status["providers"]],
                         ["deepseek"])
        with self.assertRaises(ValueError):
            self.service.check("missing")


if __name__ == "__main__":
    unittest.main()
