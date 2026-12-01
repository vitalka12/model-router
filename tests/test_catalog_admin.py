import http.client
import json
import tempfile
import unittest
from pathlib import Path

from src.catalog_admin import CatalogAdmin, serve
from src.database import DatabaseManager

TOKEN = "a" * 48


class CatalogAdminTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / "router.sqlite3")
        DatabaseManager(self.db_path).initialize(110000)
        self.server = serve(CatalogAdmin(self.db_path), 0, TOKEN)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def post(self, path, payload, token=TOKEN):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        body = json.dumps(payload)
        headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        connection.request("POST", path, body=body, headers=headers)
        response = connection.getresponse()
        data = json.loads(response.read())
        connection.close()
        return response.status, data

    def test_01_token_is_required(self):
        status, data = self.post("/admin/catalog/list", {}, token=None)
        self.assertEqual(status, 403)
        self.assertEqual(data["error"], "forbidden")
        status, _ = self.post("/admin/catalog/list", {}, token="b" * 48)
        self.assertEqual(status, 403)

    def test_02_provider_model_tariff(self):
        status, data = self.post("/admin/provider/upsert", {
            "provider_id": "deepseek", "name": "DeepSeek",
            "protocol": "openai_compatible", "base_url": "https://api.deepseek.com",
            "priority": 10, "active": True})
        self.assertEqual(status, 200, data)
        provider = data["result"]["providers"][0]
        self.assertEqual(provider["provider_id"], "deepseek")
        self.assertEqual(provider["is_active"], 1)

        status, data = self.post("/admin/model/upsert", {
            "model_id": "deepseek-flash", "provider_id": "deepseek",
            "name": "DeepSeek Flash", "api_model_id": "deepseek-flash",
            "complexity_level": "L3", "context_window_tokens": 1048576,
            "max_output_tokens": 4096, "capabilities": ["tools", "streaming"],
            "active": True})
        self.assertEqual(status, 200, data)
        model = [row for row in data["result"]["models"]
                 if row["model_id"] == "deepseek-flash"][0]
        self.assertEqual(model["is_active"], 1)
        self.assertIsNone(model["tariff"])

        status, data = self.post("/admin/tariff/set", {
            "model_id": "deepseek-flash", "rates": [3, 12, 1, 0, 12],
            "multiplier": "1"})
        self.assertEqual(status, 200, data)
        model = [row for row in data["result"]["models"]
                 if row["model_id"] == "deepseek-flash"][0]
        self.assertEqual(model["tariff"]["input_rate"], 3)
        self.assertEqual(model["tariff"]["output_rate"], 12)
        self.assertEqual(model["tariff"]["cache_read_rate"], 1)

        status, data = self.post("/admin/verify/set", {
            "kind": "model", "id": "deepseek-flash", "verified": True})
        self.assertEqual(status, 200, data)
        model = [row for row in data["result"]["models"]
                 if row["model_id"] == "deepseek-flash"][0]
        self.assertEqual(model["verified"], 1)

        status, data = self.post("/admin/state/set", {
            "kind": "model", "id": "deepseek-flash", "active": False})
        self.assertEqual(status, 200, data)
        model = [row for row in data["result"]["models"]
                 if row["model_id"] == "deepseek-flash"][0]
        self.assertEqual(model["is_active"], 0)

    def test_03_validation_and_limits(self):
        status, data = self.post("/admin/provider/upsert", {
            "provider_id": "local", "name": "Local",
            "protocol": "openai_compatible", "base_url": "http://127.0.0.1:9000"})
        self.assertEqual(status, 400)
        self.assertIn("invalid_endpoint", data["error"])

        status, _ = self.post("/admin/tariff/set", {
            "model_id": "missing", "rates": [1, 2]})
        self.assertEqual(status, 400)

        status, _ = self.post("/admin/finance/approve", {})
        self.assertEqual(status, 404)

        status, _ = self.post("/admin/catalog/list", {}, token="short")
        self.assertEqual(status, 403)

    def test_04_unknown_action_and_model_without_provider(self):
        status, _ = self.post("/admin/nothing", {})
        self.assertEqual(status, 404)
        status, data = self.post("/admin/model/upsert", {
            "model_id": "m1", "provider_id": "nope", "name": "M",
            "api_model_id": "m", "complexity_level": "L1"})
        self.assertEqual(status, 404)
        self.assertIn("not_found", data["error"])

    def test_06_owner_commands_via_channel(self):
        status, data = self.post("/admin/owner/call", {
            "group": "finance", "method": "settings_view", "args": [], "kwargs": {}})
        self.assertEqual(status, 200, data)
        self.assertIn("budget", data["result"])
        self.assertIn("paid", data["result"])

        status, data = self.post("/admin/owner/call", {
            "group": "shutdown", "method": "state", "args": [], "kwargs": {}})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["result"], [False, 0])

        status, data = self.post("/admin/owner/call", {
            "group": "dashboard", "method": "get_section", "args": ["approvals"],
            "kwargs": {}})
        self.assertEqual(status, 200, data)
        self.assertIn("columns", data["result"])

    def test_07_owner_whitelist_is_enforced(self):
        status, data = self.post("/admin/owner/call", {
            "group": "finance", "method": "drop_all", "args": [], "kwargs": {}})
        self.assertEqual(status, 400)
        self.assertEqual(data["error"], "ValueError")
        status, _ = self.post("/admin/owner/call", {"group": "x"})
        self.assertEqual(status, 400)

    def test_08_key_import_through_owner_channel(self):
        status, _ = self.post("/admin/provider/upsert", {
            "provider_id": "deepseek", "name": "DeepSeek",
            "protocol": "openai_compatible", "base_url": "https://api.deepseek.com",
            "active": True})
        self.assertEqual(status, 200)
        secret = "sk-" + "a" * 40
        status, data = self.post("/admin/owner/call", {
            "group": "keys", "method": "import_key",
            "args": ["deepseek", secret, False], "kwargs": {}})
        self.assertEqual(status, 200, data)
        self.assertNotIn(secret, json.dumps(data))
        status, data = self.post("/admin/owner/call", {
            "group": "keys", "method": "provider_key_status",
            "args": ["deepseek"], "kwargs": {}})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["result"]["registered"], 1)
        status, data = self.post("/admin/owner/call", {
            "group": "keys", "method": "delete_key",
            "args": ["deepseek"], "kwargs": {}})
        self.assertEqual(status, 200, data)

    def test_05_loopback_and_token_policy(self):
        with self.assertRaises(ValueError):
            serve(CatalogAdmin(self.db_path), 0, TOKEN, host="0.0.0.0")
        with self.assertRaises(ValueError):
            serve(CatalogAdmin(self.db_path), 0, "short")


if __name__ == "__main__":
    unittest.main()
