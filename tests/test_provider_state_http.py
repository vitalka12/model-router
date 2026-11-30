
"""Provider state HTTP and security tests."""

import tempfile
import unittest

from pathlib import Path
from contextlib import closing
from unittest.mock import patch
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from panel.auth import (
    OwnerAuth,
    COOKIE_NAME,
    PASSWORD_HASHER,
)
from panel.server import create_app
from src.owner_ipc import OwnerService
from panel.catalog_management import CatalogManagementService
from src.database import DatabaseManager
from src.provider_catalog import ProviderCatalog
from src.finance import FinanceController


ORIGIN = "http://127.0.0.1:8765"
PATH = "/providers/state"
PROVIDER_ID = "test-provider"


class TestProviderStateHTTP(unittest.TestCase):

    PASSWORD = "Provider-state-test-password-123"

    @classmethod
    def setUpClass(cls):
        cls.password_hash = PASSWORD_HASHER.hash(
            cls.PASSWORD
        )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

        self.root = Path(self.temp.name)
        self.db_path = self.root / "router.sqlite3"

        self.db = DatabaseManager(str(self.db_path))
        self.db.initialize(110000)

        self.catalog = ProviderCatalog(self.db)
        self.service = CatalogManagementService(
            self.db_path
        )

        self.service.create_provider(
            PROVIDER_ID,
            "Test Provider",
            "openai_compatible",
            "https://example.com/v1",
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

        self.token = token
        self.csrf = self.auth.get_session(
            token
        ).csrf_token

        self.client.cookies.set(COOKIE_NAME, token)

    def current(self):
        return self.service.get_provider_for_transition(
            PROVIDER_ID
        )

    def snapshot(self):
        with closing(self.db.connect()) as c:
            # Nonce claims are durable even when the requested mutation is refused.
            return tuple(line for line in c.iterdump()
                         if not line.startswith("INSERT INTO \"audit_events\" VALUES('owner-ipc-"))

    def payload(self, action="verify", **changes):
        data = {
            "csrf_token": getattr(self, "csrf", ""),
            "provider_id": PROVIDER_ID,
            "action": action,
            "catalog_revision": str(
                self.current()["catalog_revision"]
            ),
        }

        data.update(changes)
        return data

    def submit(self, action="verify", **changes):
        return self.client.post(
            PATH,
            data=self.payload(action, **changes),
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )

    def page(self, action="verify", **changes):
        params = {
            "provider_id": PROVIDER_ID,
            "action": action,
        }

        params.update(changes)

        return self.client.get(
            PATH,
            params=params,
            follow_redirects=False,
        )

    def rejected(self, status, action="verify", **changes):
        before = self.snapshot()
        response = self.submit(action, **changes)

        self.assertEqual(response.status_code, status)
        self.assertEqual(before, self.snapshot())

    def apply(self, action):
        response = self.submit(action)

        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["location"],
            "/providers",
        )

        return self.current()

    def activate(self):
        self.apply("verify")
        return self.apply("activate")

    def assert_flash(self, action, message):
        self.apply(action)

        response = self.client.get("/providers")

        self.assertEqual(response.status_code, 200)
        self.assertIn(message, response.text)
        self.assertIn('role="status"', response.text)

        response = self.client.get("/providers")

        self.assertNotIn(message, response.text)

    # 01-06: Authentication

    def test_emergency_resume_http_reauth_and_one_shot(self):
        from src.shutdown import EmergencyShutdown

        self.authorize()
        shutdown = EmergencyShutdown(self.db)
        shutdown.trigger()
        path = "/activity/security/resume"
        headers = {"Origin": ORIGIN}

        def confirmation():
            page = self.client.get("/activity/security")
            import re
            challenge = re.search(r'name="confirmation" value="([^"]+)"', page.text).group(1)
            return {
                "csrf_token": self.csrf, "confirmation": challenge,
                "state_revision": str(shutdown.state()[1]),
                "password": self.PASSWORD, "confirmed": "1",
            }

        def submit(data):
            return self.client.post(path, data=data, headers=headers, follow_redirects=False).status_code

        one = confirmation()
        self.assertEqual(submit({**one, "csrf_token": "wrong"}), 403)
        self.assertEqual(submit({**one, "password": "wrong"}), 403)
        self.assertEqual(submit(one), 403)
        self.assertTrue(shutdown.is_stopped())
        two = confirmation()
        self.assertEqual(submit({**two, "state_revision": "999999"}), 403)
        self.assertEqual(submit(two), 303)
        self.assertEqual(submit(two), 403)
        self.assertFalse(shutdown.is_stopped())

    def test_owner_approval_http_does_not_reserve_or_connect(self):
        from src.approval import ApprovalGateway

        self.authorize()
        self.catalog.set_verified("provider", PROVIDER_ID, True)
        self.catalog.set_provider_state(PROVIDER_ID, active=True)
        self.catalog.add_model("approval-model", PROVIDER_ID, "Model", "api", "L1")
        self.catalog.set_verified("model", "approval-model", True)
        self.catalog.set_model_state("approval-model", active=True)
        with self.db.transaction() as connection:
            connection.execute(
                "INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) VALUES ('approval-task','fixture',?)",
                (self.db._moscow_date_from_utc(self.db._now_utc()),),
            )
            connection.execute(
                "INSERT INTO task_attempts(attempt_id,task_id,model_id,provider_id) VALUES ('approval-attempt','approval-task','approval-model',?)",
                (PROVIDER_ID,),
            )
        finance = FinanceController(self.db, 110000)
        finance.set_paid_requests(True, 0)
        gateway = ApprovalGateway(self.db, finance)
        approval_id = gateway.create(
            task_id="approval-task", attempt_id="approval-attempt", provider_id=PROVIDER_ID,
            model_id="approval-model", request_bytes=b"synthetic payload", max_cost_kopecks=125,
        )
        self.assertEqual(gateway.submit(approval_id), "pending")
        page = self.client.get("/activity/approvals/detail", params={"approval_id": approval_id})
        self.assertEqual(page.status_code, 200)
        self.assertIn("approval-model", page.text)
        self.assertIn("1,25", page.text)
        self.assertNotIn("synthetic payload", page.text)
        path = "/activity/approvals/decision"
        data = {"csrf_token": self.csrf, "approval_id": approval_id, "decision": "approved", "confirmed": "1"}
        headers = {"Origin": ORIGIN}
        with self.client, patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS")) as dns, patch(
            "socket.socket.connect", side_effect=AssertionError("unexpected connection")
        ) as connect:
            self.assertEqual(self.client.post(path, data={**data, "csrf_token": "wrong"}, headers=headers).status_code, 403)
            self.assertEqual(self.client.post(path, data=data, headers=headers, follow_redirects=False).status_code, 303)
            self.assertEqual(self.client.post(path, data=data, headers=headers, follow_redirects=False).status_code, 409)
            dns.assert_not_called()
            connect.assert_not_called()
        self.assertEqual(gateway.get_approval_status(approval_id)["status"], "approved")
        self.assertEqual(finance.get_budget()["reserved_kopecks"], 0)

    def test_activity_sections_and_emergency_stop(self):
        for section in ("tasks", "errors", "finance", "statistics", "settings", "security", "approvals"):
            self.assertEqual(self.client.get(f"/activity/{section}", follow_redirects=False).status_code, 303)
        self.authorize()
        before = self.snapshot()
        for section in ("tasks", "errors", "finance", "statistics", "settings", "security", "approvals"):
            with self.subTest(section=section):
                response = self.client.get(f"/activity/{section}")
                self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.snapshot(), before)

        stop = "/activity/security/stop"
        data = {"csrf_token": self.csrf, "confirmed": "1", "state_revision": "0"}
        headers = {"Origin": ORIGIN}
        self.assertEqual(self.client.post(stop, data={**data, "csrf_token": "wrong"}, headers=headers).status_code, 403)
        self.assertEqual(self.client.post(stop, data=data, headers=headers, follow_redirects=False).status_code, 303)
        stopped = self.snapshot()
        self.assertEqual(self.client.post(stop, data=data, headers=headers, follow_redirects=False).status_code, 409)
        self.assertEqual(self.snapshot(), stopped)

        from src.shutdown import EmergencyShutdown
        from router_mcp.routing_tools import register_routing_tools

        class Registry:
            def __init__(self):
                self.tools = {}

            def tool(self):
                def register(function):
                    self.tools[function.__name__] = function
                    return function
                return register

        self.assertTrue(EmergencyShutdown(DatabaseManager(str(self.db_path))).is_stopped())
        registry = Registry()
        register_routing_tools(registry, None, FinanceController(self.db, 110000))
        result = registry.tools["route_task"]("after-stop", "Summarize", 10, 10)
        self.assertEqual(result["reason"], "emergency_stop")
        self.assertTrue(result["routing_blocked"])
        self.assertFalse(result["paid_requests_allowed"])
        self.assertEqual(self.snapshot(), stopped)

    def test_key_metadata_http_does_not_accept_or_disclose_secret(self):
        from src.secret_store import SecretStore

        self.authorize()
        path = "/providers/key"
        self.assertIn("Ключ не зарегистрирован",
                      self.client.get(path, params={"provider_id": PROVIDER_ID}).text)
        fixture = "synthetic-dpapi-fixture"
        store = SecretStore(db=self.db, directory=self.root / "vault")
        reference = store.save_secret(PROVIDER_ID, fixture)
        page = self.client.get(path, params={"provider_id": PROVIDER_ID})
        self.assertEqual(page.status_code, 200)
        self.assertIn("Ключ зарегистрирован", page.text)
        self.assertNotIn(reference, page.text)
        self.assertNotIn(fixture, page.text)
        response = self.client.post(path, data={"secret": fixture}, headers={"Origin": ORIGIN})
        self.assertIn(response.status_code, {400, 403})
        self.assertNotIn(fixture, response.text)
        self.assertEqual(store.get_secret(PROVIDER_ID), fixture)

    def test_daily_limit_http_uses_owner_channel_and_requires_csrf(self):
        self.authorize()
        finance = FinanceController(self.db, 110000)
        day = finance.get_budget()["financial_date_msk"]
        data = {"csrf_token": self.csrf, "financial_date": day, "expected_limit": "110000",
                "new_limit": "90000", "confirmed": "1"}
        path = "/activity/settings/limit"
        headers = {"Origin": ORIGIN}
        wrong = self.client.post(path, data={**data, "csrf_token": "wrong"}, headers=headers)
        self.assertEqual(wrong.status_code, 403)
        self.assertEqual(self.client.post(path, data=data, headers=headers, follow_redirects=False).status_code, 303)
        self.assertEqual(self.client.post(path, data=data, headers=headers, follow_redirects=False).status_code, 409)
        self.assertEqual(finance.get_budget()["limit_kopecks"], 90000)

    def test_model_tariff_http(self):
        self.authorize()
        self.catalog.add_model("test-model", PROVIDER_ID, "Test Model", "model-api", "L1")
        path = "/models/tariff"
        self.assertEqual(self.client.get(path, params={"model_id": "test-model"}).status_code, 200)
        data = {
            "csrf_token": self.csrf, "model_id": "test-model",
            "catalog_revision": str(self.current()["catalog_revision"]),
            "input": "100", "output": "0", "cache_read": "0", "cache_write": "0",
            "reasoning": "0", "multiplier": "1.5",
        }
        headers = {"Origin": ORIGIN}
        self.assertEqual(self.client.post(path, data=data, headers=headers, follow_redirects=False).status_code, 303)
        self.assertEqual(self.client.post(path, data=data, headers=headers, follow_redirects=False).status_code, 409)
        self.assertEqual(self.catalog.estimate("test-model", [1000, 0, 0, 0, 0])["max_cost_kopecks"], 150)

    def test_model_configuration_http(self):
        self.authorize()
        path = "/models/configuration"
        self.assertEqual(self.client.get(path).status_code, 200)
        data = {
            "csrf_token": self.csrf, "model_id": "test-model", "provider_id": PROVIDER_ID,
            "name": "Test Model", "api_model_id": "some/model", "complexity_level": "L2",
            "context_window_tokens": "1000", "max_output_tokens": "200",
            "capabilities": "text", "priority": "3",
            "catalog_revision": str(self.current()["catalog_revision"]),
        }

        def save():
            return self.client.post(path, data=data, headers={"Origin": ORIGIN}, follow_redirects=False)

        with self.client, patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS")) as dns, patch(
            "socket.socket.connect", side_effect=AssertionError("unexpected network connection")
        ) as connect:
            self.assertEqual(save().status_code, 303)
            dns.assert_not_called()
            connect.assert_not_called()
        self.assertEqual(save().status_code, 409)
        revision = str(self.current()["catalog_revision"])
        for overrides, expected in (
            ({"model_id": "../invalid"}, 400),
            ({"csrf_token": "wrong"}, 403),
            ({"provider_id": "wrong-provider"}, 404),
            ({"extra": "forged"}, 400),
            ({}, 409),
        ):
            response = self.client.post(
                path, data={**data, "catalog_revision": revision, **overrides},
                headers={"Origin": ORIGIN}, follow_redirects=False,
            )
            self.assertEqual(response.status_code, expected)
        self.assertEqual(str(self.current()["catalog_revision"]), revision)
        self.catalog.transition_model_state("test-model", action="verify", expected_revision=int(revision))
        page = self.client.get(path, params={"model_id": "test-model"})
        self.assertEqual(page.status_code, 200)
        self.assertIn("some/model", page.text)
        data.update(provider_id="", name="Renamed", catalog_revision=str(self.current()["catalog_revision"]))
        self.assertEqual(save().status_code, 303)
        model = self.catalog.model_configuration("test-model")
        self.assertEqual((model["name"], model["capabilities"], model["priority"]), ("Renamed", ["text"], 3))
        self.assertFalse(self.catalog.model_state_snapshot("test-model")["verified"])

    def test_model_state_http(self):
        self.authorize()
        self.catalog.add_model("test-model", PROVIDER_ID, "Test Model", "model-api", "L1")
        path = "/models/state"
        page = self.client.get(path, params={"model_id": "test-model"})
        self.assertEqual(page.status_code, 200)
        self.assertIn('value="verify"', page.text)
        model, actions = self.service.get_model_state("test-model")
        self.assertEqual(actions, ["verify", "archive"])
        data = {
            "csrf_token": self.csrf,
            "model_id": "test-model",
            "action": "verify",
            "catalog_revision": str(model["catalog_revision"]),
            "confirmed": "1",
        }
        for origin, status in (("https://example.com", 403), (ORIGIN, 303), (ORIGIN, 409)):
            response = self.client.post(path, data=data, headers={"Origin": origin}, follow_redirects=False)
            self.assertEqual(response.status_code, status)
        model, actions = self.service.get_model_state("test-model")
        self.assertTrue(model["verified"])
        self.assertIn("activate", actions)

    def test_backup_http_lifecycle(self):
        path = "/providers/backup"
        self.assertEqual(self.client.get(path, follow_redirects=False).status_code, 303)
        self.authorize()
        self.catalog.add_provider("other", "Other", "builtin")
        view = self.service.get_provider_backup(PROVIDER_ID)
        self.assertEqual([item["provider_id"] for item in view["choices"]], ["other"])
        page = self.client.get(path, params={"provider_id": PROVIDER_ID})
        self.assertEqual(page.status_code, 200)
        self.assertIn("Other", page.text)
        data = {
            "csrf_token": self.csrf,
            "provider_id": PROVIDER_ID,
            "backup_id": "other",
            "catalog_revision": str(view["catalog_revision"]),
            "confirmed": "1",
        }

        def submit(payload, headers):
            return self.client.post(path, data=payload, headers=headers, follow_redirects=False)

        headers = {"Origin": ORIGIN}
        self.assertEqual(submit(data, {}).status_code, 403)
        self.assertEqual(submit(data, {**headers, "Host": "invalid"}).status_code, 403)
        self.assertEqual(submit({**data, "csrf_token": "invalid"}, headers).status_code, 403)
        self.assertEqual(submit({**data, "confirmed": "0"}, headers).status_code, 400)
        self.assertEqual(submit({**data, "backup_id": "x" * 5000}, headers).status_code, 413)
        self.assertEqual(submit(data, headers).status_code, 303)
        self.assertEqual(submit(data, headers).status_code, 409)
        view = self.service.get_provider_backup(PROVIDER_ID)
        self.assertEqual([item["provider_id"] for item in view["chain"]], [PROVIDER_ID, "other"])
        self.assertIn("Резервная связь сохранена.", self.client.get("/providers").text)
        self.assertNotIn("Резервная связь сохранена.", self.client.get("/providers").text)
        data.update(backup_id="", catalog_revision=str(view["catalog_revision"]))
        self.assertEqual(submit(data, headers).status_code, 400)
        self.assertEqual(self.service.get_provider_backup(PROVIDER_ID)["provider"]["backup_provider_id"], "other")
        data["backup_id"] = "!remove"
        self.assertEqual(submit(data, headers).status_code, 303)
        self.assertIsNone(self.service.get_provider_backup(PROVIDER_ID)["provider"]["backup_provider_id"])

    def test_01_get_requires_auth(self):
        response = self.page()

        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["location"], "/login"
        )

    def test_02_post_requires_auth(self):
        self.rejected(403)

    def test_03_invalid_session(self):
        self.client.cookies.set(
            COOKIE_NAME, "invalid-session"
        )
        self.rejected(403)

    def test_04_revoked_session(self):
        self.authorize()
        self.auth.logout(self.token)
        self.rejected(403)

    def test_05_authenticated_get(self):
        self.authorize()
        response = self.page()

        self.assertEqual(response.status_code, 200)
        self.assertIn("Test Provider", response.text)

    def test_06_get_does_not_mutate(self):
        self.authorize()
        before = self.snapshot()

        self.assertEqual(self.page().status_code, 200)
        self.assertEqual(before, self.snapshot())

    # 07-14: HTTP security

    def test_07_invalid_csrf(self):
        self.authorize()
        self.rejected(403, csrf_token="invalid")

    def test_08_empty_csrf(self):
        self.authorize()
        self.rejected(403, csrf_token="")

    def test_09_foreign_session_csrf(self):
        self.authorize()

        token, result = self.auth.login(self.PASSWORD)
        self.assertEqual(result, "success")

        foreign = self.auth.get_session(token).csrf_token

        self.rejected(403, csrf_token=foreign)

    def test_10_foreign_origin(self):
        self.authorize()
        before = self.snapshot()

        response = self.client.post(
            PATH,
            data=self.payload(),
            headers={"Origin": "https://example.org"},
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(before, self.snapshot())

    def test_11_missing_origin(self):
        self.authorize()
        before = self.snapshot()

        response = self.client.post(
            PATH, data=self.payload()
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(before, self.snapshot())

    def test_12_invalid_host(self):
        self.authorize()
        before = self.snapshot()

        response = self.client.post(
            PATH,
            data=self.payload(),
            headers={
                "Origin": ORIGIN,
                "Host": "example.org",
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(before, self.snapshot())

    def test_13_invalid_content_type(self):
        self.authorize()
        before = self.snapshot()

        response = self.client.post(
            PATH,
            json=self.payload(),
            headers={"Origin": ORIGIN},
        )

        self.assertEqual(response.status_code, 415)
        self.assertEqual(before, self.snapshot())

    def test_14_oversized_body(self):
        self.authorize()
        before = self.snapshot()

        response = self.client.post(
            PATH,
            data=self.payload(action="x" * 5000),
            headers={"Origin": ORIGIN},
        )

        self.assertEqual(response.status_code, 413)
        self.assertEqual(before, self.snapshot())

    # 15-22: Input validation

    def test_15_unknown_action(self):
        self.authorize()
        self.rejected(400, action="delete")

    def test_16_invalid_provider_id(self):
        self.authorize()
        self.rejected(400, provider_id="../invalid")

    def test_17_missing_provider(self):
        self.authorize()
        self.rejected(404, provider_id="missing")

    def test_18_invalid_revision(self):
        self.authorize()

        for value in ("-1", "abc", "1.5", str(2**63)):
            with self.subTest(value=value):
                self.rejected(
                    400, catalog_revision=value
                )

    def test_19_unknown_field(self):
        self.authorize()
        self.rejected(400, unexpected="value")

    def test_20_missing_field(self):
        self.authorize()
        before = self.snapshot()

        for field in (
            "csrf_token",
            "provider_id",
            "action",
            "catalog_revision",
        ):
            with self.subTest(field=field):
                data = self.payload()
                del data[field]

                response = self.client.post(
                    PATH,
                    data=data,
                    headers={"Origin": ORIGIN},
                )

                self.assertEqual(
                    response.status_code, 400
                )

        self.assertEqual(before, self.snapshot())

    def test_21_duplicate_field(self):
        self.authorize()
        before = self.snapshot()

        body = urlencode(self.payload())
        body += "&action=activate"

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

    def test_22_invalid_get_parameters(self):
        self.authorize()
        before = self.snapshot()

        for params in (
            {},
            {"provider_id": PROVIDER_ID},
            {"action": "verify"},
            {
                "provider_id": PROVIDER_ID,
                "action": "delete",
            },
        ):
            with self.subTest(params=params):
                response = self.client.get(
                    PATH, params=params
                )

                self.assertEqual(
                    response.status_code, 400
                )

        self.assertEqual(before, self.snapshot())

    # 23-32: State transitions

    def test_23_verify(self):
        self.authorize()
        result = self.apply("verify")

        self.assertTrue(result["verified"])
        self.assertFalse(result["is_active"])

    def test_24_activate(self):
        self.authorize()
        result = self.activate()

        self.assertTrue(result["is_active"])
        self.assertTrue(result["verified"])

    def test_25_disable(self):
        self.authorize()
        self.activate()
        result = self.apply("disable")

        self.assertFalse(result["is_active"])
        self.assertTrue(result["verified"])

    def test_26_archive(self):
        self.authorize()
        self.apply("verify")
        result = self.apply("archive")

        self.assertTrue(result["is_archived"])
        self.assertFalse(result["verified"])
        self.assertFalse(result["is_active"])

    def test_27_restore(self):
        self.authorize()
        self.apply("archive")
        result = self.apply("restore")

        self.assertFalse(result["is_archived"])
        self.assertFalse(result["is_active"])
        self.assertFalse(result["verified"])

    def test_28_unverified_activation(self):
        self.authorize()
        self.rejected(409, action="activate")

    def test_29_active_archive(self):
        self.authorize()
        self.activate()
        self.rejected(409, action="archive")

    def test_30_archived_activation(self):
        self.authorize()
        self.apply("archive")
        self.rejected(409, action="activate")

    def test_31_active_models_block_archive(self):
        self.authorize()

        self.catalog.add_model(
            "test-model",
            PROVIDER_ID,
            "Test Model",
            "api-model",
            "L1",
        )

        self.catalog.set_model_state(
            "test-model", active=True
        )

        self.rejected(409, action="archive")

    def test_32_backup_blocks_archive(self):
        self.authorize()

        self.catalog.add_provider(
            "other", "Other", "builtin"
        )

        self.catalog.set_backup(
            "other", PROVIDER_ID,
            expected_revision=self.current()["catalog_revision"],
        )

        self.rejected(409, action="archive")

    # 33-36: Replay and revision protection

    def test_33_stale_revision(self):
        self.authorize()

        revision = str(
            self.current()["catalog_revision"]
        )

        self.apply("verify")

        self.rejected(
            409,
            action="activate",
            catalog_revision=revision,
        )

    def test_34_duplicate_submission(self):
        self.authorize()
        data = self.payload()

        response = self.client.post(
            PATH,
            data=data,
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 303)

        before = self.snapshot()

        response = self.client.post(
            PATH,
            data=data,
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(before, self.snapshot())

    def test_35_unrelated_catalog_change(self):
        self.authorize()

        revision = str(
            self.current()["catalog_revision"]
        )

        self.catalog.add_provider(
            "other", "Other", "builtin"
        )

        self.rejected(
            409, catalog_revision=revision
        )

    def test_36_duplicate_action_current_revision(self):
        self.authorize()
        self.apply("verify")
        self.rejected(409, action="verify")

    # 37-41: Interface

    def test_37_unverified_buttons(self):
        self.authorize()
        response = self.client.get("/providers")

        self.assertIn("action=verify", response.text)
        self.assertIn("action=archive", response.text)
        self.assertNotIn("action=activate", response.text)

    def test_38_verified_buttons(self):
        self.authorize()
        self.apply("verify")
        response = self.client.get("/providers")

        self.assertIn("action=activate", response.text)
        self.assertNotIn("action=verify", response.text)

    def test_39_active_buttons(self):
        self.authorize()
        self.activate()
        response = self.client.get("/providers")

        self.assertIn("action=disable", response.text)
        self.assertNotIn("action=archive", response.text)

    def test_40_archived_buttons(self):
        self.authorize()
        self.apply("archive")
        response = self.client.get("/providers")

        self.assertIn("action=restore", response.text)
        self.assertNotIn(
            "/providers/edit?provider_id=",
            response.text,
        )

    def test_41_confirmation_form(self):
        self.authorize()
        response = self.page()

        self.assertEqual(response.status_code, 200)

        for field in (
            "csrf_token",
            "provider_id",
            "action",
            "catalog_revision",
        ):
            self.assertIn(
                'name="' + field + '"',
                response.text,
            )

        self.assertIn(
            'action="/providers/state"',
            response.text,
        )

    # 42-47: Flash notifications

    def test_42_verify_flash(self):
        self.authorize()
        self.assert_flash(
            "verify",
            "Конфигурация подтверждена владельцем.",
        )

    def test_43_activate_flash(self):
        self.authorize()
        self.apply("verify")
        self.assert_flash(
            "activate",
            "Провайдер успешно активирован.",
        )

    def test_44_disable_flash(self):
        self.authorize()
        self.activate()
        self.assert_flash(
            "disable",
            "Провайдер успешно отключен.",
        )

    def test_45_archive_flash(self):
        self.authorize()
        self.assert_flash(
            "archive",
            "Провайдер перемещен в архив.",
        )

    def test_46_restore_flash(self):
        self.authorize()
        self.apply("archive")
        self.assert_flash(
            "restore",
            "Провайдер восстановлен из архива.",
        )

    def test_47_failure_has_no_success_flash(self):
        self.authorize()
        self.rejected(409, action="activate")

        response = self.client.get("/providers")

        self.assertNotIn(
            'role="status"', response.text
        )

    # 48-52: Data preservation

    def test_48_finances_unchanged(self):
        self.authorize()

        finance = FinanceController(self.db, 110000)
        before = finance.get_budget()

        for action in (
            "verify",
            "activate",
            "disable",
            "archive",
            "restore",
        ):
            self.apply(action)

        after = finance.get_budget()

        for key in (
            "limit_kopecks",
            "spent_kopecks",
            "reserved_kopecks",
            "available_kopecks",
            "financial_lock_active",
        ):
            self.assertEqual(before[key], after[key])

    def test_49_key_reference_preserved(self):
        self.authorize()
        reference = "a" * 32

        with self.db.transaction() as c:
            c.execute(
                """
                INSERT INTO provider_api_keys
                    (provider_id, encrypted_key_reference)
                VALUES (?, ?)
                """,
                (PROVIDER_ID, reference),
            )

        self.apply("archive")
        self.apply("restore")

        with closing(self.db.connect()) as c:
            row = c.execute(
                """
                SELECT encrypted_key_reference
                FROM provider_api_keys
                WHERE provider_id=?
                """,
                (PROVIDER_ID,),
            ).fetchone()

        self.assertEqual(row[0], reference)

        self.assertNotIn(
            reference,
            self.client.get("/providers").text,
        )

        self.assertNotIn(
            reference,
            self.page().text,
        )

    def test_50_history_preserved(self):
        self.authorize()

        with self.db.transaction() as c:
            c.execute(
                """
                INSERT INTO tasks (
                    task_id,
                    user_query_hash,
                    complexity_level,
                    status,
                    financial_date_msk
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    "test-task",
                    "b" * 64,
                    "L1",
                    "pending",
                    "2026-11-27",
                ),
            )

        with closing(self.db.connect()) as c:
            before = [
                tuple(row)
                for row in c.execute(
                    "SELECT * FROM tasks"
                )
            ]

        self.apply("archive")
        self.apply("restore")

        with closing(self.db.connect()) as c:
            after = [
                tuple(row)
                for row in c.execute(
                    "SELECT * FROM tasks"
                )
            ]

        self.assertEqual(before, after)

    def test_51_no_network_execution(self):
        self.authorize()

        with self.client:
            with patch(
                "socket.socket.connect",
                side_effect=AssertionError(
                    "Network connection forbidden"
                ),
            ), patch(
                "socket.getaddrinfo",
                side_effect=AssertionError(
                    "DNS lookup forbidden"
                ),
            ):
                self.apply("verify")
                self.apply("activate")
                self.apply("disable")
                self.apply("archive")
                self.apply("restore")

    def test_52_paid_execution_remains_forbidden(self):
        self.authorize()
        self.activate()

        response = self.client.get("/health")

        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            response.json()["paid_requests_allowed"]
        )

        result = self.current()

        self.assertFalse(result["execution_allowed"])
        self.assertFalse(
            result["paid_requests_allowed"]
        )


if __name__ == "__main__":
    unittest.main()
