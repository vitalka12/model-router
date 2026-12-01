import tempfile
import unittest
from pathlib import Path

from src.agent_executor import AgentExecutor
from src.agent_finance import AgentFinanceBridge
from src.agent_runtime import AgentRuntime
from src.approval import ApprovalGateway
from src.database import DatabaseManager
from src.finance import FinanceController
from src.provider_catalog import ProviderCatalog


class ExecutorFinanceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = DatabaseManager(str(self.root / "router.sqlite3"))
        self.db.initialize(110000)
        self.finance = FinanceController(self.db, 110000)
        self.finance.set_paid_requests(True, 0)
        catalog = ProviderCatalog(self.db)
        catalog.add_provider("provider", "Provider", "builtin")
        catalog.set_verified("provider", "provider", True)
        catalog.set_provider_state("provider", active=True)
        catalog.add_model("m1", "provider", "Model", "api", "L1")
        catalog.set_verified("model", "m1", True)
        catalog.set_model_state("m1", active=True)
        self.gateway = ApprovalGateway(self.db, self.finance)
        self.bridge = AgentFinanceBridge(self.root, self.gateway, self.finance)
        self.bridge.initialize()
        self.runtime = AgentRuntime(self.root / "runtime", clock=lambda: 1000)
        self.runtime.initialize()
        self.runtime.register_agent("anna", "cliner24", "director",
                                    models=("m1",), tools=("crm",), budget_kopecks=1000)
        self.job = self.runtime.submit("cliner24", "anna", "synthetic job")
        self.approval = None

    def provisioner(self, project, job, agent, model_id):
        task_id, attempt_id = "task-" + job["job_id"], "att-" + job["job_id"]
        with self.db.transaction() as c:
            c.execute("INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) VALUES (?, 'h', ?)",
                      (task_id, self.db._moscow_date_from_utc(self.db._now_utc())))
            c.execute("INSERT INTO task_attempts(attempt_id,task_id,model_id,provider_id) VALUES (?,?, 'm1','provider')",
                      (attempt_id, task_id))
        approval = self.gateway.create(task_id=task_id, attempt_id=attempt_id,
                                       provider_id="provider", model_id="m1",
                                       request_bytes=b"syn", max_cost_kopecks=100)
        self.gateway.submit(approval)
        self.approval = approval
        return {"task_id": task_id, "attempt_id": attempt_id, "approval_id": approval,
                "request_bytes": b"syn", "max_cost_kopecks": 100}

    def test_owner_approval_then_execution(self):
        executor = AgentExecutor(
            self.runtime, lambda *_: {"text": "ok", "cost_kopecks": 10},
            financial=self.bridge, provisioner=self.provisioner,
            cost_estimator=lambda *_: 100,
        )
        self.assertIsNone(executor.run_once("cliner24", "anna"))
        self.assertEqual(self.runtime.get_job("cliner24", self.job["job_id"])["state"], "waiting")
        self.assertEqual(self.gateway.decide(self.approval, "approved"), "approved")
        self.runtime.resume_waiting("cliner24", self.job["job_id"])
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["cost_kopecks"], 10)
        self.assertEqual(self.bridge.state("cliner24", self.job["job_id"]), "settled")

    def test_employee_cannot_approve_its_own_spend(self):
        """Only the owner-facing gateway can decide; the runtime and Anna expose no approval path."""
        executor = AgentExecutor(
            self.runtime, lambda *_: {"text": "never", "cost_kopecks": 10},
            financial=self.bridge, provisioner=self.provisioner,
            cost_estimator=lambda *_: 100,
        )
        for _ in range(3):  # repeated attempts cannot move a waiting job
            self.assertIsNone(executor.run_once("cliner24", "anna"))
        self.assertEqual(self.runtime.get_job("cliner24", self.job["job_id"])["state"],
                         "waiting")
        self.assertEqual(self.gateway.get_approval_status(self.approval)["status"],
                         "pending")
        for name in ("approve", "decide", "confirm_spending", "set_budget"):
            self.assertFalse(hasattr(self.runtime, name))
        from src.agent_toolbox import TEAM_TOOL_NAMES

        self.assertFalse({"approve", "decide", "confirm_spending"} & set(TEAM_TOOL_NAMES))


    def test_step_budget_cannot_exceed_approval(self):
        executor = AgentExecutor(
            self.runtime,
            lambda *_, **kw: ({"text": "tool", "tool": {"name": "crm", "arguments": {}},
                               "cost_kopecks": 60} if not kw.get("context")
                              else {"text": "done", "cost_kopecks": 60}),
            tool_executor=lambda n, a: {"ok": True},
            financial=self.bridge, provisioner=self.provisioner,
            cost_estimator=lambda *_: 100,
        )
        self.assertIsNone(executor.run_once("cliner24", "anna"))
        self.gateway.decide(self.approval, "approved")
        self.runtime.resume_waiting("cliner24", self.job["job_id"])
        done = executor.run_once("cliner24", "anna")
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "failed")
        self.assertEqual(self.bridge.state("cliner24", self.job["job_id"]), "uncertain")

    def test_interrupted_dispatch_is_never_resent(self):
        context = self.provisioner("cliner24", self.job,
                                   self.runtime.get_agent("cliner24", "anna"), "m1")
        self.gateway.decide(context["approval_id"], "approved")
        row = self.bridge.prepare("cliner24", self.job["job_id"], **context)
        self.assertEqual(row["state"], "reserved")
        self.assertTrue(self.bridge.dispatch("cliner24", self.job["job_id"],
                                             context["request_bytes"]))
        calls = []
        executor = AgentExecutor(
            self.runtime, lambda *_, **kw: calls.append(kw) or {"text": "duplicate"},
            financial=self.bridge, provisioner=self.provisioner,
        )
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["error"], "financial_uncertain_previous_attempt")
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "failed")
        self.assertEqual(calls, [])
        self.assertEqual(self.bridge.state("cliner24", self.job["job_id"]), "uncertain")

    def test_actual_cost_over_estimate_is_financial_incident(self):
        executor = AgentExecutor(
            self.runtime, lambda *_: {"text": "done", "cost_kopecks": 100},
            financial=self.bridge, provisioner=self.provisioner,
            cost_estimator=lambda *_: 50,
        )
        self.assertIsNone(executor.run_once("cliner24", "anna"))
        self.gateway.decide(self.approval, "approved")
        self.runtime.resume_waiting("cliner24", self.job["job_id"])
        done = executor.run_once("cliner24", "anna")
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "failed")
        self.assertEqual(self.bridge.state("cliner24", self.job["job_id"]), "uncertain")
        self.assertTrue(self.finance.get_budget()["financial_lock_active"])
        self.assertEqual(self.finance.check_budget(1)["reason"], "financial_lock")
