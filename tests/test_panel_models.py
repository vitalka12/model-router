
import tempfile
import unittest

from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from panel.auth import OwnerAuth, COOKIE_NAME, PASSWORD_HASHER
from panel.catalog import CatalogService
from panel.server import create_app
from src.owner_ipc import OwnerService
from src.database import DatabaseManager
from src.provider_catalog import ProviderCatalog


class TestPanelModels(unittest.TestCase):

    PASSWORD = "Models-test-password-123"

    @classmethod
    def setUpClass(cls):
        cls.password_hash = PASSWORD_HASHER.hash(cls.PASSWORD)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

        self.root = Path(self.temp.name)
        self.db_path = self.root / "router.sqlite3"

        self.db = DatabaseManager(str(self.db_path))
        self.db.initialize(110000)

        self.catalog = ProviderCatalog(self.db)
        self.service = CatalogService(self.db_path)

        password_path = self.root / "owner.hash"
        password_path.write_text(
            self.password_hash,
            encoding="ascii",
        )

        self.auth = OwnerAuth(password_path)

        with patch.dict(
            "os.environ",
            {"MODEL_ROUTER_DB_PATH": str(self.db_path)},
        ):
            app = create_app(auth=self.auth, owner_transport=OwnerService(self.db_path).handle_packet)

        self.client = TestClient(
            app,
            base_url="http://127.0.0.1:8765",
            client=("127.0.0.1", 50000),
        )

        self.addCleanup(self.client.close)

    def authorize(self):
        token, result = self.auth.login(self.PASSWORD)
        self.assertEqual(result, "success")
        self.client.cookies.set(COOKIE_NAME, token)
        return token

    def seed(self):
        self.catalog.add_provider(
            "provider-a",
            "Provider Alpha",
            "openai_compatible",
            "https://example.com/v1",
        )

        self.catalog.add_provider(
            "provider-b",
            "Provider Beta",
            "openai_compatible",
            "https://example.org/v1",
        )

        self.catalog.add_model(
            "model-a",
            "provider-a",
            "Test Alpha Model",
            "api-alpha",
            "L1",
            context_window_tokens=32000,
            max_output_tokens=4096,
        )

        self.catalog.add_model(
            "model-b",
            "provider-b",
            "Test Beta Model",
            "api-beta",
            "L3",
            context_window_tokens=128000,
            max_output_tokens=8192,
        )

    def snapshot(self):
        connection = self.db.connect()

        try:
            return tuple(connection.iterdump())
        finally:
            connection.close()

    def test_01_authentication_required(self):
        response = self.client.get(
            "/models", follow_redirects=False
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["location"], "/login"
        )

    def test_02_authorized_access(self):
        self.authorize()
        response = self.client.get("/models")
        self.assertEqual(response.status_code, 200)

    def test_03_empty_catalog(self):
        result = self.service.get_models()

        self.assertTrue(result["available"])
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["models"], [])

    def test_04_empty_catalog_page(self):
        self.authorize()
        response = self.client.get("/models")

        self.assertIn(
            "Каталог пока пуст", response.text
        )

    def test_05_populated_catalog(self):
        self.seed()
        result = self.service.get_models()

        self.assertTrue(result["available"])
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["filtered_count"], 2)

    def test_06_model_details(self):
        self.seed()
        result = self.service.get_models()

        model = next(
            m for m in result["models"]
            if m["model_id"] == "model-a"
        )

        self.assertEqual(model["api_model_id"], "api-alpha")
        self.assertEqual(model["context_window_tokens"], 32000)
        self.assertEqual(model["max_output_tokens"], 4096)
        self.assertEqual(model["complexity_level"], "L1")

    def test_07_provider_mapping(self):
        self.seed()
        result = self.service.get_models()

        names = {
            m["model_id"]: m["provider_name"]
            for m in result["models"]
        }

        self.assertEqual(names["model-a"], "Provider Alpha")
        self.assertEqual(names["model-b"], "Provider Beta")

    def test_08_active_count(self):
        self.seed()

        self.catalog.set_model_state(
            "model-a", active=True
        )

        result = self.service.get_models()
        self.assertEqual(result["active"], 1)

    def test_09_verified_count(self):
        self.seed()

        self.catalog.set_verified(
            "model", "model-a", True
        )

        result = self.service.get_models()
        self.assertEqual(result["verified"], 1)

    def test_10_archived_count(self):
        self.seed()

        self.catalog.set_model_state(
            "model-a",
            active=False,
            archived=True,
        )

        result = self.service.get_models()
        self.assertEqual(result["archived"], 1)

    def test_11_provider_filter(self):
        self.seed()

        result = self.service.get_models(
            provider_id="provider-a"
        )

        self.assertEqual(result["total"], 2)
        self.assertEqual(result["filtered_count"], 1)
        self.assertEqual(
            result["models"][0]["model_id"], "model-a"
        )

    def test_12_level_filter(self):
        self.seed()

        result = self.service.get_models(
            complexity_level="L3"
        )

        self.assertEqual(result["filtered_count"], 1)
        self.assertEqual(
            result["models"][0]["model_id"], "model-b"
        )

    def test_13_combined_filters(self):
        self.seed()

        result = self.service.get_models(
            provider_id="provider-a",
            complexity_level="L3",
        )

        self.assertEqual(result["total"], 2)
        self.assertEqual(result["filtered_count"], 0)

    def test_14_invalid_level(self):
        self.authorize()

        response = self.client.get(
            "/models", params={"level": "L99"}
        )

        self.assertEqual(response.status_code, 400)

    def test_15_unknown_provider(self):
        self.seed()
        self.authorize()

        response = self.client.get(
            "/models",
            params={"provider": "unknown-provider"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("Модели не найдены", response.text)

    def test_16_oversized_filter(self):
        self.authorize()

        response = self.client.get(
            "/models", params={"provider": "a" * 257}
        )

        self.assertEqual(response.status_code, 400)

    def test_17_provider_status(self):
        self.seed()

        self.catalog.set_provider_state(
            "provider-a", active=True
        )

        self.catalog.set_verified(
            "provider", "provider-a", True
        )

        result = self.service.get_models(
            provider_id="provider-a"
        )

        model = result["models"][0]

        self.assertTrue(model["provider_active"])
        self.assertTrue(model["provider_verified"])

    def test_18_filtered_page(self):
        self.seed()
        self.authorize()

        response = self.client.get(
            "/models",
            params={
                "provider": "provider-a",
                "level": "L1",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("Test Alpha Model", response.text)
        self.assertNotIn("Test Beta Model", response.text)

    def test_19_write_operations_disabled(self):
        self.authorize()

        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                response = self.client.request(
                    method,
                    "/models",
                    headers={
                        "Origin": "http://127.0.0.1:8765"
                    },
                )

                self.assertEqual(response.status_code, 405)

    def test_20_database_unchanged(self):
        self.seed()
        self.authorize()

        before = self.snapshot()

        for _ in range(3):
            response = self.client.get("/models")
            self.assertEqual(response.status_code, 200)

        self.assertEqual(before, self.snapshot())

    def test_21_missing_database(self):
        missing = self.root / "missing.sqlite3"

        service = CatalogService(missing)
        result = service.get_models()

        self.assertFalse(result["available"])
        self.assertFalse(missing.exists())

    def test_22_unavailable_catalog(self):
        self.authorize()

        result = CatalogService(
            self.root / "missing.sqlite3"
        ).get_models()

        with patch.object(
            CatalogService,
            "get_models",
            return_value=result,
        ):
            response = self.client.get("/models")

        self.assertEqual(response.status_code, 503)
        self.assertIn("Каталог недоступен", response.text)

    def test_23_sensitive_fields_not_exposed(self):
        self.seed()
        self.authorize()

        response = self.client.get("/models")

        self.assertNotIn(
            "https://example.com/v1", response.text
        )

        self.assertNotIn(
            "encrypted_key_reference", response.text
        )

        result = self.service.get_models()

        allowed = {
            "model_id",
            "provider_id",
            "name",
            "api_model_id",
            "complexity_level",
            "context_window_tokens",
            "max_output_tokens",
            "is_active",
            "is_archived",
            "verified",
            "priority",
            "provider_name",
            "provider_active",
            "provider_verified",
        }

        for model in result["models"]:
            self.assertEqual(set(model), allowed)

    def test_24_html_escaping(self):
        self.seed()
        self.authorize()

        result = self.service.get_models()

        result["models"][0]["name"] = (
            "<script>alert(1)</script>"
        )

        with patch.object(
            CatalogService,
            "get_models",
            return_value=result,
        ):
            response = self.client.get("/models")

        self.assertNotIn(
            "<script>alert(1)</script>", response.text
        )

        self.assertIn(
            "&lt;script&gt;", response.text
        )

    def test_25_security_and_revoked_session(self):
        token = self.authorize()

        response = self.client.get("/models")

        self.assertEqual(
            response.headers["X-Frame-Options"], "DENY"
        )

        self.assertEqual(
            response.headers["Cache-Control"], "no-store"
        )

        self.assertIn(
            "frame-ancestors 'none'",
            response.headers["Content-Security-Policy"],
        )

        health = self.client.get("/health").json()

        self.assertFalse(health["management_enabled"])
        self.assertFalse(health["paid_requests_allowed"])

        self.auth.logout(token)

        response = self.client.get(
            "/models", follow_redirects=False
        )

        self.assertEqual(response.status_code, 303)


if __name__ == "__main__":
    unittest.main()
