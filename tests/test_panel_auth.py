import re
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from panel.auth import (
    OwnerAuth,
    PASSWORD_HASHER,
    COOKIE_NAME,
    IDLE_SECONDS,
    SESSION_SECONDS,
    LOCK_SECONDS,
)

from panel.server import create_app
from src.owner_ipc import OwnerService
from src.database import DatabaseManager


PASSWORD = "Test-only-password-123"
ORIGIN = "http://127.0.0.1:8765"


class Clock:
    def __init__(self):
        self.value = 100.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class TestPanelAuth(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.password_hash = PASSWORD_HASHER.hash(PASSWORD)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        self.path = Path(directory.name) / "owner.hash"
        self.path.write_text(self.password_hash, encoding="ascii")

        self.db_path = self.path.with_name('auth.sqlite')
        DatabaseManager(str(self.db_path)).initialize(110000)
        self.clock = Clock()
        self.auth = OwnerAuth(self.path, clock=self.clock)

        self.client = TestClient(
            create_app(auth=self.auth, owner_transport=OwnerService(self.db_path).handle_packet),
            base_url=ORIGIN,
            client=("127.0.0.1", 50000),
        )

        self.addCleanup(self.client.close)

    def csrf(self, path="/login"):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)

        match = re.search(
            r'name="csrf_token"\s+value="([^"]+)"',
            response.text,
        )

        self.assertIsNotNone(match)
        return match.group(1)

    def login(self, password=PASSWORD):
        return self.client.post(
            "/login",
            data={
                "password": password,
                "csrf_token": self.csrf(),
            },
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )

    def test_01_unauthenticated_redirect(self):
        response = self.client.get("/", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/login")

    def test_02_valid_login(self):
        response = self.login()
        self.assertEqual(response.status_code, 303)
        self.assertIn(COOKIE_NAME, self.client.cookies)
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_03_wrong_password(self):
        self.assertEqual(self.login("wrong").status_code, 401)
        self.assertNotIn(COOKIE_NAME, self.client.cookies)

    def test_04_lock_after_five_failures(self):
        for _ in range(4):
            self.assertEqual(self.login("wrong").status_code, 401)

        self.assertEqual(self.login("wrong").status_code, 429)
        self.assertEqual(self.login().status_code, 429)

    def test_05_lock_expiration(self):
        for _ in range(5):
            self.auth.login("wrong")

        self.clock.advance(LOCK_SECONDS + 1)
        self.assertEqual(self.login().status_code, 303)

    def test_06_missing_login_csrf(self):
        response = self.client.post(
            "/login",
            data={"password": PASSWORD},
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(response.status_code, 403)

    def test_07_invalid_login_csrf(self):
        self.csrf()

        response = self.client.post(
            "/login",
            data={
                "password": PASSWORD,
                "csrf_token": "invalid",
            },
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(response.status_code, 403)

    def test_08_missing_origin(self):
        response = self.client.post(
            "/login",
            data={
                "password": PASSWORD,
                "csrf_token": self.csrf(),
            },
        )
        self.assertEqual(response.status_code, 403)

    def test_09_cookie_attributes(self):
        response = self.login()
        cookie = response.headers["set-cookie"].lower()

        self.assertIn("httponly", cookie)
        self.assertIn("samesite=strict", cookie)

    def test_10_idle_timeout(self):
        self.login()
        self.clock.advance(IDLE_SECONDS + 1)

        response = self.client.get("/", follow_redirects=False)
        self.assertEqual(response.status_code, 303)

    def test_11_absolute_timeout(self):
        token, result = self.auth.login(PASSWORD)
        self.assertEqual(result, "success")

        for _ in range(16):
            self.clock.advance(1700)
            self.assertIsNotNone(self.auth.get_session(token))

        self.clock.advance(SESSION_SECONDS - 27200)
        self.assertIsNone(self.auth.get_session(token))

    def test_12_logout(self):
        self.login()
        token = self.client.cookies.get(COOKIE_NAME)

        response = self.client.post(
            "/logout",
            data={"csrf_token": self.csrf("/")},
            headers={"Origin": ORIGIN},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 303)
        self.assertIsNone(self.auth.get_session(token))

    def test_13_logout_invalid_csrf(self):
        self.login()

        response = self.client.post(
            "/logout",
            data={"csrf_token": "invalid"},
            headers={"Origin": ORIGIN},
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_14_restart_invalidates_session(self):
        token, _ = self.auth.login(PASSWORD)
        restarted = OwnerAuth(self.path)

        self.assertIsNone(restarted.get_session(token))

    def test_15_missing_password_fails_closed(self):
        self.path.unlink()

        token, result = self.auth.login(PASSWORD)

        self.assertIsNone(token)
        self.assertEqual(result, "not_configured")

    def test_16_management_still_disabled(self):
        self.login()

        response = self.client.get("/health").json()

        self.assertTrue(response["authentication_enabled"])
        self.assertFalse(response["management_enabled"])
        self.assertFalse(response["paid_requests_allowed"])

        response = self.client.post(
            "/approvals",
            headers={"Origin": ORIGIN},
        )

        self.assertEqual(response.status_code, 405)

    def test_17_oversized_request(self):
        response = self.client.post(
            "/login",
            data={"password": "a" * 5000},
            headers={"Origin": ORIGIN},
        )

        self.assertEqual(response.status_code, 413)

    def test_18_session_token_not_stored_raw(self):
        token, result = self.auth.login(PASSWORD)

        self.assertEqual(result, "success")
        self.assertNotIn(token, self.auth.sessions)
        self.assertIsNotNone(self.auth.get_session(token))


    def test_19_paid_toggle_is_durable_and_owner_only(self):
        self.login()
        token = self.csrf("/activity/settings")
        response = self.client.post(
            "/activity/settings/paid",
            data={"csrf_token": token, "enabled": "1",
                  "expected_revision": "0", "confirmed": "1"},
            headers={"Origin": ORIGIN}, follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        state = OwnerService(self.db_path).finance.paid_requests_state()
        self.assertTrue(state["enabled"])
        self.assertTrue(self.client.get("/health").json()["paid_requests_allowed"])

        token = self.csrf("/activity/settings")
        response = self.client.post(
            "/activity/settings/paid",
            data={"csrf_token": token, "enabled": "0",
                  "expected_revision": str(state["revision"]), "confirmed": "1"},
            headers={"Origin": ORIGIN}, follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertFalse(OwnerService(self.db_path).finance.paid_requests_state()["enabled"])
        self.assertFalse(self.client.get("/health").json()["paid_requests_allowed"])
    def test_20_project_panel_creates_rotates_and_revokes(self):
        self.login()
        page = self.client.get("/activity/projects")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Новый внешний проект", page.text)
        token = self.csrf("/activity/projects")
        response = self.client.post(
            "/activity/projects/create",
            data={"csrf_token": token, "project_id": "site-a", "name": "Site A",
                  "scopes": "status.read,task.create", "tools": "crm",
                  "models": "model-a", "agents": "agent-a", "budget": "500",
                  "memory": "site-a:private", "confirmed": "1"},
            headers={"Origin": ORIGIN}, follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Сервисный секрет создан", response.text)
        self.assertIn("site-a", response.text)
        token = self.csrf("/activity/projects")
        rotated = self.client.post(
            "/activity/projects/rotate",
            data={"csrf_token": token, "project_id": "site-a", "confirmed": "1"},
            headers={"Origin": ORIGIN}, follow_redirects=True,
        )
        self.assertEqual(rotated.status_code, 200)
        self.assertIn("Сервисный секрет создан", rotated.text)
        page = self.client.get("/activity/projects")
        self.assertIn("/activity/projects/check?project_id=site-a", page.text)
        self.assertIn("/activity/projects/budget?project_id=site-a", page.text)
        self.assertNotIn("Сервисный секрет создан", page.text)  # shown once
        self.assertEqual(self.client.get(
            "/activity/projects/check?project_id=site-a").status_code, 200)
        self.assertEqual(self.client.get(
            "/activity/projects/budget?project_id=site-a").status_code, 200)
        token = self.csrf("/activity/projects")
        revoked = self.client.post(
            "/activity/projects/state",
            data={"csrf_token": token, "project_id": "site-a",
                  "action": "revoke", "confirmed": "1"},
            headers={"Origin": ORIGIN}, follow_redirects=False,
        )
        self.assertEqual(revoked.status_code, 303)
        from src.project_service import ProjectService
        rows = ProjectService(self.db_path.parent / "integration").status()["projects"]
        self.assertFalse(rows[0]["active"])


    def test_21_employee_panel_creates_and_disables(self):
        self.login()
        page = self.client.get("/activity/employees")
        self.assertEqual(page.status_code, 200)
        token = self.csrf("/activity/employees")
        response = self.client.post(
            "/activity/employees/create",
            data={"csrf_token": token, "project_id": "cliner24", "agent_id": "anna",
                  "role": "director", "parent_id": "", "models": "m1", "tools": "crm",
                  "budget": "100", "temporary": "0", "ttl": "", "confirmed": "1"},
            headers={"Origin": ORIGIN}, follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("anna", self.client.get("/activity/employees").text)
        token = self.csrf("/activity/employees")
        response = self.client.post(
            "/activity/employees/state",
            data={"csrf_token": token, "project_id": "cliner24", "agent_id": "anna",
                  "action": "disable", "confirmed": "1"},
            headers={"Origin": ORIGIN}, follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)

if __name__ == "__main__":
    unittest.main()
