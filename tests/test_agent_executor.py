import tempfile
import unittest
from pathlib import Path

from src.agent_executor import AgentExecutor
from src.agent_runtime import AgentRuntime


class AgentExecutorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = AgentRuntime(directory.name, max_parallel=2, clock=lambda: 1000)
        self.runtime.initialize()
        self.runtime.register_agent("anna", "cliner24", "director",
                                    models=("m1", "m2"), tools=("crm", "mail"),
                                    budget_kopecks=1000)

    def test_01_synthetic_model_and_tool(self):
        calls = []
        def model(model_id, goal, tools, context=None):
            calls.append((model_id, goal, tools))
            if context is None:
                return {"text": "need tool", "tool": {"name": "crm", "arguments": {"q": 1}},
                        "cost_kopecks": 5}
            return {"text": "result:" + goal, "cost_kopecks": 5}
        def tool(name, arguments):
            return {"name": name, "ok": True}
        executor = AgentExecutor(self.runtime, model, tool_executor=tool)
        job = self.runtime.submit("cliner24", "anna", "find clients")
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["cost_kopecks"], 10)
        import json
        self.assertEqual(json.loads(done["result"])["tool_calls"], 1)
        self.assertEqual(self.runtime.get_agent("cliner24", "anna")["spent_kopecks"], 10)
        self.assertEqual(len(calls), 2)

    def test_02_tool_denied_and_budget(self):
        def model(model_id, goal, tools):
            return {"text": "x", "tool": {"name": "mail", "arguments": {}}, "cost_kopecks": 0}
        executor = AgentExecutor(self.runtime, model, tool_executor=lambda n, a: {"ok": True})
        self.runtime.register_agent("worker", "cliner24", "agent", actor="anna", parent_id="anna",
                                    models=("m1",), tools=(), budget_kopecks=5)
        self.runtime.submit("cliner24", "worker", "task")
        done = executor.run_once("cliner24", "worker")
        self.assertEqual(done["state"], "queued")
        done = executor.run_once("cliner24", "worker")
        self.assertEqual(done["state"], "failed")
        self.assertIn("tool", done["error"])

    def test_04_finance_block_has_safe_reason(self):
        from src.approval import ApprovalConflict

        class Financial:
            def state(self, project_id, job_id):
                return None

        def provisioner(*_args, **_kwargs):
            raise ApprovalConflict("Approval unavailable")

        executor = AgentExecutor(self.runtime, lambda *_: {"text": "x"},
                                 financial=Financial(), provisioner=provisioner)
        self.runtime.submit("cliner24", "anna", "over limit", max_attempts=1)
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "failed")
        self.assertEqual(done["error"], "approval_finance_blocked")

    def test_05_model_selector_uses_fallback(self):
        seen = []
        def model(model_id, goal, tools):
            seen.append(model_id)
            return {"text": "ok"}
        executor = AgentExecutor(self.runtime, model,
                                 model_selector=lambda _p, _a, _g: "m2")
        self.runtime.submit("cliner24", "anna", "task")
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "done")
        self.assertEqual(seen, ["m2"])

    def test_06_model_selector_failure_is_safe(self):
        def selector(*_args):
            raise ValueError("no model")
        executor = AgentExecutor(self.runtime, lambda *_: {"text": "x"},
                                 model_selector=selector)
        self.runtime.submit("cliner24", "anna", "task", max_attempts=1)
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "failed")
        self.assertEqual(done["error"], "model_unavailable")

    def test_03_project_isolation(self):
        executor = AgentExecutor(self.runtime, lambda *_: {"text": "x"})
        self.runtime.submit("cliner24", "anna", "task")
        self.assertIsNone(executor.run_once("other", "anna"))
