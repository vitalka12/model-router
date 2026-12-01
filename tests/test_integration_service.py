"""Universal gateway service over Agent Runtime: isolation, lease, idempotency."""

from contextlib import closing
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from src.agent_runtime import AgentRuntime
from src.database import DatabaseManager
from src.finance import FinanceController
from src.integration_gateway import GatewayDenied, GatewayError, IntegrationGateway, sign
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
            scopes=("task.create", "task.read", "task.claim", "task.result",
                    "employee.manage"),
            budget_kopecks=100, memory_scope="other:private")
        self.runtime = AgentRuntime(self.root / "agents")
        self.runtime.initialize()
        self.service = GatewayService(
            self.gateway, runtime=self.runtime, catalog=self.catalog,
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

    def employee(self, project="cliner24", secret=None, **overrides):
        body = {"agent_id": "anna", "role": "Главный ИИ-диспетчер",
                "models": ["m1"], "tools": ["crm"],
                "scopes": ["job.submit", "job.delegate", "memory.read.own",
                           "memory.write.own"],
                "budget_kopecks": 100, **overrides}
        return self.call("/v1/employees", body, project=project, secret=secret)

    def create(self, **overrides):
        body = {"agent_id": "anna", "goal": "prepare crm report", **overrides}
        return self.call("/v1/tasks", body)["task"]

    def claim(self, **overrides):
        body = {"agent_id": "anna", **overrides}
        return self.call("/v1/tasks/claim", body)

    def expire_job(self, job_id):
        with closing(sqlite3.connect(self.runtime.path)) as connection, connection:
            connection.execute("UPDATE jobs SET lease_until=0 WHERE job_id=?", (job_id,))

    def test_01_status_catalog_estimate(self):
        status = self.call("/v1/status", {})
        self.assertEqual(status["project_id"], "cliner24")
        self.assertEqual(status["budget"]["remaining_kopecks"], 1000)
        self.assertFalse(status["paid_execution"])
        catalog = self.call("/v1/catalog", {})
        self.assertEqual(catalog["models"][0]["model_id"], "m1")
        estimate = self.call("/v1/route/estimate", {
            "goal": "debug the sql test", "tokens": [1000, 100, 0, 0, 0]})
        self.assertEqual(estimate["complexity_level"], "L3")
        self.assertEqual(estimate["recommended_model_id"], "m1")
        self.assertFalse(estimate["execution_allowed"])

    def test_02_create_status_and_isolation(self):
        self.employee()
        task = self.create()
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["agent_id"], "anna")
        self.assertEqual(task["cost_kopecks"], 0)
        # The internal model executor must never consume an external task.
        self.assertIsNone(self.runtime.claim("cliner24", "anna"))
        self.assertEqual(self.runtime.recover("cliner24", older_than=0), 0)
        seen = self.call("/v1/tasks/status", {"task_id": task["task_id"]})
        self.assertEqual(seen["task"]["task_id"], task["task_id"])
        with self.assertRaises(GatewayDenied):
            self.call("/v1/tasks/status", {"task_id": task["task_id"]},
                      project="other", secret="other-secret-" + "y" * 32)
        listed = self.call("/v1/tasks/list", {})
        self.assertEqual(len(listed["tasks"]), 1)

    def test_03_unknown_employee_and_paid_task_are_denied(self):
        with self.assertRaises(GatewayDenied):
            self.create()
        self.employee()
        with self.assertRaises(GatewayDenied):
            self.create(agent_id="ghost")
        with self.assertRaises(GatewayDenied):
            self.create(max_cost_kopecks=20)

    def test_04_idempotency(self):
        self.employee()
        body = {"agent_id": "anna", "goal": "once", "idempotency_key": "key-1"}
        first = self.call("/v1/tasks", body)
        second = self.call("/v1/tasks", body)
        self.assertEqual(first["task"]["task_id"], second["task"]["task_id"])
        jobs = [job for job in self.runtime.list_jobs("cliner24")
                if job["source"] == "gateway"]
        self.assertEqual(len(jobs), 1)
        with self.assertRaises(GatewayDenied):
            self.call("/v1/tasks", {**body, "goal": "different"})

    def test_05_claim_result_and_lease_token(self):
        self.employee()
        task = self.create()
        claimed = self.claim()
        self.assertEqual(claimed["task"]["task_id"], task["task_id"])
        self.assertEqual(claimed["task"]["status"], "claimed")
        token = claimed["lease_token"]
        self.assertGreaterEqual(token, 1)
        done = self.call("/v1/tasks/result", {
            "task_id": task["task_id"], "status": "done",
            "result": {"text": "ok"}, "lease_token": token})["task"]
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["cost_kopecks"], 0)
        job = self.runtime.get_job("cliner24", task["job_id"])
        self.assertEqual(job["state"], "done")
        memory = self.runtime.list_memory("cliner24", "agent:anna")
        self.assertTrue(any("task-1" in item["content"] or task["task_id"] in item["content"]
                            for item in memory))
        # Repeated result is idempotent and does not change the job.
        again = self.call("/v1/tasks/result", {
            "task_id": task["task_id"], "status": "done",
            "result": {"text": "ok"}, "lease_token": token})["task"]
        self.assertEqual(again["status"], "done")

    def test_06_client_cannot_set_cost(self):
        self.employee()
        task = self.create()
        token = self.claim()["lease_token"]
        with self.assertRaises(GatewayError):
            self.call("/v1/tasks/result", {
                "task_id": task["task_id"], "status": "done",
                "cost_kopecks": 7, "lease_token": token})
        self.assertEqual(self.runtime.get_job("cliner24", task["job_id"])["state"],
                         "running")

    def test_07_expired_lease_fences_the_old_worker(self):
        self.employee()
        task = self.create()
        first = self.claim()
        self.expire_job(task["job_id"])
        second = self.claim()
        self.assertEqual(second["task"]["task_id"], task["task_id"])
        self.assertGreater(second["lease_token"], first["lease_token"])
        with self.assertRaises(GatewayDenied):
            self.call("/v1/tasks/result", {
                "task_id": task["task_id"], "status": "done",
                "lease_token": first["lease_token"]})
        done = self.call("/v1/tasks/result", {
            "task_id": task["task_id"], "status": "done",
            "lease_token": second["lease_token"]})["task"]
        self.assertEqual(done["status"], "done")

    def test_08_recover_requeues_only_expired_gateway_leases(self):
        self.employee()
        task = self.create()
        claimed = self.claim()
        self.assertEqual(self.claim()["task"], None)
        self.expire_job(task["job_id"])
        recovered = self.runtime.recover("cliner24", older_than=0, source="gateway")
        self.assertEqual(recovered, 1)
        job = self.runtime.get_job("cliner24", task["job_id"])
        self.assertEqual(job["state"], "queued")
        again = self.claim()
        self.assertEqual(again["task"]["task_id"], task["task_id"])
        self.assertGreater(again["lease_token"], claimed["lease_token"])

    def test_09_delegation_and_analytics(self):
        self.employee()
        self.employee(agent_id="worker", parent_id="anna", role="Исполнитель",
                      models=["m1"], tools=[], scopes=["job.submit"],
                      budget_kopecks=50)
        parent = self.create()
        child = self.call("/v1/tasks/delegate", {
            "parent_task_id": parent["task_id"], "agent_id": "worker",
            "goal": "crm check"})["task"]
        self.assertEqual(child["parent_task_id"], parent["task_id"])
        analytics = self.call("/v1/analytics", {})
        self.assertEqual(analytics["total"]["count"], 2)
        self.assertEqual(analytics["total"]["cost_kopecks"], 0)
        with self.assertRaises(GatewayDenied):
            self.call("/v1/tasks/delegate", {
                "parent_task_id": parent["task_id"], "agent_id": "anna2",
                "goal": "unknown"})

    def test_10_employees_hierarchy_and_revoke(self):
        anna = self.employee(model_policy={"model_mode": "manual",
                                           "min_quality": 2},
                             instructions="Управляй командой.\nНе меняй свои права.")
        self.assertEqual(anna["employee"]["agent_id"], "anna")
        self.assertEqual(anna["employee"]["policy"]["model_mode"], "manual")
        self.assertEqual(anna["employee"]["instructions"],
                         "Управляй командой.\nНе меняй свои права.")
        child = self.employee(agent_id="worker", parent_id="anna", role="Исполнитель",
                              models=["m1"], tools=[], scopes=["job.submit"],
                              budget_kopecks=50)
        self.assertEqual(child["employee"]["parent_id"], "anna")
        with self.assertRaises(GatewayDenied):
            self.call("/v1/employees", {
                "agent_id": "too-big", "parent_id": "anna", "role": "agent",
                "models": ["other"], "budget_kopecks": 10})
        with self.assertRaises(GatewayDenied):
            self.call("/v1/employees", {
                "agent_id": "scope-big", "parent_id": "anna", "role": "agent",
                "models": ["m1"], "scopes": ["chat.send.project"], "budget_kopecks": 10})
        self.call("/v1/employees/revoke", {"agent_id": "worker"})
        with self.assertRaises(GatewayDenied):
            self.call("/v1/tasks", {"agent_id": "worker", "goal": "blocked"})
        listed = self.call("/v1/employees/list", {})
        self.assertEqual(len(listed["employees"]), 2)

    def test_18_temporary_employee_expiry_is_bounded(self):
        self.employee()
        now = int(time.time())
        with self.assertRaises(GatewayDenied):
            self.employee(agent_id="temp-past", expires_at=now - 10)
        with self.assertRaises(GatewayDenied):
            self.employee(agent_id="temp-far", expires_at=now + 90000)
        created = self.employee(agent_id="temp-ok", expires_at=now + 600)
        self.assertTrue(created["employee"]["temporary"])
        self.assertGreater(created["employee"]["expires_at"], now)

    def test_11_gateway_scope_cannot_be_an_employee_scope(self):
        with self.assertRaises(GatewayError):
            self.employee(scopes=["task.claim"])

    def test_12_loopback_http_round_trip(self):
        import threading
        from clients.integration_client import HTTPTransport, IntegrationClient
        from src.integration_transport import serve_http

        self.employee()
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

    def test_13_missing_scope_is_denied(self):
        with self.assertRaises(GatewayDenied):
            self.call("/v1/analytics", {},
                      project="other", secret="other-secret-" + "y" * 32)
        with self.assertRaises(GatewayDenied):
            self.call("/v1/tasks/delegate", {"parent_task_id": "x", "agent_id": "anna", "goal": "x"},
                      project="other", secret="other-secret-" + "y" * 32)

    def test_19_paid_model_task_uses_router_executor_only(self):
        from src.agent_executor import AgentExecutor

        paid = GatewayService(self.gateway, runtime=self.runtime,
                              paid_execution=True)
        principal = {"project_id": "cliner24", "budget_kopecks": 1000,
                     "scopes": ("task.create", "task.read")}
        paid.create_employee(principal, {
            "agent_id": "anna", "role": "Анна", "models": ["m1"],
            "tools": ["crm"], "scopes": ["job.submit", "memory.write.own"],
            "budget_kopecks": 100})
        task = paid.create_task(principal, {
            "agent_id": "anna", "goal": "анализ", "max_cost_kopecks": 10,
            "tokens": [100, 50, 0, 0, 0]})["task"]
        self.assertEqual(task["kind"], "model")
        # External workers cannot claim or complete a router-executed task.
        self.assertIsNone(paid.claim_task(principal, {"agent_id": "anna"})["task"])
        with self.assertRaises(GatewayDenied):
            paid.complete_task(principal, {
                "task_id": task["task_id"], "status": "done",
                "lease_token": 1, "result": {}})
        executor = AgentExecutor(
            self.runtime,
            lambda model_id, goal, tools: {"text": "итог", "cost_kopecks": 5})
        done = executor.run_once("cliner24", "anna", source="router")
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["cost_kopecks"], 5)
        seen = paid.task_status(principal, {"task_id": task["task_id"]})["task"]
        self.assertEqual(seen["status"], "done")
        self.assertEqual(seen["cost_kopecks"], 5)
        self.assertTrue(paid.status(principal)["paid_execution"])

    def test_21_owner_assertion_is_required_and_single_use(self):
        from src.owner_assertion import OwnerAuthority

        authority = OwnerAuthority(self.root / "owner", clock=lambda: 1000)
        admin = GatewayService(self.gateway, runtime=self.runtime,
                               owner_authority=authority)
        principal = {"project_id": "cliner24", "budget_kopecks": 1000,
                     "scopes": ("employee.manage",)}
        admin.create_employee(principal, {
            "agent_id": "anna", "role": "Анна", "models": ["m1"],
            "tools": [], "scopes": [], "budget_kopecks": 100})
        with self.assertRaises(GatewayDenied):
            admin.admin_action(principal, {"action": "set_budget",
                                           "params": {"agent_id": "anna",
                                                      "budget_kopecks": 200}})
        params = {"agent_id": "anna", "budget_kopecks": 200}
        token = authority.issue("cliner24", "set_budget", params)
        self.assertTrue(admin.admin_action(principal, {
            "action": "set_budget", "params": params, "assertion": token})["applied"])
        self.assertEqual(self.runtime.get_agent("cliner24", "anna")["budget_kopecks"],
                         200)
        with self.assertRaises(GatewayDenied):
            admin.admin_action(principal, {"action": "set_budget", "params": params,
                                           "assertion": token})
        with self.assertRaises(GatewayDenied):
            admin.admin_action(principal, {"action": "set_budget",
                                           "params": {"agent_id": "anna",
                                                      "budget_kopecks": 300},
                                           "assertion": token})

    def test_22_paid_task_external_tool_round_trip(self):
        from src.agent_executor import AgentExecutor

        paid = GatewayService(self.gateway, runtime=self.runtime,
                              paid_execution=True)
        principal = {"project_id": "cliner24", "budget_kopecks": 1000,
                     "scopes": ("task.create", "task.read", "task.claim",
                                "task.result", "employee.manage", "tool.claim",
                                "tool.result")}
        paid.create_employee(principal, {
            "agent_id": "anna", "role": "Анна", "models": ["m1"],
            "tools": ["crm"], "scopes": ["job.submit", "memory.write.own"],
            "budget_kopecks": 100})
        task = paid.create_task(principal, {
            "agent_id": "anna", "goal": "проверь заказ",
            "max_cost_kopecks": 20})["task"]
        calls = []

        def model(model_id, goal, tools, context=None):
            calls.append(context)
            if not context:
                return {"text": "нужен crm", "cost_kopecks": 2,
                        "tool_calls": [{"id": "call-x", "name": "crm",
                                        "arguments": {"order": 1}}]}
            return {"text": "готово", "cost_kopecks": 2}

        executor = AgentExecutor(self.runtime, model, external_tools=("crm",))
        self.assertIsNone(executor.run_once("cliner24", "anna", source="router"))
        self.assertEqual(paid.task_status(principal, {
            "task_id": task["task_id"]})["task"]["status"], "waiting_tool")
        tool = paid.claim_tool(principal, {"agent_id": "anna"})["tool"]
        self.assertEqual(tool["tool"], "crm")
        paid.complete_tool(principal, {
            "request_id": tool["request_id"],
            "lease_token": tool["lease_token"],
            "result": {"found": True}})
        done = executor.run_once("cliner24", "anna", source="router")
        self.assertEqual(done["state"], "done")
        seen = paid.task_status(principal, {"task_id": task["task_id"]})["task"]
        self.assertEqual(seen["status"], "done")
        self.assertEqual(seen["cost_kopecks"], 4)
        self.assertEqual(len(calls), 2)
        with self.assertRaises(GatewayDenied):
            paid.complete_task(principal, {"task_id": task["task_id"],
                                           "status": "done", "lease_token": 1})

    def test_20_paid_execution_is_disabled_by_default(self):
        principal = {"project_id": "cliner24", "budget_kopecks": 1000,
                     "scopes": ("task.create", "task.read")}
        with self.assertRaises(GatewayDenied):
            self.service.create_task(principal, {
                "agent_id": "anna", "goal": "анализ",
                "max_cost_kopecks": 10})

    def test_17_crash_between_link_and_job_is_recovered(self):
        self.employee()
        task = self.create()
        with closing(sqlite3.connect(self.runtime.path)) as connection, connection:
            connection.execute("DELETE FROM jobs WHERE job_id=?", (task["job_id"],))
        seen = self.call("/v1/tasks/status", {"task_id": task["task_id"]})
        self.assertEqual(seen["task"]["status"], "queued")
        claimed = self.claim()
        self.assertEqual(claimed["task"]["task_id"], task["task_id"])
        done = self.call("/v1/tasks/result", {
            "task_id": task["task_id"], "status": "done",
            "lease_token": claimed["lease_token"], "result": {"ok": True}})
        self.assertEqual(done["task"]["status"], "done")

    def test_15_concurrent_claim_has_one_winner(self):
        from concurrent.futures import ThreadPoolExecutor
        self.employee()
        task = self.create()
        principal = {"project_id": "cliner24"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda _: self.service.claim_task(principal, {"agent_id": "anna"}),
                range(2)))
        winners = [item for item in results if item["task"] is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0]["task"]["task_id"], task["task_id"])
        self.assertEqual(self.runtime.get_job("cliner24", task["job_id"])["state"],
                         "running")

    def test_16_emergency_stop_blocks_new_work_but_not_results(self):
        class Shutdown:
            stopped = False

            def is_stopped(self):
                return self.stopped

        shutdown = Shutdown()
        self.service.shutdown = shutdown
        self.employee()
        task = self.create()
        token = self.claim()["lease_token"]
        shutdown.stopped = True
        principal = {"project_id": "cliner24"}
        with self.assertRaises(GatewayDenied):
            self.service.create_task(principal, {"agent_id": "anna", "goal": "x"})
        with self.assertRaises(GatewayDenied):
            self.service.claim_task(principal, {"agent_id": "anna"})
        # A task already in flight can still return its result, so the queue
        # is not left stuck when AI is stopped.
        done = self.service.complete_task(principal, {
            "task_id": task["task_id"], "status": "done",
            "lease_token": token, "result": {"ok": True}})
        self.assertEqual(done["task"]["status"], "done")

    def test_14_replay_and_project_substitution_are_denied(self):
        body = {"agent_id": "anna", "goal": "replay"}
        _data, digest = canonical_body(body)
        timestamp = int(time.time())
        nonce = "a" * 32
        envelope = {
            "version": 1, "project_id": "cliner24", "method": "POST",
            "path": "/v1/tasks", "timestamp": timestamp, "nonce": nonce,
            "body": body, "body_sha256": digest,
            "signature": sign(self.secret, project_id="cliner24", method="POST",
                              path="/v1/tasks", timestamp=timestamp, nonce=nonce,
                              body_sha256=digest),
        }
        self.employee()
        self.endpoint.handle(envelope)
        with self.assertRaises(GatewayDenied):
            self.endpoint.handle(envelope)
        # A signature for cliner24 cannot be replayed under another project.
        envelope = {**envelope, "project_id": "other", "nonce": "b" * 32}
        with self.assertRaises(GatewayDenied):
            self.endpoint.handle(envelope)


if __name__ == "__main__":
    unittest.main()
