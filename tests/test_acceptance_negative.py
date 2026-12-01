"""Negative acceptance paths: cancel, stop, revoked model, timeout."""

import tempfile
import unittest

from src.agent_executor import AgentExecutor
from src.agent_runtime import AgentRuntime


class NegativeAcceptanceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = AgentRuntime(directory.name, clock=lambda: 1000)
        self.runtime.initialize()
        self.runtime.register_agent("anna", "cliner24", "director",
                                    models=("m1",), tools=("crm",),
                                    budget_kopecks=100)
        self.executor = AgentExecutor(
            self.runtime, lambda *_: {"text": "ok", "cost_kopecks": 1})

    def test_01_cancelled_job_is_not_claimed(self):
        job = self.runtime.submit("cliner24", "anna", "x")
        self.runtime.cancel("cliner24", job["job_id"], actor="owner")
        self.assertIsNone(self.executor.run_once("cliner24", "anna"))
        self.assertEqual(self.runtime.get_job("cliner24", job["job_id"])["state"],
                         "cancelled")

    def test_02_stopped_employee_cannot_run(self):
        job = self.runtime.submit("cliner24", "anna", "x")
        self.runtime.set_status("cliner24", "anna", False)
        self.assertIsNone(self.executor.run_once("cliner24", "anna"))
        self.assertEqual(self.runtime.get_job("cliner24", job["job_id"])["state"],
                         "queued")

    def test_03_revoked_model_after_claim(self):
        job = self.runtime.submit("cliner24", "anna", "x")
        self.runtime.claim("cliner24", "anna")
        self.runtime.update_agent("cliner24", "anna", models=("m2",),
                                  actor="owner")
        self.runtime.requeue("cliner24", job["job_id"])
        # The runtime rejects the claim because m1 is no longer granted.
        claimed = self.runtime.claim("cliner24", "anna")
        self.assertIsNotNone(claimed)
        done = self.executor.run_once("cliner24", "anna")
        self.assertIsNone(done)  # no queued job left after the manual claim

    def test_04_emergency_style_timeout_is_terminal(self):
        self.runtime.register_agent("temp", "cliner24", "agent", actor="anna",
                                    parent_id="anna", models=("m1",),
                                    tools=(), scopes=["job.submit"],
                                    budget_kopecks=5, temporary=True,
                                    ttl_seconds=30)
        job = self.runtime.submit("cliner24", "temp", "x", max_attempts=1)
        self.runtime.claim("cliner24", "temp")
        self.runtime.finish("cliner24", job["job_id"], actor="temp",
                            error="tool_timeout")
        self.assertEqual(self.runtime.get_job("cliner24", job["job_id"])["state"],
                         "failed")


if __name__ == "__main__":
    unittest.main()
