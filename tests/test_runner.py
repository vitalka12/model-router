import json
import os
import signal
import tempfile
import time
import unittest
from pathlib import Path

from src.agent_finance import AgentFinanceBridge
from src.approval import ApprovalGateway
from src.database import DatabaseManager
from src.employee_service import EmployeeService
from src.finance import FinanceController
from src.provider_catalog import ProviderCatalog
from src.runner_service import (
    RunnerAlreadyRunning, RunnerService, RunnerServiceError, runner_interpreter,
)
from src.runner_state import RunnerLock, RunnerState
from src.shutdown import EmergencyShutdown


class RunnerStateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.state = RunnerState(directory.name, clock=lambda: 1000)
        self.state.initialize()

    def test_01_control_and_heartbeat(self):
        self.state.request_run("cliner24", auto_recover=True)
        self.state.mark_starting("cliner24")
        self.state.daemon_started(100, "cliner24", "synthetic")
        self.state.heartbeat(100, active_tasks=2, queued_tasks=3)
        view = self.state.read()
        self.assertEqual(view["control"]["desired"], "run")
        self.assertEqual(view["status"]["active_tasks"], 2)
        self.assertEqual(view["status"]["queued_tasks"], 3)
        with self.assertRaises(Exception):
            self.state.heartbeat(999)
        self.state.stopped(100)
        self.assertEqual(self.state.read()["status"]["status"], "stopped")

    def test_02_lock_is_exclusive(self):
        first = RunnerLock(self.state.lock_path)
        second = RunnerLock(self.state.lock_path)
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        first.release()
        self.assertTrue(second.acquire())
        second.release()


class RunnerIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db_path = self.root / "router.sqlite3"
        self.runtime_dir = self.root / "agents-runtime"
        self.runner_dir = self.root / "agents-runner"
        self.db = DatabaseManager(str(self.db_path))
        self.db.initialize(110000)
        self.finance = FinanceController(self.db, 110000)
        catalog = ProviderCatalog(self.db)
        catalog.add_provider("provider", "Provider", "builtin")
        catalog.set_verified("provider", "provider", True)
        catalog.set_provider_state("provider", active=True)
        catalog.add_model("m1", "provider", "Model", "api", "L3")
        catalog.set_verified("model", "m1", True)
        catalog.set_model_state("m1", active=True)
        self.approvals = ApprovalGateway(self.db, self.finance)
        self.service = EmployeeService(self.runtime_dir)
        self.runtime = self.service.runtime
        self.runtime.register_agent("anna", "cliner24", "director",
                                    models=("m1",), tools=("crm",), budget_kopecks=1000)
        self.runtime.register_agent("worker", "cliner24", "agent", actor="anna",
                                    parent_id="anna", models=("m1",), tools=("crm",),
                                    budget_kopecks=300)
        self.runner = RunnerService(self.db_path, self.runtime_dir, self.runner_dir,
                                    clock=lambda: int(time.time()))
        self.pid = None
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        try:
            self.runner.state.request_stop()
        except Exception:
            pass
        deadline = time.time() + 10
        while time.time() < deadline:
            status = self.runner.state.read()["status"]
            if status["status"] in {"stopped", "error"}:
                break
            time.sleep(0.1)
        status = self.runner.state.read()["status"]
        pid = status.get("pid")
        if pid and status["status"] not in {"stopped", "error"}:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        if pid:
            deadline = time.time() + 8
            while time.time() < deadline:
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
                time.sleep(0.1)

    def wait(self, predicate, timeout=25):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.1)
        self.fail("condition was not reached")

    def start_and_wait(self):
        self.runner.start("cliner24", auto_recover=True)
        status = self.wait(lambda: (self.runner.status()
                                    if self.runner.status()["live"] else None))
        self.pid = status["pid"]
        return status

    def test_01_start_blocks_duplicate_and_stop(self):
        self.finance.set_paid_requests(True, 0)
        status = self.start_and_wait()
        self.assertEqual(status["status"], "running")
        with self.assertRaises(RunnerAlreadyRunning):
            self.runner.start("cliner24")
        self.runner.stop()
        stopped = self.wait(lambda: (self.runner.status()
                                     if not self.runner.status()["live"] else None))
        self.assertIn(stopped["status"], {"stopped", "error"})
        self.assertEqual(stopped["active_tasks"], 0)

    def test_02_message_approval_execution_reply_memory(self):
        self.finance.set_paid_requests(True, 0)
        self.start_and_wait()
        message = self.runtime.send_message("cliner24", "owner", "anna", "prepare crm invoice")
        job = self.wait(lambda: ([item for item in self.runtime.list_jobs("cliner24")
                                  if item["goal"] == "prepare crm invoice"] or [None])[0])
        self.assertIsNotNone(job)
        bridge = AgentFinanceBridge(self.runner_dir / "finance", self.approvals, self.finance)
        bridge.initialize()
        outbox = self.wait(lambda: (bridge._row("cliner24", job["job_id"])
                                    if bridge.state("cliner24", job["job_id"]) == "awaiting_approval"
                                    else None))
        self.approvals.decide(outbox["approval_id"], "approved")
        done = self.wait(lambda: (self.runtime.get_job("cliner24", job["job_id"])
                                  if self.runtime.get_job("cliner24", job["job_id"])["state"] == "done"
                                  else None))
        self.assertEqual(json.loads(done["result"])["tool_calls"], 1)
        self.assertEqual(self.runtime.message("cliner24", message["message_id"])["status"], "processed")
        replies = [row for row in self.runtime.list_messages("cliner24", "owner")
                   if row["reply_to"] == message["message_id"]]
        self.assertIn("Синтетический результат", replies[0]["body"])
        memory = self.runtime.recall("cliner24", "agent:anna")
        self.assertTrue(any("prepare crm invoice" in row["content"] for row in memory))

    def test_03_emergency_stop_blocks_runner(self):
        self.finance.set_paid_requests(True, 0)
        self.start_and_wait()
        EmergencyShutdown(self.db).trigger()
        blocked = self.wait(lambda: (self.runner.status()
                                     if self.runner.status()["status"] == "blocked" else None))
        self.assertIn("emergency_stop", blocked["last_error"])
        self.runtime.submit("cliner24", "anna", "must wait")
        time.sleep(1)
        queued = [job for job in self.runtime.list_jobs("cliner24", state="queued")
                  if job["goal"] == "must wait"]
        self.assertTrue(queued)

    def test_04_paid_disabled_is_blocked_then_resumes(self):
        status = self.start_and_wait()
        blocked = self.wait(lambda: (self.runner.status()
                                     if self.runner.status()["status"] == "blocked" else None))
        self.assertEqual(blocked["last_error"], "paid_requests_disabled")
        self.finance.set_paid_requests(True, 0)
        running = self.wait(lambda: (self.runner.status()
                                     if self.runner.status()["status"] == "running" else None))
        self.assertTrue(running["live"])

    def test_06_real_mode_without_key_is_blocked(self):
        from src.provider_catalog import ProviderCatalog
        catalog = ProviderCatalog(self.db)
        catalog.update_provider("provider", name="Provider",
                                protocol="openai_compatible",
                                base_url="https://api.deepseek.com",
                                daily_limit_kopecks=100000,
                                individual_limit_kopecks=100000)
        catalog.set_verified("model", "m1", True)
        catalog.set_model_state("m1", active=True)
        catalog.set_verified("provider", "provider", True)
        catalog.set_provider_state("provider", active=True)
        self.finance.set_paid_requests(True, 0)
        self.runner.start("cliner24", auto_recover=True, mode="real")
        blocked = self.wait(lambda: (self.runner.status()
                                     if self.runner.status()["status"] == "blocked" else None))
        self.assertEqual(blocked["mode"], "real")
        self.assertEqual(blocked["last_error"], "api_key_absent")

    def test_07_windowless_interpreter(self):
        if os.name == "nt":
            self.assertEqual(runner_interpreter().name.lower(), "pythonw.exe")

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_08_real_mode_with_key_starts(self):
        from src.provider_catalog import ProviderCatalog
        from src.secret_store import SecretStore
        catalog = ProviderCatalog(self.db)
        catalog.update_provider("provider", name="Provider",
                                protocol="openai_compatible",
                                base_url="https://api.deepseek.com",
                                daily_limit_kopecks=100000,
                                individual_limit_kopecks=100000)
        catalog.update_model("m1", name="Model", api_model_id="deepseek-chat",
                             complexity_level="L3", context_window_tokens=65536,
                             max_output_tokens=8192,
                             capabilities=("tools", "streaming"))
        catalog.set_tariff("m1", (1, 2, 0, 0, 0), "1")
        catalog.set_verified("model", "m1", True)
        catalog.set_model_state("m1", active=True)
        catalog.set_verified("provider", "provider", True)
        catalog.set_provider_state("provider", active=True)
        SecretStore("dpapi", db=self.db, directory=self.root / "key-vault").save_secret(
            "provider", "sk-test-runner-real-key")
        self.finance.set_paid_requests(True, 0)
        self.runner.start("cliner24", auto_recover=True, mode="real")
        status = self.wait(lambda: (self.runner.status()
                                    if self.runner.status()["live"] else None))
        self.assertEqual(status["mode"], "real")
        self.assertEqual(status["status"], "running", status)
        self.assertIsNone(status["last_error"])
        self.assertTrue(status["db_exists"])
        first_pid = status["pid"]
        self.runner.restart("cliner24", auto_recover=True, mode="real", timeout=20)
        restarted = self.wait(lambda: (self.runner.status()
                                       if self.runner.status()["live"] else None))
        self.assertNotEqual(restarted["pid"], first_pid)
        self.assertEqual(restarted["status"], "running")

    def test_05_restart(self):
        self.finance.set_paid_requests(True, 0)
        first = self.start_and_wait()
        self.runner.restart("cliner24", auto_recover=True, timeout=20)
        restarted = self.wait(lambda: (self.runner.status()
                                       if self.runner.status()["live"] else None))
        self.assertNotEqual(restarted["pid"], first["pid"])
        self.pid = restarted["pid"]


if __name__ == "__main__":
    unittest.main()
