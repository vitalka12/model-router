"""Synthetic end-to-end acceptance for Anna's team in two projects.

No provider, network call or real key is used. Financial operations go through
the existing simulation ApprovalGateway and FinanceController.
"""

import json
import tempfile
import unittest
from pathlib import Path

from src.agent_executor import AgentExecutor
from src.agent_finance import AgentFinanceBridge
from src.agent_permissions import PermissionDenied
from src.anna_tools import AnnaTools
from src.approval import ApprovalGateway
from src.database import DatabaseManager
from src.employee_service import EmployeeService
from src.finance import FinanceController
from src.provider_catalog import ProviderCatalog
from src.integration_gateway import GatewayDenied, IntegrationGateway, sign


class AcceptanceFlowTests(unittest.TestCase):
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
        self.approvals = ApprovalGateway(self.db, self.finance)
        self.bridge = AgentFinanceBridge(self.root / "bridge", self.approvals, self.finance)
        self.bridge.initialize()
        self.service = EmployeeService(self.root / "runtime", max_parallel=2)
        self.runtime = self.service.runtime
        self.runtime.register_agent("anna", "cliner24", "director",
                                    models=("m1",), tools=("crm",), budget_kopecks=1000)
        self.runtime.register_agent("worker", "cliner24", "agent", actor="anna",
                                    parent_id="anna", models=("m1",), tools=("crm",),
                                    budget_kopecks=300)
        self.runtime.register_agent("anna", "beta", "director",
                                    models=("m1",), tools=(), budget_kopecks=200)
        self.anna = AnnaTools(self.runtime)
        self.pending = {}

    def provisioner(self, project, job, agent, model_id):
        suffix = job["job_id"]
        task_id, attempt_id = "task-" + suffix, "att-" + suffix
        with self.db.transaction() as c:
            c.execute("INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) VALUES (?, 'h', ?)",
                      (task_id, self.db._moscow_date_from_utc(self.db._now_utc())))
            c.execute("INSERT INTO task_attempts(attempt_id,task_id,model_id,provider_id) "
                      "VALUES (?,?, 'm1','provider')", (attempt_id, task_id))
        approval = self.approvals.create(task_id=task_id, attempt_id=attempt_id,
                                         provider_id="provider", model_id="m1",
                                         request_bytes=b"e2e", max_cost_kopecks=100)
        self.approvals.submit(approval)
        self.pending[job["job_id"]] = approval
        return {"task_id": task_id, "attempt_id": attempt_id, "approval_id": approval,
                "request_bytes": b"e2e", "max_cost_kopecks": 100}

    def approve(self, approval, decision="approved"):
        return self.approvals.decide(approval, decision)

    def executor(self, final_text="report ready"):
        def model(model_id, goal, tools, context=None):
            if context is None and "crm" in tools and "gather" in goal:
                return {"text": "need crm", "tool": {"name": "crm", "arguments": {}},
                        "cost_kopecks": 10, "tokens": {"input": 20, "output": 5}}
            return {"text": final_text, "cost_kopecks": 10,
                    "tokens": {"input": 30, "output": 10}}

        return AgentExecutor(self.runtime, model,
                             tool_executor=lambda name, arguments: {"ok": True},
                             financial=self.bridge, provisioner=self.provisioner,
                             cost_estimator=lambda *_: 50,
                             context_builder=self.service.context_builder)

    def run_job(self, project, agent_id, job_id, decision="approved"):
        """First pass waits for owner approval; second executes after decision."""
        executor = self.executor()
        self.assertIsNone(executor.run_once(project, agent_id))
        self.assertEqual(self.runtime.get_job(project, job_id)["state"], "waiting")
        self.approve(self.pending[job_id], decision)
        self.runtime.resume_waiting(project, job_id)
        return executor.run_once(project, agent_id)

    def test_full_team_cycle_and_isolation(self):
        message = self.runtime.send_message("cliner24", "owner", "anna", "prepare client report")
        job = self.service.create_task_from_message("cliner24", message["message_id"])
        done = self.run_job("cliner24", "anna", job["job_id"])
        self.assertEqual(done["job_id"], job["job_id"])
        self.assertEqual(done["state"], "done")
        self.assertEqual(self.bridge.state("cliner24", job["job_id"]), "settled")
        self.assertEqual(self.approvals.get_approval_status(
            self.pending[job["job_id"]])["status"], "used")
        self.assertEqual(self.runtime.message("cliner24", message["message_id"])["status"], "processed")
        replies = [row for row in self.runtime.list_messages("cliner24", "owner")
                   if row["reply_to"] == message["message_id"]]
        self.assertEqual(replies[0]["body"], "report ready")
        anna_memory = self.runtime.recall("cliner24", "agent:anna")
        self.assertTrue(any("prepare client report =>" in row["content"] for row in anna_memory))

        delegated = self.anna.assign_task("cliner24", "worker", "gather crm data",
                                          parent_job=job["job_id"])
        done = self.run_job("cliner24", "worker", delegated["job_id"])
        self.assertEqual(done["state"], "done")
        view = self.service.status("cliner24")
        self.assertTrue(any(item["job_id"] == delegated["job_id"] for item in view["delegations"]))
        self.assertTrue(any(item["job_id"] == delegated["job_id"] for item in view["tool_history"]))
        stats = {row["agent_id"]: row for row in view["stats"]}
        self.assertEqual(stats["anna"]["tokens"], 40)
        self.assertEqual(stats["worker"]["tokens"], 65)
        self.assertGreater(stats["anna"]["cost_kopecks"], 0)
        model_stats = {row["model_id"]: row for row in view["model_stats"]}
        self.assertEqual(model_stats["m1"]["cost_kopecks"], 30)
        self.assertEqual(model_stats["m1"]["tokens"], 105)

        group = self.runtime.send_message("cliner24", "anna", "group", "team status")
        self.assertTrue(any(row["message_id"] == group["message_id"]
                            for row in self.runtime.list_messages("cliner24", "worker")))
        with self.assertRaises(PermissionDenied):
            self.runtime.recall("cliner24", "agent:anna", actor="worker")
        with self.assertRaises(PermissionDenied):
            self.runtime.remember("cliner24", "agent:anna", "forged", actor="worker")

        beta_memory = self.runtime.recall("beta", "agent:anna")
        self.assertFalse(any("prepare client report" in row["content"] for row in beta_memory))
        self.assertEqual(self.runtime.list_jobs("beta"), [])
        self.assertEqual(self.runtime.list_messages("beta"), [])
        with self.assertRaises(Exception):
            self.runtime.send_message("beta", "anna", "worker", "cross project")

    def test_financial_denial_and_revocation(self):
        message = self.runtime.send_message("cliner24", "owner", "anna", "paid task")
        job = self.service.create_task_from_message("cliner24", message["message_id"])
        executor = self.executor()
        self.assertIsNone(executor.run_once("cliner24", "anna"))
        self.approve(self.pending[job["job_id"]], "rejected")
        self.runtime.resume_waiting("cliner24", job["job_id"])
        done = executor.run_once("cliner24", "anna")
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "failed")
        self.assertEqual(done["error"], "FinanceBridgeError")
        self.assertEqual(self.finance.get_budget()["spent_kopecks"], 0)

        self.runtime.set_status("cliner24", "worker", False)
        self.runtime.submit("cliner24", "anna", "second task")
        self.assertIsNone(executor.run_once("cliner24", "worker"))
        self.assertEqual(self.runtime.list_jobs("cliner24", state="running"), [])

    def test_integration_gateway_projects_are_isolated(self):
        gateway = IntegrationGateway(self.root / "gateway", clock=lambda: 1000)
        gateway.initialize()
        alpha = "alpha-secret-" + "a" * 32
        beta = "beta-secret-" + "b" * 32
        gateway.register("cliner24", "CLINER24.RU", alpha, scopes=("status.read",),
                         budget_kopecks=1000, memory_scope="cliner24:shared")
        gateway.register("beta", "Beta", beta, scopes=("status.read",),
                         budget_kopecks=500, memory_scope="beta:shared")
        import hashlib
        body = json.dumps({"check": True}, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(body.encode()).hexdigest()
        signature = sign(alpha, project_id="cliner24", method="POST", path="/v1/status",
                         timestamp=1000, nonce="a1" * 16, body_sha256=digest)
        principal = gateway.authorize("cliner24", method="POST", path="/v1/status",
                                      timestamp=1000, nonce="a1" * 16,
                                      body_sha256=digest, signature=signature,
                                      required_scope="status.read")
        self.assertEqual(principal["memory_scope"], "cliner24:shared")
        with self.assertRaises(GatewayDenied):
            gateway.authorize("beta", method="POST", path="/v1/status",
                              timestamp=1000, nonce="b1" * 16,
                              body_sha256=digest, signature=signature,
                              required_scope="status.read")
        gateway.set_active("cliner24", False)
        with self.assertRaises(GatewayDenied):
            gateway.authorize("cliner24", method="POST", path="/v1/status",
                              timestamp=1000, nonce="a2" * 16,
                              body_sha256=digest, signature=signature,
                              required_scope="status.read")


if __name__ == "__main__":
    unittest.main()
