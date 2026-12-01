"""Durable external-tool requests between AgentExecutor and a project worker."""

import json
import tempfile
import unittest

from src.agent_executor import AgentExecutor
from src.agent_runtime import AgentRuntime


class ToolBridgeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.clock = [1000]
        self.runtime = AgentRuntime(directory.name, max_parallel=2,
                                    clock=lambda: self.clock[0])
        self.runtime.initialize()
        self.runtime.register_agent("anna", "cliner24", "director",
                                    models=("m1",), tools=("crm",),
                                    budget_kopecks=1000)

    def executor(self, model, **kwargs):
        return AgentExecutor(self.runtime, model, **kwargs)

    def test_01_external_tool_pauses_and_resumes(self):
        calls = []

        def model(model_id, goal, tools, context=None):
            calls.append(list(context or ()))
            if not context:
                return {"text": "need crm", "cost_kopecks": 2,
                        "tool_calls": [{"id": "call-1", "name": "crm",
                                        "arguments": {"order": 7}}]}
            self.assertIn("crm", [item["tool"]["name"] for item in context])
            return {"text": "готово", "cost_kopecks": 2}

        executor = self.executor(model, external_tools=("crm",))
        job = self.runtime.submit("cliner24", "anna", "проверь заказ")
        self.assertIsNone(executor.run_once("cliner24", "anna"))
        waiting = self.runtime.get_job("cliner24", job["job_id"])
        self.assertEqual(waiting["state"], "waiting_tool")
        self.assertEqual(len(calls), 1)

        claimed = self.runtime.claim_tool("cliner24", "anna")
        self.assertEqual(claimed["tool"], "crm")
        self.assertEqual(claimed["arguments"], {"order": 7})
        self.runtime.complete_tool("cliner24", claimed["request_id"],
                                   claimed["lease_token"],
                                   result={"found": True, "status": "new"})
        queued = self.runtime.get_job("cliner24", job["job_id"])
        self.assertEqual(queued["state"], "queued")

        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "done")
        self.assertEqual(len(calls), 2)
        self.assertEqual(done["cost_kopecks"], 4)
        result = json.loads(done["result"])
        self.assertEqual(result["text"], "готово")
        state = self.runtime.execution("cliner24", job["job_id"])
        self.assertIsNone(state["pending"])
        self.assertEqual(state["tool_calls"], 1)

    def test_02_stale_tool_lease_is_rejected(self):
        def model(*_args, **_kwargs):
            return {"text": "x", "tool_calls": [{"id": "c1", "name": "crm",
                                                  "arguments": {}}]}
        executor = self.executor(model, external_tools=("crm",))
        job = self.runtime.submit("cliner24", "anna", "g")
        executor.run_once("cliner24", "anna")
        first = self.runtime.claim_tool("cliner24", "anna")
        self.clock[0] = 2000
        second = self.runtime.claim_tool("cliner24", "anna")
        self.assertGreater(second["lease_token"], first["lease_token"])
        with self.assertRaises(Exception):
            self.runtime.complete_tool("cliner24", first["request_id"],
                                       first["lease_token"], result={"ok": True})
        self.runtime.complete_tool("cliner24", second["request_id"],
                                   second["lease_token"], result={"ok": True})
        self.assertEqual(self.runtime.get_job("cliner24", job["job_id"])["state"],
                         "queued")

    def test_03_timeout_fails_job_without_retry(self):
        def model(*_args, **_kwargs):
            return {"text": "x", "tool_calls": [{"id": "c1", "name": "crm",
                                                  "arguments": {}}]}
        executor = self.executor(model, external_tools=("crm",))
        job = self.runtime.submit("cliner24", "anna", "g")
        executor.run_once("cliner24", "anna")
        self.clock[0] += 301
        self.assertEqual(self.runtime.expire_tool_requests("cliner24",
                                                           older_than=300), 1)
        self.assertEqual(self.runtime.get_job("cliner24", job["job_id"])["state"],
                         "queued")
        failed = executor.run_once("cliner24", "anna")
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["error"], "tool_timeout")
        request = self.runtime.get_tool_request(
            "cliner24", failed and self.runtime.tool_request_for_call(
                "cliner24", job["job_id"], "c1")["request_id"])
        self.assertEqual(request["status"], "failed")
        self.assertIsNone(self.runtime.claim_tool("cliner24", "anna"))

    def test_04_inflight_paid_call_is_not_retried(self):
        def model(*_args, **_kwargs):
            raise AssertionError("model must not be called on uncertain resume")
        executor = self.executor(model)
        job = self.runtime.submit("cliner24", "anna", "g")
        self.runtime.claim("cliner24", "anna")
        self.runtime.save_execution("cliner24", job["job_id"], {
            "model_id": "m1", "history": [], "total_cost": 0,
            "usage_totals": {}, "steps": 1, "step_index": 0, "tool_calls": 0,
            "memory": None, "started": 1000, "pending": None,
            "requesting": None, "inflight": 0, "recorded": -1})
        self.runtime.requeue("cliner24", job["job_id"])
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "failed")
        self.assertEqual(done["error"], "model_result_uncertain")

    def test_05_requesting_without_request_fails_safely(self):
        def model(*_args, **_kwargs):
            raise AssertionError("model must not run")
        executor = self.executor(model)
        job = self.runtime.submit("cliner24", "anna", "g")
        self.runtime.claim("cliner24", "anna")
        self.runtime.save_execution("cliner24", job["job_id"], {
            "model_id": "m1", "history": [], "total_cost": 0,
            "usage_totals": {}, "steps": 1, "step_index": 0, "tool_calls": 1,
            "memory": None, "started": 1000, "pending": None,
            "requesting": {"call_id": "missing", "tool": "crm",
                           "arguments": {}, "assistant_text": ""},
            "inflight": None, "recorded": 0})
        self.runtime.requeue("cliner24", job["job_id"])
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "failed")
        self.assertEqual(done["error"], "tool_request_uncertain")

    def test_06_unknown_tool_is_denied(self):
        def model(*_args, **_kwargs):
            return {"text": "x", "tool_calls": [{"id": "c1", "name": "mail",
                                                  "arguments": {}}]}
        executor = self.executor(model, external_tools=("crm",))
        self.runtime.submit("cliner24", "anna", "g", max_attempts=1)
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "failed")
        self.assertEqual(done["error"], "tool denied")


if __name__ == "__main__":
    unittest.main()
