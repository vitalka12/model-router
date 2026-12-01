"""Browser-wire regression for owner employee forms."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from panel.auth import COOKIE_NAME, PASSWORD_HASHER, OwnerAuth
from panel.server import create_app
from src.database import DatabaseManager
from src.owner_ipc import OwnerService

ORIGIN = "http://127.0.0.1:8765"
PASSWORD = "Panel-employees-test-password-123"


class PanelEmployeeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password_hash = PASSWORD_HASHER.hash(PASSWORD)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "router.sqlite3"
        self.runtime_dir = self.root / "agents-runtime"
        DatabaseManager(str(self.db_path)).initialize(110000)
        password_path = self.root / "owner.hash"
        password_path.write_text(self.password_hash, encoding="ascii")
        self.auth = OwnerAuth(password_path)
        environment = {
            "MODEL_ROUTER_DB_PATH": str(self.db_path),
            "MODEL_ROUTER_RUNTIME_DIR": str(self.runtime_dir),
            "MODEL_ROUTER_RUNNER_DIR": str(self.root / "agents-runner"),
        }
        with patch.dict("os.environ", environment):
            self.owner = OwnerService(str(self.db_path))
            self.app = create_app(auth=self.auth,
                                  owner_transport=self.owner.handle_packet)
        self.client = TestClient(self.app, base_url=ORIGIN,
                                 client=("127.0.0.1", 50000))
        self.addCleanup(self.client.close)
        token, result = self.auth.login(PASSWORD)
        self.assertEqual(result, "success")
        self.csrf = self.auth.get_session(token).csrf_token
        self.client.cookies.set(COOKIE_NAME, token)
        self.service = self.owner.services["employees"]

    def post(self, path, data):
        return self.client.post(path, data={"csrf_token": self.csrf, **data},
                                headers={"Origin": ORIGIN}, follow_redirects=False)

    def create_anna(self):
        # Exactly what Edge submits: unchecked temporary is omitted, ttl is empty,
        # parent and tools stay empty, the role is human-readable.
        return self.post("/activity/employees/create", {
            "project_id": "cliner24", "agent_id": "anna",
            "role": "Главный ИИ-диспетчер CLINER24.RU",
            "parent_id": "", "models": "deepseek-flash", "tools": "",
            "budget": "500", "ttl": "", "confirmed": "1",
        })

    def test_01_create_and_update_without_optional_fields(self):
        response = self.create_anna()
        self.assertEqual(response.status_code, 303, response.text)
        agent = self.service.runtime.get_agent("cliner24", "anna")
        self.assertEqual(agent["role"], "Главный ИИ-диспетчер CLINER24.RU")
        self.assertEqual(agent["models"], ["deepseek-flash"])
        self.assertEqual(agent["tools"], [])
        self.assertEqual(agent["budget_kopecks"], 500)
        self.assertIsNone(agent["parent_id"])
        self.assertEqual(agent["temporary"], 0)

        duplicate = self.create_anna()
        self.assertEqual(duplicate.status_code, 409)
        self.assertIn("уже существует", duplicate.text)

        # The limits form has no scopes field at all.
        updated = self.post("/activity/employees/update", {
            "project_id": "cliner24", "agent_id": "anna",
            "models": "deepseek-flash", "tools": "crm", "budget": "700",
            "max_steps": "6", "max_tool_calls": "12", "max_seconds": "240",
            "max_tokens": "90000", "confirmed": "1",
        })
        self.assertEqual(updated.status_code, 303, updated.text)
        agent = self.service.runtime.get_agent("cliner24", "anna")
        self.assertEqual(agent["budget_kopecks"], 700)
        self.assertEqual(agent["tools"], ["crm"])
        self.assertTrue(agent["scopes"])

        # The rights form still sends scopes explicitly.
        rights = self.post("/activity/employees/update", {
            "project_id": "cliner24", "agent_id": "anna",
            "models": "deepseek-flash", "tools": "crm", "budget": "700",
            "max_steps": "6", "max_tool_calls": "12", "max_seconds": "240",
            "max_tokens": "90000", "scopes": "job.submit,memory.write.own",
            "confirmed": "1",
        })
        self.assertEqual(rights.status_code, 303, rights.text)
        agent = self.service.runtime.get_agent("cliner24", "anna")
        self.assertEqual(agent["scopes"], ["job.submit", "memory.write.own"])

        denied = self.post("/activity/employees/update", {
            "project_id": "cliner24", "agent_id": "anna",
            "models": "deepseek-flash", "tools": "crm", "budget": "700",
            "max_steps": "6", "max_tool_calls": "12", "max_seconds": "240",
            "max_tokens": "90000", "scopes": "root.everything", "confirmed": "1",
        })
        self.assertEqual(denied.status_code, 403)
        self.assertIn("полномочий", denied.text)

    def test_02_invalid_role_is_a_concrete_400(self):
        response = self.post("/activity/employees/create", {
            "project_id": "cliner24", "agent_id": "anna", "role": "   ",
            "parent_id": "", "models": "", "tools": "", "budget": "0",
            "ttl": "", "confirmed": "1",
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("роль", response.text.lower())

    def test_05_instructions_are_saved_from_panel(self):
        response = self.post("/activity/employees/create", {
            "project_id": "cliner24", "agent_id": "finance",
            "role": "Финансовый директор",
            "instructions": "Следи за комиссиями.\nНе трать бюджет без владельца.",
            "parent_id": "", "models": "m1", "tools": "",
            "budget": "100", "ttl": "", "confirmed": "1",
        })
        self.assertEqual(response.status_code, 303, response.text)
        agent = self.service.runtime.get_agent("cliner24", "finance")
        self.assertEqual(agent["instructions"],
                         "Следи за комиссиями.\nНе трать бюджет без владельца.")
        updated = self.post("/activity/employees/update", {
            "project_id": "cliner24", "agent_id": "finance",
            "instructions": "Новая инструкция.", "models": "m1", "tools": "",
            "budget": "100", "max_steps": "5", "max_tool_calls": "10",
            "max_seconds": "300", "max_tokens": "100000", "confirmed": "1",
        })
        self.assertEqual(updated.status_code, 303, updated.text)
        self.assertEqual(self.service.runtime.get_agent("cliner24", "finance")
                         ["instructions"], "Новая инструкция.")

    def test_04_diagnostics_links_and_json_are_available(self):
        self.create_anna()
        page = self.client.get("/activity/employees?project=cliner24")
        self.assertEqual(page.status_code, 200)
        self.assertIn("/activity/employees/memory/list?project_id=cliner24",
                      page.text)
        self.assertIn("/activity/employees/chat?project_id=cliner24", page.text)
        self.assertIn("Бюджет сотрудников", page.text)
        memory = self.client.get(
            "/activity/employees/memory/list?project_id=cliner24")
        self.assertEqual(memory.status_code, 200)
        self.assertEqual(memory.json(), {"memory": []})
        chat = self.client.get("/activity/employees/chat?project_id=cliner24")
        self.assertEqual(chat.status_code, 200)
        self.assertIn("messages", chat.json())

    def test_03_unexpected_error_names_safe_class(self):
        class Broken:
            def create(self, *args, **kwargs):
                raise RuntimeError("secret value must not leak")

        self.app.state.employees = Broken()
        response = self.create_anna()
        self.assertEqual(response.status_code, 503)
        self.assertIn("RuntimeError", response.text)
        self.assertNotIn("secret value", response.text)


if __name__ == "__main__":
    unittest.main()
