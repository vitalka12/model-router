"""Universal gateway service: isolation, idempotency, budget, delegation."""

import json
import tempfile
import time
import unittest
from pathlib import Path

from src.database import DatabaseManager
from src.finance import FinanceController
from src.integration_gateway import GatewayDenied, IntegrationGateway, sign
from src.integration_service import GatewayService
from src.integration_transport import IntegrationEndpoint, canonical_body
from src.provider_catalog import ProviderCatalog
from src.router import TaskRouter


class GatewayServiceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = DatabaseManager(str(self.root / "router.sqlite3"))
        self.db.initialize(110000)
        self.finance = FinanceController(self.db, 110000)
        self.finance.set_paid_requests(True, self.finance.paid_requests_state()["revision"])
        self.catalog = ProviderCatalog(self.db)
        self.catalog.add_provider("provider", "Provider", "builtin")
        self.catalog.update_provider("provider", name="Provider", protocol="builtin",
                                     daily_limit_kopecks=100000,
                                     individual_limit_kopecks=100000)
        self.catalog.set_verified("provider", "provider", True)
        self.catalog.set_provider_state("provider", active=True)
        self.catalog.add_model("m1", "provider", "Model", "api", "L3",
                               context_window_tokens=65536, max_output_tokens=8192)
        self.catalog.set_tariff("m1", (1, 2, 0, 0, 0), "1")
        self.catalog.set_verified("model", "m1", True)
        self.catalog.set_model_state("m1", active=True)
        self.secret = "service-secret-" + "x" * 32
        self.gateway = IntegrationGateway(self.root / "integration")
        self.gateway.initialize()
        self.gateway.register(
            "cliner24", "CLINER24.RU", self.secret,
            scopes=("status.read", "catalog.read", "route.estimate", "task.create",
                    "task.read", "task.claim", "task.result", "task.delegate",
                    "employee.manage", "analytics.read"),
            budget_kopecks=1000, memory_scope="cliner24:shared")
        self.gateway.register(
            "other", "Other", "other-secret-" + "y" * 32,
            scopes=("task.create", "task.read", "task.claim", "task.result"),
            budget_kopecks=100, memory_scope="other:private")
        self.service = GatewayService(
            self.gateway, catalog=self.catalog,
            router=TaskRouter(None, self.finance))
        self.endpoint = IntegrationEndpoint(self.gateway)
        self.service.register(self.endpoint)
        self.nonce = 0

    def call(self, path, body, project="cliner24", secret=None):
        self.nonce += 1
        nonce = f"{self.nonce:032x}"
        _data, digest = canonical_body(body)
        timestamp = int(time.time())
        signature = sign(secret or self.secret, project_id=project, method="POST",
                         path=path, timestamp=timestamp, nonce=nonce,
                         body_sha256=digest)
        return self.endpoint.handle({
            "version": 1, "project_id": project, "method": "POST", "path": path,
            "timestamp": timestamp, "nonce": nonce, "body": body,
            "body_sha256": digest, "signature": signature,
        })["result"]

    def create(self, **overrides):
        body = {"agent_id": "anna", "goal": "prepare crm report",
                "max_cost_kopecks": 20, **overrides}
        return self.call("/v1/tasks", body)["task"]

    def test_01_status_catalog_estimate(self):
        status = self.call("/v1/status", {})
        self.assertEqual(status["project_id"], "cliner24")
        self.assertEqual(status["budget"]["remaining_kopecks"], 1000)
        catalog = self.call("/v1/catalog", {})
        self.assertEqual(catalog["models"][0]["model_id"], "m1")
        estimate = self.call("/v1/route/estimate", {
            "goal": "debug the sql test", "tokens": [1000, 100, 0, 0, 0]})
        self.assertEqual(estimate["complexity_level"], "L3")
        self.assertEqual(estimate["recommended_model_id"], "m1")
        self.assertFalse(estimate["execution_allowed"])

    def test_02_create_status_and_isolation(self):
        task = self.create()
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["agent_id"], "anna")
        seen = self.call("/v1/tasks/status", {"task_id": task["task_id"]})
        self.assertEqual(seen["task"]["task_id"], task["task_id"])
        with self.assertRaises(GatewayDenied):
            self.call("/v1/tasks/status", {"task_id": task["task_id"]},
                      project="other", secret="other-secret-" + "y" * 32)
        listed = self.call("/v1/tasks/list", {})
        self.assertEqual(len(listed["tasks"]), 1)

    def test_03_idempotency(self):
        body = {"agent_id": "anna", "goal": "once", "idempotency_key": "key-1"}
        first = self.call("/v1/tasks", body)
        second = self.call("/v1/tasks", body)
        self.assertEqual(first["task"]["task_id"], second["task"]["task_id"])
        with self.assertRaises(GatewayDenied):
            self.call("/v1/tasks", {**body, "goal": "different"})

    def test_04_claim_complete_budget(self):
        task = self.create(max_cost_kopecks=20)
        claimed = self.call("/v1/tasks/claim", {"agent_id": "anna"})["task"]
        self.assertEqual(claimed["task_id"], task["task_id"])
        self.assertEqual(self.gateway.budget_status("cliner24")["remaining_kopecks"], 980)
        done = self.call("/v1/tasks/result", {
            "task_id": task["task_id"], "status": "done",
            "result": {"text": "ok"}, "cost_kopecks": 7})["task"]
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["cost_kopecks"], 7)
        self.assertEqual(self.gateway.budget_status("cliner24")["remaining_kopecks"], 993)
        with self.assertRaises(GatewayDenied):
            self.call("/v1/tasks/result", {
                "task_id": task["task_id"], "status": "done"})

    def test_09_expired_lease_is_recovered_without_double_reserve(self):
        import sqlite3
        from contextlib import closing
        task = self.create(max_cost_kopecks=20)
        first = self.call("/v1/tasks/claim", {"agent_id": "anna"})["task"]
        self.assertEqual(first["task_id"], task["task_id"])
        self.assertEqual(self.gateway.budget_status("cliner24")["remaining_kopecks"], 980)
        with closing(sqlite3.connect(self.service.path)) as connection, connection:
            connection.execute("UPDATE tasks SET lease_until=0 WHERE task_id=?",
                               (task["task_id"],))
        again = self.call("/v1/tasks/claim", {"agent_id": "anna"})["task"]
        self.assertEqual(again["task_id"], task["task_id"])
        self.assertEqual(self.gateway.budget_status("cliner24")["remaining_kopecks"], 980)
        self.call("/v1/tasks/result", {"task_id": task["task_id"],
                                       "status": "done", "cost_kopecks": 5})
        self.assertEqual(self.gateway.budget_status("cliner24")["remaining_kopecks"], 995)

    def test_05_delegation_and_analytics(self):
        parent = self.create()
        child = self.call("/v1/tasks/delegate", {
            "parent_task_id": parent["task_id"], "agent_id": "worker",
            "goal": "crm check", "max_cost_kopecks": 5})["task"]
        self.assertEqual(child["parent_task_id"], parent["task_id"])
        analytics = self.call("/v1/analytics", {})
        self.assertEqual(analytics["total"]["count"], 2)

    def test_06_employees_hierarchy_and_revoke(self):
        anna = self.call("/v1/employees", {
            "agent_id": "anna", "role": "director", "models": ["m1"],
            "tools": ["crm"], "scopes": ["task.claim"], "budget_kopecks": 100})
        self.assertEqual(anna["employee"]["agent_id"], "anna")
        child = self.call("/v1/employees", {
            "agent_id": "worker", "parent_id": "anna", "role": "agent",
            "models": ["m1"], "tools": [], "scopes": [], "budget_kopecks": 50})
        self.assertEqual(child["employee"]["parent_id"], "anna")
        with self.assertRaises(GatewayDenied):
            self.call("/v1/employees", {
                "agent_id": "too-big", "parent_id": "anna", "role": "agent",
                "models": ["other"], "budget_kopecks": 10})
        self.call("/v1/employees/revoke", {"agent_id": "worker"})
        with self.assertRaises(GatewayDenied):
            self.call("/v1/tasks", {"agent_id": "worker", "goal": "blocked"})
        listed = self.call("/v1/employees/list", {})
        self.assertEqual(len(listed["employees"]), 2)

    def test_08_loopback_http_round_trip(self):
        import threading
        from clients.integration_client import HTTPTransport, IntegrationClient
        from src.integration_transport import serve_http

        server = serve_http(self.endpoint, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = IntegrationClient(
                "cliner24", self.secret,
                HTTPTransport("http://127.0.0.1:%d" % server.server_address[1]))
            status, result = client.call("/v1/status", {})
            self.assertEqual(status, 200)
            self.assertTrue(result["ok"])
            self.assertEqual(result["result"]["project_id"], "cliner24")
            status, result = client.call("/v1/tasks", {
                "agent_id": "anna", "goal": "http task"})
            self.assertEqual(status, 200)
            self.assertEqual(result["result"]["task"]["status"], "queued")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)

    def test_07_missing_scope_is_denied(self):
        with self.assertRaises(GatewayDenied):
            self.call("/v1/employees", {"agent_id": "anna", "role": "director"},
                      project="other", secret="other-secret-" + "y" * 32)
        with self.assertRaises(GatewayDenied):
            self.call("/v1/tasks/delegate", {"parent_task_id": "x", "agent_id": "anna", "goal": "x"},
                      project="other", secret="other-secret-" + "y" * 32)


if __name__ == "__main__":
    unittest.main()
