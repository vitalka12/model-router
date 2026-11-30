import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from panel.auth import OwnerAuth, PASSWORD_HASHER
from panel.server import create_app
from src.agent_mailbox import AgentMailbox
from src.database import DatabaseManager
from src.owner_ipc import OwnerService

PASSWORD = "Test-only-password-123"
ORIGIN = "http://127.0.0.1:8765"


class NetworkInstallHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password_hash = PASSWORD_HASHER.hash(PASSWORD)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.project = root / "project"
        self.home = root / "home"
        self.appdata = root / "appdata"
        self.project.mkdir()
        self.home.mkdir()
        (self.home / ".codex").mkdir()
        (self.home / ".claude.json").write_text("{}", encoding="utf-8")
        (self.appdata / "Code" / "User" / "globalStorage"
         / "saoudrizwan.claude-dev" / "settings").mkdir(parents=True)

        self.password_path = root / "owner.hash"
        self.password_path.write_text(self.password_hash, encoding="ascii")
        self.db_path = root / "panel.sqlite3"
        DatabaseManager(str(self.db_path)).initialize(110000)
        self.auth = OwnerAuth(self.password_path)

        environment = {
            "MODEL_ROUTER_INSTALL_PROJECT_ROOT": str(self.project),
            "MODEL_ROUTER_INSTALL_HOME": str(self.home),
            "MODEL_ROUTER_INSTALL_APPDATA": str(self.appdata),
            "MODEL_ROUTER_PYTHON_EXECUTABLE": str(root / "python.exe"),
            "MODEL_ROUTER_MCP_DB_PATH": str(self.project / "data" / "router.sqlite3"),
            "MODEL_ROUTER_AGENT_REGISTRY_DIR": str(self.project / "data" / "agents"),
        }
        with mock.patch.dict(os.environ, environment):
            service = OwnerService(self.db_path)
        self.client = TestClient(
            create_app(auth=self.auth, owner_transport=service.handle_packet),
            base_url=ORIGIN, client=("127.0.0.1", 50000),
        )
        self.addCleanup(self.client.close)
        self.login()

    def csrf(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        match = re.search(r'name="csrf_token"\s+value="([^"]+)"', response.text)
        self.assertIsNotNone(match)
        return match.group(1)

    def login(self):
        token = self.csrf("/login")
        response = self.client.post(
            "/login",
            data={"password": PASSWORD, "csrf_token": token},
            headers={"Origin": ORIGIN}, follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)

    def test_01_network_page_has_install_button(self):
        response = self.client.get("/activity/network")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Установить MCP на всех агентов", response.text)
        self.assertIn("Cline / VS Code", response.text)
        self.assertIn("Codex CLI", response.text)
        self.assertIn("Claude Code (этот проект)", response.text)

    def test_02_install_and_remove_through_panel(self):
        token = self.csrf("/activity/network")
        response = self.client.post(
            "/activity/network/install",
            data={"csrf_token": token, "targets": "cline,codex,claude-project",
                  "confirmed": "1"},
            headers={"Origin": ORIGIN}, follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("/activity/network?flash=installed", response.headers["location"])

        project = json.loads((self.project / ".mcp.json").read_text(encoding="utf-8"))
        self.assertIn("model-router", project["mcpServers"])
        self.assertEqual(
            project["mcpServers"]["model-router"]["env"]["MODEL_ROUTER_DB_PATH"],
            str(self.db_path),
        )
        cline = json.loads(
            (self.appdata / "Code" / "User" / "globalStorage"
             / "saoudrizwan.claude-dev" / "settings"
             / "cline_mcp_settings.json").read_text(encoding="utf-8")
        )
        self.assertIn("model-router", cline["mcpServers"])

        token = self.csrf("/activity/network")
        response = self.client.post(
            "/activity/network/remove",
            data={"csrf_token": token, "targets": "cline,codex,claude-project",
                  "confirmed": "1"},
            headers={"Origin": ORIGIN}, follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("flash=removed", response.headers["location"])
        project = json.loads((self.project / ".mcp.json").read_text(encoding="utf-8"))
        self.assertNotIn("model-router", project["mcpServers"])

    def test_03_confirmation_and_csrf_are_required(self):
        token = self.csrf("/activity/network")
        response = self.client.post(
            "/activity/network/install",
            data={"csrf_token": token, "targets": "codex", "confirmed": "0"},
            headers={"Origin": ORIGIN}, follow_redirects=False,
        )
        self.assertEqual(response.status_code, 400)
        response = self.client.post(
            "/activity/network/install",
            data={"csrf_token": "x" * 43, "targets": "codex", "confirmed": "1"},
            headers={"Origin": ORIGIN}, follow_redirects=False,
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse((self.home / ".codex" / "config.toml").exists())

    def test_05_assign_and_cancel_agent_task(self):
        token = self.csrf("/activity/network")
        goal = "Вызови get_task_history для shared-test-001 и покажи ответ"
        response = self.client.post(
            "/activity/network/assign",
            data={"csrf_token": token, "to_agent": "cline-vscode",
                  "goal": goal, "confirmed": "1"},
            headers={"Origin": ORIGIN}, follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("flash=assigned", response.headers["location"])
        tasks = AgentMailbox(self.project / "data" / "agents").list_tasks("cline-vscode")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["goal"], goal)
        self.assertEqual(tasks[0]["from_agent"], "panel")

        page = self.client.get("/activity/network")
        self.assertEqual(page.status_code, 200)
        self.assertIn("shared-test-001", page.text)
        self.assertIn("Задания агентам", page.text)

        token = self.csrf("/activity/network")
        response = self.client.post(
            "/activity/network/cancel",
            data={"csrf_token": token, "task_id": tasks[0]["task_id"],
                  "confirmed": "1"},
            headers={"Origin": ORIGIN}, follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("flash=cancelled", response.headers["location"])
        self.assertEqual(
            AgentMailbox(self.project / "data" / "agents").get(tasks[0]["task_id"])["state"],
            "cancelled",
        )

    def test_06_panel_goal_is_bounded(self):
        token = self.csrf("/activity/network")
        for goal in ("x" * 501, "😀" * 500):
            with self.subTest(size=len(goal)):
                response = self.client.post(
                    "/activity/network/assign",
                    data={"csrf_token": token, "to_agent": "cline-vscode",
                          "goal": goal, "confirmed": "1"},
                    headers={"Origin": ORIGIN}, follow_redirects=False,
                )
                self.assertEqual(response.status_code, 400)

    def test_04_unknown_target_is_rejected(self):
        token = self.csrf("/activity/network")
        response = self.client.post(
            "/activity/network/install",
            data={"csrf_token": token, "targets": "../../etc/passwd",
                  "confirmed": "1"},
            headers={"Origin": ORIGIN}, follow_redirects=False,
        )
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
