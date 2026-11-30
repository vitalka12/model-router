
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from panel.auth import OwnerAuth, PASSWORD_HASHER, COOKIE_NAME
from panel.catalog import CatalogService
from panel.server import create_app
from src.owner_ipc import OwnerService

from src.database import DatabaseManager
from src.provider_catalog import ProviderCatalog
from src.finance import FinanceController


ORIGIN = "http://127.0.0.1:8765"
PASSWORD = "Catalog-test-password-123"


class TestPanelCatalog(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.password_hash = PASSWORD_HASHER.hash(PASSWORD)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        self.root = Path(directory.name)
        self.db_path = self.root / "router.sqlite3"

        self.db = DatabaseManager(str(self.db_path))
        self.db.initialize(110000)

        self.catalog = ProviderCatalog(self.db)
        self.service = CatalogService(self.db_path)

        password_path = self.root / "owner.hash"
        password_path.write_text(
            self.password_hash, encoding="ascii"
        )

        self.auth = OwnerAuth(password_path)

        with patch.dict(
            "os.environ",
            {"MODEL_ROUTER_DB_PATH": str(self.db_path)}
        ):
            self.app = create_app(auth=self.auth, owner_transport=OwnerService(self.db_path).handle_packet)

        self.client = TestClient(
            self.app,
            base_url=ORIGIN,
            client=("127.0.0.1", 50000),
        )

        self.addCleanup(self.client.close)

    def authorize(self):
        token, result = self.auth.login(PASSWORD)
        self.assertEqual(result, "success")
        self.client.cookies.set(COOKIE_NAME, token)
        return token

    def add_provider(self, provider_id="test-provider",
                     name="Test Provider", priority=10):

        self.catalog.add_provider(
            provider_id,
            name,
            "openai_compatible",
            "https://example.com/v1",
            priority=priority,
        )

    def snapshot(self):
        connection = self.db.connect()
        try:
            # Nonce claims are durable even when the requested mutation is refused.
            return tuple(line for line in connection.iterdump()
                         if not line.startswith("INSERT INTO \"audit_events\" VALUES('owner-ipc-"))
        finally:
            connection.close()

    def test_01_authentication_required(self):
        response = self.client.get(
            "/providers", follow_redirects=False
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/login")

    def test_02_authorized_access(self):
        self.authorize()
        response = self.client.get("/providers")
        self.assertEqual(response.status_code, 200)

    def test_03_empty_catalog(self):
        result = self.service.get_providers()
        self.assertTrue(result["available"])
        self.assertEqual(result["providers"], [])
        self.assertEqual(result["total"], 0)

    def test_04_empty_catalog_page(self):
        self.authorize()
        response = self.client.get("/providers")
        self.assertIn("Каталог пока пуст", response.text)

    def test_05_provider_displayed(self):
        self.add_provider()
        self.authorize()
        response = self.client.get("/providers")
        self.assertIn("Test Provider", response.text)
        self.assertIn("test-provider", response.text)

    def test_06_active_provider_count(self):
        self.add_provider()
        self.catalog.set_provider_state(
            "test-provider", active=True
        )
        result = self.service.get_providers()
        self.assertEqual(result["active"], 1)

    def test_07_archived_provider_count(self):
        self.add_provider()
        self.catalog.set_provider_state(
            "test-provider", active=False, archived=True
        )
        result = self.service.get_providers()
        self.assertEqual(result["archived"], 1)
        self.assertEqual(result["active"], 0)

    def test_08_verified_provider_count(self):
        self.add_provider()
        self.catalog.set_verified(
            "provider", "test-provider", True
        )
        result = self.service.get_providers()
        self.assertEqual(result["verified"], 1)

    def test_09_priority_order(self):
        self.add_provider("low", "Low", 1)
        self.add_provider("high", "High", 100)
        result = self.service.get_providers()
        self.assertEqual(
            [p["provider_id"] for p in result["providers"]],
            ["high", "low"]
        )

    def test_10_endpoint_not_exposed(self):
        self.add_provider()
        self.authorize()
        response = self.client.get("/providers")
        self.assertNotIn(
            "https://example.com/v1", response.text
        )

    def test_11_provider_fields_allowlist(self):
        self.add_provider()
        provider = self.service.get_providers()["providers"][0]

        self.assertEqual(set(provider), {
            "provider_id",
            "name",
            "protocol",
            "is_active",
            "is_archived",
            "priority",
            "backup_provider_id",
            "verified",
        })

    def test_12_write_operations_blocked(self):
        self.authorize()

        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                response = self.client.request(
                    method,
                    "/providers",
                    headers={"Origin": ORIGIN},
                )
                self.assertEqual(response.status_code, 405)

    def test_13_missing_database_not_created(self):
        missing = self.root / "missing.sqlite3"
        result = CatalogService(missing).get_providers()

        self.assertFalse(result["available"])
        self.assertIsNone(result["total"])
        self.assertFalse(missing.exists())

    def test_14_unavailable_catalog_page(self):
        self.authorize()

        self.app.state.catalog = CatalogService(
            self.root / "missing.sqlite3"
        )

        response = self.client.get("/providers")

        self.assertEqual(response.status_code, 503)
        self.assertIn("Каталог недоступен", response.text)

    def test_15_html_escaping(self):
        self.authorize()

        malicious = "<script>alert(1)</script>"

        provider = {
            "provider_id": "test",
            "name": malicious,
            "protocol": "test",
            "is_active": 0,
            "is_archived": 0,
            "priority": 0,
            "backup_provider_id": None,
            "verified": 0,
        }

        with patch.object(
            self.app.state.catalog,
            "get_providers",
            return_value={
                "available": True,
                "providers": [provider],
                "total": 1,
                "active": 0,
                "verified": 0,
                "archived": 0,
            }
        ):
            response = self.client.get("/providers")

        self.assertNotIn(malicious, response.text)
        self.assertIn("&lt;script&gt;", response.text)

    def test_16_database_unchanged(self):
        self.add_provider()
        self.authorize()

        before = self.snapshot()

        for _ in range(3):
            self.assertEqual(
                self.client.get("/providers").status_code,
                200
            )

        self.assertEqual(before, self.snapshot())

    def test_17_financial_limits_unchanged(self):
        self.authorize()

        finance = FinanceController(self.db, 110000)
        before = finance.get_budget()

        self.client.get("/providers")

        after = finance.get_budget()

        self.assertEqual(before, after)
        self.assertEqual(after["limit_kopecks"], 110000)
        self.assertEqual(after["spent_kopecks"], 0)
        self.assertEqual(after["reserved_kopecks"], 0)

    def test_18_paid_requests_disabled(self):
        self.authorize()
        result = self.client.get("/health").json()

        self.assertFalse(result["paid_requests_allowed"])
        self.assertFalse(result["management_enabled"])

    def test_19_security_headers(self):
        self.authorize()
        response = self.client.get("/providers")

        self.assertEqual(
            response.headers["Cache-Control"], "no-store"
        )
        self.assertEqual(
            response.headers["X-Frame-Options"], "DENY"
        )
        self.assertEqual(
            response.headers["X-Content-Type-Options"],
            "nosniff"
        )
        self.assertIn(
            "default-src 'none'",
            response.headers["Content-Security-Policy"]
        )

    def test_20_revoked_session_denied(self):
        token = self.authorize()
        self.auth.logout(token)

        response = self.client.get(
            "/providers", follow_redirects=False
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/login")


if __name__ == "__main__":
    unittest.main()
