
import tempfile
import unittest

from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from panel.auth import OwnerAuth, COOKIE_NAME, PASSWORD_HASHER
from panel.server import create_app
from src.owner_ipc import OwnerService
from panel.catalog import CatalogService
from panel.catalog_management import CatalogManagementService
from src.database import DatabaseManager


ORIGIN = "http://127.0.0.1:8765"
PATH = "/providers/new"


class TestProviderManagement(unittest.TestCase):

    PASSWORD = "Management-test-password-123"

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

        self.catalog = CatalogService(self.db_path)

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
            self.app = create_app(auth=self.auth, owner_transport=OwnerService(self.db_path).handle_packet)

        self.client = TestClient(
            self.app,
            base_url=ORIGIN,
            client=("127.0.0.1", 50000),
        )

        self.addCleanup(self.client.close)

    def authorize(self):
        token, result = self.auth.login(self.PASSWORD)
        self.assertEqual(result, "success")

        self.client.cookies.set(COOKIE_NAME, token)

        self.token = token
        self.csrf = self.auth.get_session(token).csrf_token

    def payload(self, **changes):
        data = {
            "csrf_token": getattr(self, "csrf", ""),
            "provider_id": "test-provider",
            "name": "Test Provider",
            "protocol": "openai_compatible",
            "base_url": "https://example.com/v1",
            "priority": "10",
        }

        data.update(changes)
        return data

    def submit(self, **changes):
        return self.client.post(
            PATH,
            data=self.payload(**changes),
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )

    def snapshot(self):
        connection = self.db.connect()

        try:
            # Nonce claims are durable even when the requested mutation is refused.
            return tuple(line for line in connection.iterdump()
                         if not line.startswith("INSERT INTO \"audit_events\" VALUES('owner-ipc-"))
        finally:
            connection.close()

    def assert_rejected(self, status=400, **changes):
        before = self.snapshot()
        response = self.submit(**changes)

        self.assertEqual(response.status_code, status)
        self.assertEqual(before, self.snapshot())

    # Authentication and CSRF

    def test_01_form_requires_authentication(self):
        response = self.client.get(
            PATH, follow_redirects=False
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["location"], "/login"
        )

    def test_02_unauthorized_creation(self):
        self.assert_rejected(status=403)

    def test_03_authorized_form(self):
        self.authorize()
        response = self.client.get(PATH)

        self.assertEqual(response.status_code, 200)
        self.assertIn(self.csrf, response.text)

    def test_04_invalid_csrf(self):
        self.authorize()
        self.assert_rejected(
            status=403, csrf_token="invalid"
        )

    def test_05_empty_csrf(self):
        self.authorize()
        self.assert_rejected(
            status=403, csrf_token=""
        )

    def test_06_unicode_csrf(self):
        self.authorize()
        self.assert_rejected(
            status=403, csrf_token="\u0410" * 43
        )

    def test_07_revoked_session(self):
        self.authorize()
        self.auth.logout(self.token)
        self.assert_rejected(status=403)

    def test_08_csrf_from_another_session(self):
        self.authorize()

        token, result = self.auth.login(self.PASSWORD)
        self.assertEqual(result, "success")

        other_csrf = self.auth.get_session(token).csrf_token

        self.assert_rejected(
            status=403, csrf_token=other_csrf
        )

    # Creation and audit

    def test_09_create_provider(self):
        self.authorize()
        response = self.submit()

        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["location"], "/providers"
        )

        result = self.catalog.get_providers()
        self.assertEqual(result["total"], 1)

    def test_10_initial_state(self):
        self.authorize()
        self.assertEqual(self.submit().status_code, 303)

        provider = self.catalog.get_providers()["providers"][0]

        self.assertFalse(provider["is_active"])
        self.assertFalse(provider["verified"])
        self.assertFalse(provider["is_archived"])

    def test_11_duplicate_provider(self):
        self.authorize()
        self.assertEqual(self.submit().status_code, 303)

        self.assert_rejected(status=409)

    def test_12_create_builtin(self):
        self.authorize()

        response = self.submit(
            protocol="builtin",
            base_url="",
        )

        self.assertEqual(response.status_code, 303)

    def test_13_create_local_ollama(self):
        self.authorize()

        response = self.submit(
            protocol="ollama",
            base_url="http://127.0.0.1:11434",
            allow_local="1",
        )

        self.assertEqual(response.status_code, 303)

    def test_14_audit_and_revision(self):
        self.authorize()

        connection = self.db.connect()

        try:
            revision_before = connection.execute(
                "SELECT revision FROM catalog_revision WHERE id=1"
            ).fetchone()[0]
        finally:
            connection.close()

        self.assertEqual(self.submit().status_code, 303)

        connection = self.db.connect()

        try:
            revision_after = connection.execute(
                "SELECT revision FROM catalog_revision WHERE id=1"
            ).fetchone()[0]

            event = connection.execute(
                """
                SELECT actor, action, entity_type, result
                FROM audit_events
                WHERE entity_id = ?
                  AND action = 'create'
                  AND entity_type = 'provider'
                """,
                ("test-provider",),
            ).fetchone()

            self.assertEqual(
                revision_after, revision_before + 1
            )

            self.assertIsNotNone(event)

            self.assertEqual(
                tuple(event),
                ("owner", "create", "provider", "success"),
            )

        finally:
            connection.close()

    # Validation

    def test_15_invalid_identifier(self):
        self.authorize()

        for value in ("", "../test", "A B", "a" * 65):
            with self.subTest(value=value):
                self.assert_rejected(provider_id=value)

    def test_16_invalid_name(self):
        self.authorize()

        for value in ("", "   ", "a" * 129, "a\nb"):
            with self.subTest(value=value):
                self.assert_rejected(name=value)

    def test_17_invalid_protocol(self):
        self.authorize()
        self.assert_rejected(protocol="unknown")

    def test_18_invalid_priority(self):
        self.authorize()

        for value in ("-1", "1000001", "1.5", "abc"):
            with self.subTest(value=value):
                self.assert_rejected(priority=value)

    def test_19_insecure_endpoint(self):
        self.authorize()

        self.assert_rejected(
            base_url="http://example.com/v1"
        )

    def test_20_private_endpoint(self):
        self.authorize()

        for value in (
            "https://127.0.0.1/v1",
            "https://192.168.1.1/v1",
            "https://169.254.169.254/v1",
        ):
            with self.subTest(value=value):
                self.assert_rejected(base_url=value)

    def test_21_endpoint_credentials(self):
        self.authorize()

        self.assert_rejected(
            base_url="https://user:password@example.com/v1"
        )

    def test_22_endpoint_query_and_fragment(self):
        self.authorize()

        for value in (
            "https://example.com/v1?key=test",
            "https://example.com/v1#test",
        ):
            with self.subTest(value=value):
                self.assert_rejected(base_url=value)

    def test_23_invalid_local_permission(self):
        self.authorize()

        self.assert_rejected(allow_local="1")
        self.assert_rejected(allow_local="invalid")

        self.assert_rejected(
            protocol="ollama",
            base_url="http://127.0.0.1:11434",
        )

    def test_24_unexpected_fields(self):
        self.authorize()

        for field in (
            "is_active",
            "verified",
            "api_key",
            "paid_requests_allowed",
        ):
            with self.subTest(field=field):
                self.assert_rejected(**{field: "1"})

    # HTTP security

    def test_25_origin_required(self):
        self.authorize()
        before = self.snapshot()

        for headers in (
            {},
            {"Origin": "https://example.com"},
            {"Origin": "null"},
        ):
            with self.subTest(headers=headers):
                response = self.client.post(
                    PATH,
                    data=self.payload(),
                    headers=headers,
                    follow_redirects=False,
                )

                self.assertEqual(response.status_code, 403)

        self.assertEqual(before, self.snapshot())

    def test_26_duplicate_form_fields(self):
        self.authorize()
        before = self.snapshot()

        body = urlencode(self.payload()) + "&name=Duplicate"

        response = self.client.post(
            PATH,
            content=body,
            headers={
                "Origin": ORIGIN,
                "Content-Type":
                    "application/x-www-form-urlencoded",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(before, self.snapshot())

    def test_27_oversized_body(self):
        self.authorize()
        before = self.snapshot()

        response = self.client.post(
            PATH,
            content="a" * 5000,
            headers={
                "Origin": ORIGIN,
                "Content-Type":
                    "application/x-www-form-urlencoded",
            },
        )

        self.assertEqual(response.status_code, 413)
        self.assertEqual(before, self.snapshot())

    def test_28_invalid_content_type(self):
        self.authorize()
        before = self.snapshot()

        response = self.client.post(
            PATH,
            json=self.payload(),
            headers={"Origin": ORIGIN},
        )

        self.assertEqual(response.status_code, 415)
        self.assertEqual(before, self.snapshot())

    # Financial safety and database failure

    def test_29_finance_unchanged(self):
        self.authorize()

        from src.finance import FinanceController

        finance = FinanceController(self.db, 110000)

        before = finance.get_budget()

        self.assertEqual(self.submit().status_code, 303)

        after = finance.get_budget()

        self.assertEqual(before, after)

        health = self.client.get("/health").json()

        self.assertFalse(health["paid_requests_allowed"])

    def test_30_missing_database_fails_closed(self):
        self.authorize()

        missing = self.root / "missing.sqlite3"

        self.app.state.catalog_management = (
            CatalogManagementService(missing)
        )

        response = self.submit()

        self.assertEqual(response.status_code, 503)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
