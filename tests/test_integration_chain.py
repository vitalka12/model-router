"""End-to-end local chain without paid requests.

CLINER24-shaped client → signed loopback → Agent Runtime → zero-cost task →
local read-only tool → result → memory → analytics.
Provider simulator → Anthropic façade → AgentExecutor → tool → usage.
"""

from contextlib import closing
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from clients.integration_client import HTTPTransport, IntegrationClient
from src.agent_executor import AgentExecutor
from src.agent_runtime import AgentRuntime
from src.anthropic_compat import AnthropicFacade
from src.database import DatabaseManager
from src.finance import FinanceController
from src.integration_gateway import IntegrationGateway
from src.integration_service import GatewayService
from src.integration_transport import IntegrationEndpoint, serve_http
from src.openai_compat import OpenAIChatClient, parse_chat_response


class IntegrationChainTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = DatabaseManager(str(self.root / "router.sqlite3"))
        self.db.initialize(110000)
        self.finance = FinanceController(self.db, 110000)
        self.gateway = IntegrationGateway(self.root / "integration")
        self.gateway.initialize()
        self.secret = "service-secret-" + "z" * 32
        self.gateway.register(
            "cliner24", "CLINER24.RU", self.secret,
            scopes=("status.read", "task.create", "task.read", "task.claim",
                    "task.result", "task.delegate", "employee.manage",
                    "analytics.read"),
            budget_kopecks=1000, memory_scope="cliner24:shared")
        self.runtime = AgentRuntime(self.root / "agents")
        self.runtime.initialize()
        self.service = GatewayService(self.gateway, runtime=self.runtime)
        self.endpoint = IntegrationEndpoint(self.gateway)
        self.service.register(self.endpoint)
        self.server = serve_http(self.endpoint, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)
        self.client = IntegrationClient(
            "cliner24", self.secret,
            HTTPTransport("http://127.0.0.1:%d" % self.server.server_address[1]))

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def test_01_cliner24_client_to_worker_to_memory_and_report(self):
        status, result = self.client.call("/v1/employees", {
            "agent_id": "anna", "role": "Анна — генеральный директор",
            "models": ["m1"], "tools": ["orders.view"],
            "scopes": ["job.submit", "job.delegate", "memory.read.own",
                       "memory.write.own"],
            "budget_kopecks": 500})
        self.assertEqual(status, 200, result)
        goal = json.dumps({"tool": "orders.view", "arguments": {"limit": 5}})
        status, result = self.client.call("/v1/tasks", {
            "agent_id": "anna", "goal": goal, "idempotency_key": "chain-1"})
        self.assertEqual(status, 200, result)
        task = result["result"]["task"]

        status, result = self.client.call("/v1/tasks/claim", {"agent_id": "anna"})
        self.assertEqual(status, 200, result)
        claimed = result["result"]
        self.assertEqual(claimed["task"]["task_id"], task["task_id"])
        token = claimed["lease_token"]

        # The CLINER24 worker would run its approved read-only tool here.
        tool_result = {"tool": "orders.view", "read_only": True, "orders": []}
        status, result = self.client.call("/v1/tasks/result", {
            "task_id": task["task_id"], "status": "done",
            "lease_token": token, "result": tool_result})
        self.assertEqual(status, 200, result)
        done = result["result"]["task"]
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["cost_kopecks"], 0)

        memory = self.runtime.list_memory("cliner24", "agent:anna")
        self.assertTrue(any(task["task_id"] in item["content"] for item in memory))

        status, result = self.client.call("/v1/analytics", {})
        self.assertEqual(status, 200, result)
        analytics = result["result"]
        self.assertEqual(analytics["total"]["count"], 1)
        self.assertEqual(analytics["total"]["cost_kopecks"], 0)
        self.assertEqual(analytics["paid_execution"], False)
        self.assertEqual(self.gateway.budget_status("cliner24")["spent_kopecks"], 0)
        self.assertEqual(self.finance.paid_requests_state()["enabled"], False)

        # Repeated result is idempotent; no second job or charge.
        status, result = self.client.call("/v1/tasks", {
            "agent_id": "anna", "goal": goal, "idempotency_key": "chain-2"})
        second = result["result"]["task"]
        status, result = self.client.call("/v1/tasks/claim", {"agent_id": "anna"})
        token = result["result"]["lease_token"]
        self.client.call("/v1/tasks/result", {
            "task_id": second["task_id"], "status": "done",
            "lease_token": token, "result": {"ok": True}})
        status, result = self.client.call("/v1/tasks/result", {
            "task_id": second["task_id"], "status": "done",
            "lease_token": token, "result": {"ok": True}})
        self.assertEqual(status, 200)
        # Already finished: idempotent read, no second job or charge.
        jobs = [job for job in self.runtime.list_jobs("cliner24")
                if job["source"] == "gateway"]
        self.assertEqual(len(jobs), 2)

    def test_02_provider_simulator_to_anthropic_to_executor(self):
        from tests.test_openai_compat import Simulator

        simulator = Simulator([
            {"text": "", "tool_calls": [{"id": "call-1", "name": "crm_lookup",
                                          "arguments": {"order_id": "42"}}],
             "usage": {"prompt_tokens": 20, "completion_tokens": 4,
                       "total_tokens": 24}},
            {"text": "Заявка 42 подтверждена",
             "usage": {"prompt_tokens": 30, "completion_tokens": 6,
                       "total_tokens": 36}},
        ])
        self.addCleanup(simulator.close)
        client = OpenAIChatClient("deepseek-chat", "https://api.deepseek.com",
                                  "sk-test", simulator.exchange,
                                  capabilities=("tools",))

        def complete(request):
            status, _headers, raw = simulator.exchange(
                "/chat/completions", json.dumps(request).encode(), {}, False, 5)
            self.assertEqual(status, 200)
            return parse_chat_response(raw)

        façade = AnthropicFacade(complete)

        def model(model_id, goal, tools, context=None):
            message = façade.create({
                "model": model_id, "max_tokens": 64,
                "system": "Ты диспетчер.",
                "messages": [{"role": "user", "content": goal}],
                "tools": [{"name": "crm_lookup", "input_schema": {
                    "type": "object", "properties": {"order_id": {"type": "string"}}}}],
                "tool_choice": {"type": "auto"}})
            text = "\n".join(block["text"] for block in message["content"]
                             if block["type"] == "text")
            calls = [{"id": block["id"], "name": block["name"],
                      "arguments": block["input"]}
                     for block in message["content"] if block["type"] == "tool_use"]
            return {"text": text, "tool_calls": calls,
                    "cost_kopecks": 3,
                    "tokens": {"input": message["usage"]["input_tokens"],
                               "output": message["usage"]["output_tokens"]}}

        self.runtime.register_agent("anna", "cliner24", "director",
                                    models=("m1",), tools=("crm_lookup",),
                                    budget_kopecks=100)
        executor = AgentExecutor(self.runtime, model,
                                 tool_executor=lambda name, arguments: {
                                     "name": name, "found": True,
                                     "arguments": arguments})
        job = self.runtime.submit("cliner24", "anna", "проверь заявку 42")
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "done")
        payload = json.loads(done["result"])
        self.assertEqual(payload["tool_calls"], 1)
        self.assertEqual(payload["text"], "Заявка 42 подтверждена")
        self.assertEqual(payload["tokens"], {"input": 50, "output": 10})
        self.assertEqual(done["cost_kopecks"], 6)
        self.assertEqual(len(simulator.requests), 2)
        self.assertEqual(simulator.requests[0]["messages"][0]["role"], "system")


if __name__ == "__main__":
    unittest.main()
