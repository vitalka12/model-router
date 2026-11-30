
"""Provider editing and security tests."""

import tempfile
import unittest

from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient

from panel.auth import OwnerAuth, COOKIE_NAME, PASSWORD_HASHER
from panel.server import create_app
from src.owner_ipc import OwnerService
from panel.catalog_management import (
    CatalogManagementService,
    CatalogStaleError,
)
from panel.catalog_forms import parse_money_kopecks
from panel.catalog_management import CatalogValidationError
from src.database import DatabaseManager
from src.finance import FinanceController


ORIGIN = "http://127.0.0.1:8765"
PATH = "/providers/edit"
PROVIDER_ID = "test-provider"


class TestProviderEdit(unittest.TestCase):

    PASSWORD = "Provider-edit-test-password-123"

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

        self.service = CatalogManagementService(self.db_path)

        self.service.create_provider(
            PROVIDER_ID,
            "Test Provider",
            "openai_compatible",
            "https://example.com/v1",
        )

        self.original = self.service.get_provider_for_edit(
            PROVIDER_ID
        )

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
            "provider_id": PROVIDER_ID,
            "name": "Updated Provider",
            "protocol": "openai_compatible",
            "base_url": "https://example.com/v1",
            "priority": "50",
            "timeout_seconds": "90",
            "daily_limit_rub": "500.00",
            "individual_limit_rub": "50.00",
            "catalog_revision": str(
                self.original["catalog_revision"]
            ),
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

    def current(self):
        return self.service.get_provider_for_edit(
            PROVIDER_ID
        )

    def insert_test_key(self):
        with self.db.transaction() as connection:
            connection.execute(
                """
                INSERT INTO provider_api_keys
                    (provider_id, encrypted_key_reference)
                VALUES (?, ?)
                """,
                (PROVIDER_ID, "a" * 32),
            )

    # Authentication

    def test_01_get_requires_auth(self):
        response = self.client.get(
            PATH,
            params={"provider_id": PROVIDER_ID},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["location"], "/login"
        )

    def test_02_post_requires_auth(self):
        self.assert_rejected(status=403)

    def test_03_authorized_form(self):
        self.authorize()

        response = self.client.get(
            PATH,
            params={"provider_id": PROVIDER_ID},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("Test Provider", response.text)
        self.assertIn(self.csrf, response.text)
        self.assertIn("catalog_revision", response.text)

    def test_04_invalid_csrf(self):
        self.authorize()
        self.assert_rejected(
            status=403, csrf_token="invalid"
        )

    def test_05_unicode_csrf(self):
        self.authorize()
        self.assert_rejected(
            status=403, csrf_token="\u0410" * 43
        )

    def test_06_revoked_session(self):
        self.authorize()
        self.auth.logout(self.token)
        self.assert_rejected(status=403)

    def test_07_missing_provider(self):
        self.authorize()

        response = self.client.get(
            PATH,
            params={"provider_id": "missing"},
        )

        self.assertEqual(response.status_code, 404)

        self.assert_rejected(
            status=404, provider_id="missing"
        )

    def test_08_duplicate_query_identifier(self):
        self.authorize()

        response = self.client.get(
            PATH + "?provider_id=a&provider_id=b"
        )

        self.assertEqual(response.status_code, 400)

    # Successful updates

    def test_09_update_provider(self):
        self.authorize()

        response = self.submit()

        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["location"], "/providers"
        )

        provider = self.current()

        self.assertEqual(
            provider["name"], "Updated Provider"
        )
        self.assertEqual(provider["priority"], 50)
        self.assertEqual(provider["timeout_seconds"], 90)
        self.assertEqual(
            provider["daily_limit_kopecks"], 50000
        )
        self.assertEqual(
            provider["individual_limit_kopecks"], 5000
        )

    def test_10_active_state_preserved(self):
        self.authorize()

        with self.db.transaction() as connection:
            connection.execute(
                """
                UPDATE providers
                SET is_active=1, verified=1
                WHERE provider_id=?
                """,
                (PROVIDER_ID,),
            )

        self.assertEqual(self.submit().status_code, 303)

        provider = self.current()

        self.assertTrue(provider["is_active"])
        self.assertFalse(provider["verified"])

    def test_11_revision_incremented(self):
        self.authorize()

        self.assertEqual(self.submit().status_code, 303)

        self.assertEqual(
            self.current()["catalog_revision"],
            self.original["catalog_revision"] + 1,
        )

    def test_12_audit_event(self):
        self.authorize()

        self.assertEqual(self.submit().status_code, 303)

        connection = self.db.connect()

        try:
            event = connection.execute(
                """
                SELECT actor, action, entity_type, result
                FROM audit_events
                WHERE entity_id=?
                  AND action='update'
                  AND entity_type='provider'
                """,
                (PROVIDER_ID,),
            ).fetchone()

            self.assertIsNotNone(event)

            self.assertEqual(
                tuple(event),
                ("owner", "update", "provider", "success"),
            )

        finally:
            connection.close()

    # Revision conflicts

    def test_13_stale_revision(self):
        self.authorize()

        self.assertEqual(self.submit().status_code, 303)

        self.assert_rejected(
            status=409, name="Stale Update"
        )

    def test_14_concurrent_updates(self):
        revision = self.original["catalog_revision"]
        barrier = Barrier(2)

        def update(name):
            service = CatalogManagementService(self.db_path)

            barrier.wait(timeout=10)

            try:
                service.update_provider(
                    PROVIDER_ID,
                    name=name,
                    protocol="openai_compatible",
                    base_url="https://example.com/v1",
                    expected_revision=revision,
                )

                return "success"

            except CatalogStaleError:
                return "stale"

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(
                executor.map(update, ("First", "Second"))
            )

        self.assertCountEqual(
            results, ["success", "stale"]
        )

        self.assertEqual(
            self.current()["catalog_revision"],
            revision + 1,
        )

    # API key binding

    def test_15_endpoint_change_with_key(self):
        self.authorize()
        self.insert_test_key()

        self.assert_rejected(
            status=409,
            base_url="https://example.org/v1",
        )

    def test_16_protocol_change_with_key(self):
        self.authorize()
        self.insert_test_key()

        self.assert_rejected(
            status=409,
            protocol="anthropic_messages",
        )

    def test_17_name_change_with_key(self):
        self.authorize()
        self.insert_test_key()

        self.assertEqual(self.submit().status_code, 303)
        self.assertTrue(self.current()["has_api_key"])

    def test_18_key_reference_not_exposed(self):
        self.authorize()
        self.insert_test_key()

        response = self.client.get(
            PATH,
            params={"provider_id": PROVIDER_ID},
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("a" * 32, response.text)

    # Validation

    def test_19_invalid_timeout(self):
        self.authorize()

        for value in ("0", "601", "-1", "1.5", "abc"):
            with self.subTest(value=value):
                self.assert_rejected(
                    timeout_seconds=value
                )

    def test_20_invalid_money(self):
        self.authorize()

        for value in (
            "-1", "1.001", "1e3",
            "NaN", "Infinity", "", "abc",
            "99999999999999999.99",
        ):
            with self.subTest(value=value):
                self.assert_rejected(
                    daily_limit_rub=value
                )

    def test_21_request_limit_exceeds_daily(self):
        self.authorize()

        self.assert_rejected(
            daily_limit_rub="10",
            individual_limit_rub="20",
        )

    def test_22_exact_money_conversion(self):
        for value, expected in (
            ("0", 0),
            ("0.01", 1),
            ("0,10", 10),
            ("1.2", 120),
            ("500.99", 50099),
            ("92233720368547758.07", 2**63 - 1),
        ):
            with self.subTest(value=value):
                self.assertEqual(
                    parse_money_kopecks(value),
                    expected,
                )

        with self.assertRaises(CatalogValidationError):
            parse_money_kopecks(
                "92233720368547758.08"
            )

    def test_23_invalid_revision(self):
        self.authorize()

        for value in (
            "-1", "abc", "1.5",
            "9223372036854775808",
        ):
            with self.subTest(value=value):
                self.assert_rejected(
                    catalog_revision=value
                )

    def test_24_unexpected_fields(self):
        self.authorize()

        for field in (
            "api_key",
            "is_active",
            "verified",
            "is_archived",
            "paid_requests_allowed",
        ):
            with self.subTest(field=field):
                self.assert_rejected(**{field: "1"})

    def test_25_invalid_endpoint(self):
        self.authorize()

        for value in (
            "http://example.com/v1",
            "https://127.0.0.1/v1",
            "https://192.168.1.1/v1",
            "https://example.com/v1?key=test",
        ):
            with self.subTest(value=value):
                self.assert_rejected(base_url=value)

    def test_26_invalid_protocol(self):
        self.authorize()
        self.assert_rejected(protocol="unknown")

    def test_27_invalid_priority(self):
        self.authorize()

        for value in ("-1", "1000001", "abc"):
            with self.subTest(value=value):
                self.assert_rejected(priority=value)

    # HTTP security

    def test_28_origin_required(self):
        self.authorize()
        before = self.snapshot()

        for headers in (
            {},
            {"Origin": "https://example.com"},
            {"Origin": "null"},
        ):
            response = self.client.post(
                PATH,
                data=self.payload(),
                headers=headers,
            )

            self.assertEqual(response.status_code, 403)

        self.assertEqual(before, self.snapshot())

    def test_29_duplicate_form_fields(self):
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

    def test_30_oversized_body(self):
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

    def test_31_invalid_content_type(self):
        self.authorize()
        before = self.snapshot()

        response = self.client.post(
            PATH,
            json=self.payload(),
            headers={"Origin": ORIGIN},
        )

        self.assertEqual(response.status_code, 415)
        self.assertEqual(before, self.snapshot())

    # Archived providers

    def test_32_archived_provider(self):
        self.authorize()

        with self.db.transaction() as connection:
            connection.execute(
                """
                UPDATE providers
                SET is_archived=1, is_active=0
                WHERE provider_id=?
                """,
                (PROVIDER_ID,),
            )

        response = self.client.get(
            PATH,
            params={"provider_id": PROVIDER_ID},
        )

        self.assertEqual(response.status_code, 409)

        before = self.snapshot()
        response = self.submit()

        self.assertIn(response.status_code, (404, 409))
        self.assertEqual(before, self.snapshot())

    # Financial safety

    def test_33_finance_unchanged(self):
        self.authorize()

        finance = FinanceController(self.db, 110000)

        before = finance.get_budget()

        self.assertEqual(self.submit().status_code, 303)

        self.assertEqual(before, finance.get_budget())

        health = self.client.get("/health").json()

        self.assertFalse(
            health["paid_requests_allowed"]
        )

    def test_34_missing_database_fails_closed(self):
        self.authorize()

        missing = self.root / "missing.sqlite3"

        self.app.state.catalog_management = (
            CatalogManagementService(missing)
        )

        response = self.submit()

        self.assertEqual(response.status_code, 503)
        self.assertFalse(missing.exists())

    # Catalog interface

    def test_35_edit_link_visible(self):
        self.authorize()

        response = self.client.get("/providers")

        self.assertEqual(response.status_code, 200)

        self.assertIn(
            "/providers/edit?provider_id=test-provider",
            response.text,
        )

    def test_36_archived_edit_link_hidden(self):
        self.authorize()

        with self.db.transaction() as connection:
            connection.execute(
                """
                UPDATE providers
                SET is_archived=1, is_active=0
                WHERE provider_id=?
                """,
                (PROVIDER_ID,),
            )

        response = self.client.get("/providers")

        self.assertEqual(response.status_code, 200)

        self.assertNotIn(
            "/providers/edit?provider_id=test-provider",
            response.text,
        )


    # Advanced security and transaction tests

    def test_37_linked_models_verification_reset(self):
        from src.provider_catalog import ProviderCatalog

        self.authorize()

        catalog = ProviderCatalog(self.db)

        catalog.add_provider(
            "other-provider",
            "Other Provider",
            "builtin",
        )

        for model_id, provider_id in (
            ("model-one", PROVIDER_ID),
            ("model-two", PROVIDER_ID),
            ("other-model", "other-provider"),
        ):
            catalog.add_model(
                model_id,
                provider_id,
                model_id,
                model_id,
                "L1",
                context_window_tokens=8192,
                max_output_tokens=1024,
            )

        with self.db.transaction() as connection:
            connection.execute(
                """
                UPDATE model_registry
                SET verified=1, is_active=1
                """
            )

        revision = self.current()["catalog_revision"]

        response = self.submit(
            catalog_revision=str(revision)
        )

        self.assertEqual(response.status_code, 303)

        models = {
            model["model_id"]: model
            for model in catalog.list_models()
        }

        self.assertFalse(models["model-one"]["verified"])
        self.assertFalse(models["model-two"]["verified"])
        self.assertTrue(models["other-model"]["verified"])

        for model in models.values():
            self.assertTrue(model["is_active"])

    def test_38_audit_failure_rolls_back_transaction(self):
        self.authorize()

        with self.db.transaction() as connection:
            connection.execute(
                """
                CREATE TRIGGER test_audit_failure
                BEFORE INSERT ON audit_events
                WHEN NEW.action = 'update'
                BEGIN
                    SELECT RAISE(
                        ABORT,
                        'Simulated audit failure'
                    );
                END
                """
            )

        before = self.snapshot()

        response = self.submit()

        self.assertEqual(response.status_code, 409)
        self.assertEqual(before, self.snapshot())

        provider = self.current()

        self.assertEqual(
            provider["name"], "Test Provider"
        )

        self.assertEqual(
            provider["catalog_revision"],
            self.original["catalog_revision"],
        )

    def test_39_actual_stream_size_limit(self):
        import asyncio
        from panel.catalog_forms import (
            read_provider_edit_form,
            FormSizeError,
        )

        class OversizedRequest:
            async def stream(self):
                yield b"a" * 2048
                yield b"b" * 2048
                yield b"c"

        with self.assertRaises(FormSizeError):
            asyncio.run(
                read_provider_edit_form(
                    OversizedRequest()
                )
            )

    
    def test_40_no_network_during_update(self):
        self.authorize()

        with self.client:
            with patch(
                "socket.socket.connect",
                side_effect=AssertionError(
                    "Unexpected network connection"
                ),
            ) as connect, patch(
                "socket.getaddrinfo",
                side_effect=AssertionError(
                    "Unexpected DNS lookup"
                ),
            ) as dns:

                response = self.submit(
                    base_url="https://example.org/v2"
                )

                self.assertEqual(response.status_code, 303)

                connect.assert_not_called()
                dns.assert_not_called()

        self.assertEqual(
            self.current()["base_url"],
            "https://example.org/v2",
        )


    def test_41_malformed_form_encoding(self):
        self.authorize()
        before = self.snapshot()

        body = urlencode(self.payload())
        body = body.replace(
            "Updated+Provider",
            "%ZZ",
        )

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

    def test_42_missing_required_field(self):
        self.authorize()
        before = self.snapshot()

        payload = self.payload()
        del payload["catalog_revision"]

        response = self.client.post(
            PATH,
            data=payload,
            headers={"Origin": ORIGIN},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(before, self.snapshot())

    def test_43_local_ollama_configuration(self):
        self.authorize()

        response = self.submit(
            protocol="ollama",
            base_url="http://127.0.0.1:11434",
            allow_local="1",
        )

        self.assertEqual(response.status_code, 303)

        provider = self.current()

        self.assertEqual(provider["protocol"], "ollama")
        self.assertEqual(
            provider["base_url"],
            "http://127.0.0.1:11434",
        )

        response = self.client.get(
            PATH,
            params={"provider_id": PROVIDER_ID},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("checked", response.text)

    def test_44_html_escaping(self):
        self.authorize()

        name = '<script>alert("test")</script>'

        response = self.submit(name=name)

        self.assertEqual(response.status_code, 303)

        response = self.client.get(
            PATH,
            params={"provider_id": PROVIDER_ID},
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(name, response.text)
        self.assertIn(
            "&lt;script&gt;",
            response.text,
        )

    # Notification and form recovery tests

    def test_45_success_notification(self):
        self.authorize()

        response = self.submit()

        self.assertEqual(response.status_code, 303)

        page = self.client.get("/providers")

        self.assertEqual(page.status_code, 200)
        self.assertIn('class="form-success"', page.text)
        self.assertIn('role="status"', page.text)

    def test_46_notification_consumed_once(self):
        self.authorize()

        self.assertEqual(self.submit().status_code, 303)

        first = self.client.get("/providers")
        second = self.client.get("/providers")

        self.assertIn('class="form-success"', first.text)
        self.assertNotIn('class="form-success"', second.text)

    def test_47_notification_session_isolation(self):
        self.authorize()

        self.assertEqual(self.submit().status_code, 303)

        other_token, result = self.auth.login(self.PASSWORD)
        self.assertEqual(result, "success")

        self.assertEqual(
            self.auth.consume_flash(other_token), ""
        )

        self.assertEqual(
            self.auth.consume_flash(self.token),
            "provider_updated",
        )

    def test_48_logout_removes_notification(self):
        self.authorize()

        self.assertEqual(self.submit().status_code, 303)

        self.auth.logout(self.token)

        self.assertEqual(
            self.auth.consume_flash(self.token), ""
        )

    def test_49_failed_update_has_no_success(self):
        self.authorize()

        before = self.snapshot()

        response = self.submit(
            daily_limit_rub="10",
            individual_limit_rub="20",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(before, self.snapshot())

        page = self.client.get("/providers")

        self.assertNotIn(
            'class="form-success"', page.text
        )

    def test_50_validation_error_inside_form(self):
        self.authorize()

        response = self.submit(
            daily_limit_rub="10",
            individual_limit_rub="20",
        )

        self.assertEqual(response.status_code, 400)

        self.assertIn(
            'class="form-error"', response.text
        )

        self.assertIn(
            'action="/providers/edit"', response.text
        )

        self.assertIn(
            'href="/static/css/main.css"', response.text
        )

    def test_51_form_values_preserved(self):
        self.authorize()

        response = self.submit(
            name="Preserved Provider",
            priority="123",
            timeout_seconds="91",
            daily_limit_rub="100.50",
            individual_limit_rub="200.75",
        )

        self.assertEqual(response.status_code, 400)

        for value in (
            "Preserved Provider",
            "123",
            "91",
            "100.50",
            "200.75",
        ):
            self.assertIn(
                f'value="{value}"',
                response.text,
            )

    def test_52_unvalidated_url_not_reflected(self):
        self.authorize()

        marker = "SENSITIVE_TEST_MARKER_123"

        response = self.submit(
            base_url=(
                "https://example.com/v1?token="
                + marker
            )
        )

        self.assertEqual(response.status_code, 400)
        self.assertNotIn(marker, response.text)

    def test_53_stale_form_requires_reload(self):
        import re

        self.authorize()

        self.assertEqual(self.submit().status_code, 303)

        self.client.get("/providers")

        response = self.submit(
            name="Outdated Configuration"
        )

        self.assertEqual(response.status_code, 409)

        self.assertIn(
            'class="form-error"', response.text
        )

        self.assertRegex(
            response.text,
            re.compile(
                r'<button\b[^>]*type="submit"'
                r'[^>]*\bdisabled\b[^>]*>'
            ),
        )

        self.assertIn(
            "/providers/edit?provider_id=test-provider",
            response.text,
        )

        self.assertEqual(
            self.current()["name"],
            "Updated Provider",
        )

    def test_54_stale_revision_not_replaced(self):
        import re

        self.authorize()

        self.assertEqual(self.submit().status_code, 303)

        response = self.submit()

        self.assertEqual(response.status_code, 409)

        revision = self.original["catalog_revision"]

        self.assertRegex(
            response.text,
            re.compile(
                r'name="catalog_revision"\s+'
                r'value="' + str(revision) + r'"'
            ),
        )

    def test_55_invalid_csrf_no_notification(self):
        self.authorize()

        response = self.submit(csrf_token="invalid")

        self.assertEqual(response.status_code, 403)

        self.assertNotIn(
            'class="form-success"', response.text
        )

        self.assertEqual(
            self.auth.consume_flash(self.token), ""
        )

    def test_56_notification_cannot_be_set_by_url(self):
        self.authorize()

        response = self.client.get(
            "/providers?flash_message=provider_updated"
        )

        self.assertEqual(response.status_code, 200)

        self.assertNotIn(
            'class="form-success"', response.text
        )

    def test_57_unknown_notification_rejected(self):
        self.authorize()

        self.assertFalse(
            self.auth.set_flash(
                self.token,
                "unapproved_message",
            )
        )

        self.assertEqual(
            self.auth.consume_flash(self.token), ""
        )

    def test_58_notification_finance_unchanged(self):
        self.authorize()

        finance = FinanceController(self.db, 110000)

        before = finance.get_budget()

        self.assertEqual(self.submit().status_code, 303)

        self.client.get("/providers")
        self.client.get("/providers")

        self.assertEqual(
            before, finance.get_budget()
        )

    def test_59_error_form_html_escaping(self):
        self.authorize()

        marker = '<script>alert("error")</script>'

        response = self.submit(
            name=marker,
            daily_limit_rub="-1",
        )

        self.assertEqual(response.status_code, 400)

        self.assertNotIn(marker, response.text)

        self.assertIn(
            "&lt;script&gt;",
            response.text,
        )

    def test_60_concurrent_notification_consumption(self):
        self.authorize()

        self.assertTrue(
            self.auth.set_flash(
                self.token,
                "provider_updated",
            )
        )

        barrier = Barrier(2)

        def consume():
            barrier.wait(timeout=10)
            return self.auth.consume_flash(self.token)

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(consume)
            second = executor.submit(consume)

            results = [
                first.result(timeout=10),
                second.result(timeout=10),
            ]

        self.assertCountEqual(
            results,
            ["provider_updated", ""],
        )


if __name__ == "__main__":
    unittest.main()
