"""Practical panel flow: project, Anna, employees, messages, executor, approvals."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from panel.auth import COOKIE_NAME, OwnerAuth, PASSWORD_HASHER
from panel.server import create_app
from src.agent_finance import AgentFinanceBridge
from src.approval import ApprovalGateway
from src.database import DatabaseManager
from src.employee_service import EmployeeService
from src.finance import FinanceController
from src.owner_ipc import OwnerService
from src.provider_catalog import ProviderCatalog
from src.runner_service import RunnerService

ORIGIN = "http://127.0.0.1:8765"


class PanelRunnerTests(unittest.TestCase):
    PASSWORD = "Panel-runner-test-password-123"

    @classmethod
    def setUpClass(cls):
        cls.password_hash = PASSWORD_HASHER.hash(cls.PASSWORD)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "router.sqlite3"
        self.runtime_dir = self.root / "agents-runtime"
        self.runner_dir = self.root / "agents-runner"
        self.db = DatabaseManager(str(self.db_path))
        self.db.initialize(110000)
        self.finance = FinanceController(self.db, 110000)
        self.finance.set_paid_requests(True, 0)
        catalog = ProviderCatalog(self.db)
        catalog.add_provider("provider", "Provider", "builtin")
        catalog.set_verified("provider", "provider", True)
        catalog.set_provider_state("provider", active=True)
        catalog.add_model("m1", "provider", "Model", "api", "L3")
        catalog.set_verified("model", "m1", True)
        catalog.set_model_state("m1", active=True)
        self.service = EmployeeService(self.runtime_dir)
        password_path = self.root / "owner.hash"
        password_path.write_text(self.password_hash, encoding="ascii")
        self.auth = OwnerAuth(password_path)
        environment = {
            "MODEL_ROUTER_DB_PATH": str(self.db_path),
            "MODEL_ROUTER_RUNTIME_DIR": str(self.runtime_dir),
            "MODEL_ROUTER_RUNNER_DIR": str(self.runner_dir),
        }
        with patch.dict("os.environ", environment):
            self.owner = OwnerService(str(self.db_path))
            self.app = create_app(auth=self.auth,
                                  owner_transport=self.owner.handle_packet)
        self.client = TestClient(self.app, base_url=ORIGIN,
                                 client=("127.0.0.1", 50000))
        self.addCleanup(self.client.close)
        self.addCleanup(self._stop_runner)
        token, result = self.auth.login(self.PASSWORD)
        self.assertEqual(result, "success")
        self.csrf = self.auth.get_session(token).csrf_token
        self.client.cookies.set(COOKIE_NAME, token)
        self.runner = RunnerService(self.db_path, self.runtime_dir, self.runner_dir)

    def _stop_runner(self):
        try:
            self.runner.state.request_stop()
        except Exception:
            return
        deadline = time.time() + 10
        while time.time() < deadline:
            if not self.runner.status()["live"]:
                break
            time.sleep(0.1)

    def post(self, path, data, follow=False):
        payload = {"csrf_token": self.csrf, **data}
        return self.client.post(path, data=payload, headers={"Origin": ORIGIN},
                                follow_redirects=False if not follow else True)

    def wait(self, predicate, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.1)
        self.fail("condition was not reached")

    def create_project_and_team(self):
        response = self.post("/activity/projects/create", {
            "project_id": "cliner24", "name": "CLINER24.RU",
            "scopes": "status.read,catalog.read,route.estimate,task.create,task.read,memory.read,analytics.read",
            "tools": "crm", "models": "m1", "agents": "anna", "budget": "1000",
            "memory": "cliner24:shared", "confirmed": "1",
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("cliner24", response.text)
        a = self.post("/activity/employees/create", {
            "project_id": "cliner24", "agent_id": "anna", "role": "director",
            "parent_id": "", "models": "m1", "tools": "crm", "budget": "1000",
            "temporary": "", "ttl": "", "confirmed": "1",
        })
        self.assertEqual(a.status_code, 303)
        w = self.post("/activity/employees/create", {
            "project_id": "cliner24", "agent_id": "worker", "role": "agent",
            "parent_id": "anna", "models": "m1", "tools": "crm", "budget": "300",
            "temporary": "", "ttl": "", "confirmed": "1",
        })
        self.assertEqual(w.status_code, 303)

    def approve_job(self, job_id):
        bridge = AgentFinanceBridge(self.runner_dir / "finance",
                                    ApprovalGateway(self.db, self.finance), self.finance)
        bridge.initialize()
        row = self.wait(lambda: (bridge._row("cliner24", job_id)
                                 if bridge.state("cliner24", job_id) == "awaiting_approval"
                                 else None))
        response = self.post("/activity/approvals/decision", {
            "approval_id": row["approval_id"], "decision": "approved", "confirmed": "1",
        })
        self.assertEqual(response.status_code, 303)

    def test_anonymous_executor_is_redirected(self):
        self.client.cookies.clear()
        response = self.client.get("/activity/executor", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/login")

    def test_practical_panel_flow(self):
        page = self.client.get("/activity/executor")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Фоновый исполнитель", page.text)
        self.create_project_and_team()

        bad = self.client.post("/activity/executor/start", data={
            "csrf_token": "wrong", "project_id": "cliner24",
            "auto_recover": "1", "mode": "synthetic", "confirmed": "1",
        }, headers={"Origin": ORIGIN})
        self.assertEqual(bad.status_code, 403)
        self.assertFalse(self.runner.status()["live"])

        start = self.post("/activity/executor/start", {
            "project_id": "cliner24", "auto_recover": "1", "mode": "synthetic", "confirmed": "1",
        })
        self.assertEqual(start.status_code, 303)
        live = self.wait(lambda: (self.runner.status()
                                  if self.runner.status()["live"] else None))
        self.assertIn(live["status"], {"running", "blocked"})
        self.assertEqual(live["mode"], "synthetic")
        page = self.client.get("/activity/executor")
        self.assertNotIn('action="/activity/executor/start"', page.text)
        self.assertIn('action="/activity/executor/stop"', page.text)
        self.assertIn('action="/activity/executor/restart"', page.text)
        duplicate = self.post("/activity/executor/start", {
            "project_id": "cliner24", "auto_recover": "1",
            "mode": "synthetic", "confirmed": "1",
        })
        self.assertEqual(duplicate.status_code, 409)
        self.assertIn("<!DOCTYPE html>", duplicate.text)
        self.assertIn("уже запущен", duplicate.text)
        self.assertIn('href="/activity/executor"', duplicate.text)

        message = self.post("/activity/employees/message", {
            "project_id": "cliner24", "recipient": "anna",
            "body": "prepare crm report", "confirmed": "1",
        })
        self.assertEqual(message.status_code, 303)
        job = self.wait(lambda: ([item for item in self.service.runtime.list_jobs("cliner24")
                                  if item["goal"] == "prepare crm report"] or [None])[0])
        self.approve_job(job["job_id"])
        done = self.wait(lambda: (self.service.runtime.get_job("cliner24", job["job_id"])
                                  if self.service.runtime.get_job("cliner24", job["job_id"])["state"] == "done"
                                  else None))
        self.assertEqual(done["state"], "done")

        delegated = self.post("/activity/employees/delegate", {
            "project_id": "cliner24", "from_agent": "anna", "to_agent": "worker",
            "goal": "crm check", "parent_job": job["job_id"], "confirmed": "1",
        })
        self.assertEqual(delegated.status_code, 303)
        worker_job = self.wait(lambda: ([item for item in self.service.runtime.list_jobs("cliner24")
                                         if item["agent_id"] == "worker"] or [None])[0])
        self.approve_job(worker_job["job_id"])
        self.wait(lambda: (self.service.runtime.get_job("cliner24", worker_job["job_id"])
                           if self.service.runtime.get_job("cliner24", worker_job["job_id"])["state"] == "done"
                           else None))

        view = self.client.get("/activity/employees?project=cliner24")
        self.assertEqual(view.status_code, 200)
        for text in ("История делегирования", "Расходы по моделям",
                     "Результаты задач", "Память", "Чаты"):
            self.assertIn(text, view.text)
        self.assertIn("Синтетический результат", view.text)
        self.assertIn(str(worker_job["job_id"]), view.text)

        revoke = self.post("/activity/employees/state", {
            "project_id": "cliner24", "agent_id": "worker", "action": "disable",
            "confirmed": "1",
        })
        self.assertEqual(revoke.status_code, 303)
        self.assertFalse(self.service.runtime.get_agent("cliner24", "worker")["active"])

        stop = self.post("/activity/executor/stop", {"confirmed": "1"})
        self.assertEqual(stop.status_code, 303)
        stopped = self.wait(lambda: (self.runner.status()
                                     if not self.runner.status()["live"] else None))
        self.assertIn(stopped["status"], {"stopped", "error"})
        final = self.client.get("/activity/executor")
        self.assertIn("Фоновый исполнитель", final.text)


if __name__ == "__main__":
    unittest.main()
