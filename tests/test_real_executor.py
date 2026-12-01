import tempfile
import unittest
from pathlib import Path

from src.agent_executor import AgentExecutor
from src.agent_finance import AgentFinanceBridge
from src.agent_runtime import AgentRuntime
from src.agent_toolbox import AgentToolbox
from src.agent_runner import RunnerProvisioner
from src.approval import ApprovalGateway
from src.database import DatabaseManager
from src.finance import FinanceController
from src.production_model import ProductionModel, make_cost_estimator
from src.provider_catalog import ProviderCatalog
from tests.test_openai_compat import Simulator


class FakeStore:
    def get_secret(self, provider_id):
        return "sk-test"

    def provider_key_status(self, provider_id):
        return {"status": "present"}


class RealExecutorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = DatabaseManager(str(self.root / "router.sqlite3"))
        self.db.initialize(110000)
        self.finance = FinanceController(self.db, 110000)
        self.finance.set_paid_requests(True, 0)
        self.catalog = ProviderCatalog(self.db)
        self.catalog.add_provider("deepseek", "DeepSeek", "openai_compatible",
                                  "https://api.deepseek.com")
        self.catalog.update_provider("deepseek", name="DeepSeek",
                                     protocol="openai_compatible",
                                     base_url="https://api.deepseek.com",
                                     daily_limit_kopecks=100000,
                                     individual_limit_kopecks=100000)
        self.catalog.add_model("deepseek-chat", "deepseek", "DeepSeek Chat",
                               "deepseek-chat", "L3", context_window_tokens=65536,
                               max_output_tokens=8192,
                               capabilities=("tools", "streaming"))
        self.catalog.set_tariff("deepseek-chat", (1, 2, 0, 0, 0), "1")
        self.catalog.set_verified("model", "deepseek-chat", True)
        self.catalog.set_model_state("deepseek-chat", active=True)
        self.catalog.set_verified("provider", "deepseek", True)
        self.catalog.set_provider_state("deepseek", active=True)
        with self.db.transaction() as c:
            c.execute("INSERT INTO provider_api_keys(provider_id,encrypted_key_reference) "
                      "VALUES('deepseek',?)", ("a" * 32,))
        self.approvals = ApprovalGateway(self.db, self.finance)
        self.bridge = AgentFinanceBridge(self.root / "bridge", self.approvals, self.finance)
        self.bridge.initialize()
        self.runtime = AgentRuntime(self.root / "runtime", clock=lambda: 1000)
        self.runtime.initialize()
        self.runtime.register_agent("anna", "cliner24", "director",
                                    models=("deepseek-chat",), tools=("crm",),
                                    budget_kopecks=1000)
        self.runtime.register_agent("worker", "cliner24", "agent", actor="anna",
                                    parent_id="anna", models=("deepseek-chat",),
                                    tools=("crm",), budget_kopecks=200)
        self.simulator = None

    def tearDown(self):
        if self.simulator is not None:
            self.simulator.close()

    def executor(self, responses, *, external=None, tools=("crm",)):
        self.simulator = Simulator(responses)
        store = FakeStore()
        toolbox = AgentToolbox(self.runtime, external=external, external_schemas={
            "crm": {"type": "function", "function": {
                "name": "crm", "description": "CRM", "parameters": {"type": "object"}}},
            "disable_anna": {"type": "function", "function": {
                "name": "disable_anna", "description": "revoke",
                "parameters": {"type": "object"}}},
        })
        model = ProductionModel(self.catalog, store, toolbox,
                                exchange_factory=lambda endpoint: self.simulator.exchange,
                                max_tokens=1024)
        estimator = make_cost_estimator(self.catalog)
        provisioner = RunnerProvisioner(self.db, self.catalog, self.approvals,
                                        estimator=estimator)
        return AgentExecutor(self.runtime, model, tool_executor=toolbox,
                             financial=self.bridge, provisioner=provisioner,
                             cost_estimator=estimator, max_steps=5)

    def approve_and_resume(self, executor, job_id, decision="approved"):
        row = self.bridge._row("cliner24", job_id)
        self.approvals.decide(row["approval_id"], decision)
        self.runtime.resume_waiting("cliner24", job_id)
        return executor.run_once("cliner24", "anna")

    def test_01_model_tool_result_model_cycle(self):
        tool_calls = [
            {"id": "call-1", "name": "assign_task",
             "arguments": {"agent_id": "worker", "goal": "crm check"}},
            {"id": "call-2", "name": "list_subordinates", "arguments": {}},
            {"id": "call-3", "name": "create_temp_agent",
             "arguments": {"agent_id": "temp", "role": "assistant",
                           "models": ["deepseek-chat"], "tools": [],
                           "budget_kopecks": 10, "ttl_seconds": 60}},
        ]
        usage = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
                 "prompt_tokens_details": {"cached_tokens": 10},
                 "completion_tokens_details": {"reasoning_tokens": 4}}
        responses = [
            {"tool_calls": tool_calls, "usage": usage},
            {"text": "Анна отчиталась", "usage": usage},
        ]
        executor = self.executor(responses)
        job = self.runtime.submit("cliner24", "anna", "delegate crm")
        self.assertIsNone(executor.run_once("cliner24", "anna"))
        done = self.approve_and_resume(executor, job["job_id"])
        self.assertEqual(done["state"], "done")
        result = __import__("json").loads(done["result"])
        self.assertEqual(result["text"], "Анна отчиталась")
        self.assertEqual(result["tool_calls"], 3)
        self.assertEqual(self.bridge.state("cliner24", job["job_id"]), "settled")
        self.assertGreater(done["cost_kopecks"], 0)
        worker_jobs = [item for item in self.runtime.list_jobs("cliner24")
                       if item["agent_id"] == "worker"]
        self.assertEqual(worker_jobs[0]["goal"], "crm check")
        second_request = self.simulator.requests[1]
        roles = [message["role"] for message in second_request["messages"]]
        self.assertIn("assistant", roles)
        self.assertIn("tool", roles)
        tool_messages = [message for message in second_request["messages"]
                         if message["role"] == "tool"]
        self.assertEqual(len(tool_messages), 3)
        self.assertTrue(any("assign_task" in __import__("json").dumps(message)
                            for message in second_request["messages"]
                            if message["role"] == "assistant"))
        self.assertGreater(self.runtime.get_agent("cliner24", "anna")["spent_kopecks"], 0)
        self.assertEqual(self.runtime.get_agent("cliner24", "temp")["parent_id"], "anna")

    def test_02_no_tools_capability_blocks(self):
        self.catalog.update_model(
            "deepseek-chat", name="DeepSeek Chat", api_model_id="deepseek-chat",
            complexity_level="L3", context_window_tokens=65536,
            max_output_tokens=8192, capabilities=("streaming",),
        )
        self.catalog.set_verified("model", "deepseek-chat", True)
        self.catalog.set_model_state("deepseek-chat", active=True)
        sender = self.executor([{"text": "x", "usage": {"prompt_tokens": 1,
                                                        "completion_tokens": 1,
                                                        "total_tokens": 2}}])
        job = self.runtime.submit("cliner24", "anna", "x", max_attempts=1)
        self.assertIsNone(sender.run_once("cliner24", "anna"))
        done = self.approve_and_resume(sender, job["job_id"])
        self.assertEqual(done["state"], "failed")
        self.assertEqual(self.simulator.requests, [])

    def test_06_instructions_reach_system_prompt(self):
        self.runtime.update_agent(
            "cliner24", "anna", actor="owner",
            instructions="Ты генеральный директор. Делегируй и не меняй свои права.")
        executor = self.executor([{"text": "ok", "usage": {
            "prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}}])
        job = self.runtime.submit("cliner24", "anna", "report")
        self.assertIsNone(executor.run_once("cliner24", "anna"))
        self.approve_and_resume(executor, job["job_id"])
        system = self.simulator.requests[0]["messages"][0]
        self.assertEqual(system["role"], "system")
        self.assertIn("Ты генеральный директор", system["content"])

    def test_03_api_error_is_uncertain_and_not_replayed(self):
        executor = self.executor([{"_status": 500, "error": "boom"}])
        job = self.runtime.submit("cliner24", "anna", "fail")
        self.assertIsNone(executor.run_once("cliner24", "anna"))
        done = self.approve_and_resume(executor, job["job_id"])
        self.assertIn(done["state"], {"queued", "failed"})
        self.assertEqual(self.bridge.state("cliner24", job["job_id"]), "uncertain")
        self.assertEqual(len(self.simulator.requests), 1)
        again = executor.run_once("cliner24", "anna")
        self.assertIn(again["state"], {"queued", "failed"})
        self.assertEqual(len(self.simulator.requests), 1)

    def test_05_non_streaming_real_request(self):
        self.catalog.update_model(
            "deepseek-chat", name="DeepSeek Chat", api_model_id="deepseek-chat",
            complexity_level="L3", context_window_tokens=65536,
            max_output_tokens=8192, capabilities=("tools",),
        )
        self.catalog.set_verified("model", "deepseek-chat", True)
        self.catalog.set_model_state("deepseek-chat", active=True)
        executor = self.executor([{"text": "обычный ответ",
                                    "usage": {"prompt_tokens": 20,
                                              "completion_tokens": 5,
                                              "total_tokens": 25}}])
        job = self.runtime.submit("cliner24", "anna", "plain")
        self.assertIsNone(executor.run_once("cliner24", "anna"))
        done = self.approve_and_resume(executor, job["job_id"])
        self.assertEqual(done["state"], "done")
        self.assertFalse(self.simulator.requests[0]["stream"])
        self.assertEqual(__import__("json").loads(done["result"])["text"],
                         "обычный ответ")

    def test_04_revocation_stops_before_next_request(self):
        self.runtime.update_agent("cliner24", "anna", tools=("crm", "disable_anna"))

        def disable(name, arguments, project_id=None, agent_id=None):
            self.runtime.set_status("cliner24", "anna", False)
            return {"disabled": True}

        executor = self.executor([
            {"tool_calls": [{"id": "call-9", "name": "disable_anna",
                             "arguments": {}}],
             "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                       "total_tokens": 12}},
            {"text": "must not run", "usage": {"prompt_tokens": 1,
                                               "completion_tokens": 1,
                                               "total_tokens": 2}},
        ], external=disable, tools=("disable_anna",))
        job = self.runtime.submit("cliner24", "anna", "revoke", max_attempts=1)
        self.assertIsNone(executor.run_once("cliner24", "anna"))
        done = self.approve_and_resume(executor, job["job_id"])
        self.assertEqual(done["state"], "failed")
        self.assertEqual(done["error"], "agent revoked")
        self.assertEqual(len(self.simulator.requests), 1)


class RealRunnerDaemonTests(unittest.TestCase):
    setUp = RealExecutorTests.setUp
    tearDown = RealExecutorTests.tearDown

    def test_05_daemon_real_mode_full_cycle(self):
        import threading
        import time
        from src.agent_runner import RunnerDaemon
        from src.runner_state import RunnerState

        usage = {"prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50}
        self.simulator = Simulator([
            {"tool_calls": [{"id": "call-1", "name": "assign_task",
                             "arguments": {"agent_id": "worker", "goal": "crm check"}}],
             "usage": usage},
            {"text": "готово", "usage": usage},
        ])
        runner_dir = self.root / "runner"
        runner_bridge = AgentFinanceBridge(runner_dir / "finance", self.approvals,
                                           self.finance)
        runner_bridge.initialize()
        state = RunnerState(runner_dir, clock=lambda: int(time.time()))
        state.initialize()
        state.request_run("cliner24", True, mode="real")
        daemon = RunnerDaemon(self.db.db_path, self.root / "runtime", runner_dir,
                              project="cliner24", interval=0.3, mode="real",
                              exchange_factory=lambda endpoint: self.simulator.exchange,
                              secret_store=FakeStore())
        thread = threading.Thread(target=daemon.run, daemon=True)
        thread.start()
        try:
            deadline = time.time() + 20
            while time.time() < deadline:
                status = state.read()["status"]
                if status["status"] in {"running", "blocked"}:
                    break
                time.sleep(0.1)
            self.assertEqual(status["status"], "running", state.read())
            message = self.runtime.send_message("cliner24", "owner", "anna",
                                               "delegate crm")
            deadline = time.time() + 20
            job = None
            while time.time() < deadline and job is None:
                for item in self.runtime.list_jobs("cliner24"):
                    if item["goal"] == "delegate crm":
                        job = item
                        break
                time.sleep(0.1)
            self.assertIsNotNone(job)
            deadline = time.time() + 20
            row = None
            while time.time() < deadline and row is None:
                if runner_bridge.state("cliner24", job["job_id"]) == "awaiting_approval":
                    row = runner_bridge._row("cliner24", job["job_id"])
                time.sleep(0.1)
            self.assertIsNotNone(row)
            self.approvals.decide(row["approval_id"], "approved")
            deadline = time.time() + 30
            while time.time() < deadline:
                current = self.runtime.get_job("cliner24", job["job_id"])
                if current["state"] in {"done", "failed"}:
                    break
                time.sleep(0.1)
            self.assertEqual(current["state"], "done")
            self.assertEqual(len(self.simulator.requests), 2)
            self.assertTrue(any(item["goal"] == "crm check"
                                for item in self.runtime.list_jobs("cliner24")))
        finally:
            state.request_stop()
            thread.join(10)
            self.simulator.close()
            self.simulator = None


if __name__ == "__main__":
    unittest.main()
