import json
import tempfile
import unittest

from src.agent_context import AgentContextBuilder
from src.agent_executor import AgentExecutor
from src.agent_permissions import PermissionDenied
from src.agent_runtime import AgentRuntime
from src.employee_service import EmployeeService


class AgentContextTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = AgentRuntime(directory.name, max_parallel=2, clock=lambda: 1000)
        self.runtime.initialize()
        self.runtime.register_agent("anna", "cliner24", "director",
                                    models=("m1",), tools=("crm",), budget_kopecks=1000)
        self.runtime.register_agent("worker", "cliner24", "agent", actor="anna",
                                    parent_id="anna", models=("m1",), tools=(),
                                    budget_kopecks=100)
        self.builder = AgentContextBuilder(self.runtime, max_chars=1000)

    def test_01_context_scoped_ranked_and_bounded(self):
        self.runtime.remember("cliner24", "agent:anna", "client prefers email")
        self.runtime.remember("cliner24", "agent:anna", "irrelevant weather note")
        self.runtime.remember("cliner24", "project", "client email is support@example.test")
        self.runtime.remember("cliner24", "agent:worker", "worker secret")
        self.runtime.send_message("cliner24", "owner", "anna", "please email the client")
        built = self.builder.build("cliner24", "anna", "email the client")
        text = built["text"]
        self.assertIn("prefers email", text)
        self.assertIn("support@example.test", text)
        self.assertNotIn("worker secret", text)
        self.assertIn("please email", text)
        self.assertLessEqual(built["used_chars"], 1000)
        self.assertGreater(built["approx_tokens"], 0)

    def test_02_executor_uses_memory_and_saves_result(self):
        self.runtime.remember("cliner24", "agent:anna", "fact: tariff is 150")
        seen = {}

        def model(model_id, goal, tools, context=None, memory=None):
            seen["memory"] = memory
            return {"text": "answer using fact: tariff is 150", "cost_kopecks": 0,
                    "tokens": {"input": 10, "output": 5}}

        executor = AgentExecutor(self.runtime, model,
                                 context_builder=AgentContextBuilder(self.runtime),
                                 remember_results=True)
        self.runtime.submit("cliner24", "anna", "what is the tariff")
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "done")
        self.assertIn("fact: tariff is 150", seen["memory"])
        memory = self.runtime.recall("cliner24", "agent:anna")
        self.assertTrue(any("what is the tariff =>" in row["content"] for row in memory))

    def test_03_memory_deduplication(self):
        self.runtime.remember("cliner24", "agent:anna", "same")
        self.runtime.remember("cliner24", "agent:anna", "same")
        rows = self.runtime.list_memory("cliner24", "agent:anna")
        self.assertEqual(len(rows), 1)

    def test_04_agent_cannot_read_other_memory(self):
        self.runtime.remember("cliner24", "agent:anna", "private")
        with self.assertRaises(PermissionDenied):
            self.runtime.recall("cliner24", "agent:anna", actor="worker")
        with self.assertRaises(PermissionDenied):
            self.runtime.remember("cliner24", "agent:worker", "forged", actor="anna")

    def test_05_scope_escalation_denied(self):
        with self.assertRaises(PermissionDenied):
            self.runtime.register_agent("spy", "cliner24", "agent", actor="worker",
                                        parent_id="worker", models=("m1",),
                                        scopes=("memory.write.project", "job.delegate"))
        with self.assertRaises(PermissionDenied):
            self.runtime.update_agent("cliner24", "worker",
                                      scopes=("memory.write.project",))

    def test_06_revocation_during_execution(self):
        calls = []

        def model(model_id, goal, tools, context=None):
            calls.append(goal)
            self.runtime.set_status("cliner24", "anna", False)
            return {"text": "next", "tool": {"name": "crm", "arguments": {}},
                    "cost_kopecks": 0}

        executor = AgentExecutor(self.runtime, model, tool_executor=lambda n, a: {"ok": True})
        self.runtime.submit("cliner24", "anna", "loop", max_attempts=1)
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "failed")
        self.assertEqual(done["error"], "agent revoked")
        self.assertEqual(len(calls), 1)


class AgentChatTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.service = EmployeeService(directory.name, max_parallel=2)
        self.runtime = self.service.runtime
        self.runtime.register_agent("anna", "cliner24", "director",
                                    models=("m1",), tools=(), budget_kopecks=1000)
        self.runtime.register_agent("worker", "cliner24", "agent", actor="anna",
                                    parent_id="anna", models=("m1",), tools=(),
                                    budget_kopecks=100)
        self.runtime.register_agent("outsider", "cliner24", "agent",
                                    models=("m1",), tools=(), budget_kopecks=100)

    def test_01_spoof_and_outside_authority_denied(self):
        with self.assertRaises(PermissionDenied):
            self.runtime.send_message("cliner24", "worker", "outsider", "hi", actor="anna")
        with self.assertRaises(PermissionDenied):
            self.runtime.send_message("cliner24", "worker", "outsider", "hi")
        with self.assertRaises(PermissionDenied):
            self.runtime.send_message("cliner24", "anna", "worker", "hi", actor="worker")

    def test_02_owner_group_and_task_reply(self):
        message = self.runtime.send_message("cliner24", "owner", "anna", "email the client")
        job = self.service.create_task_from_message("cliner24", message["message_id"])
        self.assertEqual(job["agent_id"], "anna")
        self.assertEqual(self.runtime.message("cliner24", message["message_id"])["status"], "delivered")
        executor = AgentExecutor(self.runtime,
                                 lambda *_: {"text": "done emailing", "tokens": {"input": 3, "output": 2}})
        done = executor.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "done")
        rows = self.runtime.list_messages("cliner24", "owner")
        replies = [row for row in rows if row["reply_to"] == message["message_id"]]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["recipient"], "owner")
        self.assertEqual(self.runtime.message("cliner24", message["message_id"])["status"], "processed")
        group = self.runtime.send_message("cliner24", "anna", "group", "status")
        self.assertEqual(group["recipient"], "group")

    def test_03_dispatch_inbox_is_idempotent(self):
        self.runtime.send_message("cliner24", "owner", "anna", "first")
        self.assertEqual(len(self.service.dispatch_inbox("cliner24")), 1)
        self.assertEqual(len(self.service.dispatch_inbox("cliner24")), 0)
        self.assertEqual(len(self.runtime.list_jobs("cliner24")), 1)

    def test_04_parallel_setting_enforced(self):
        self.runtime.set_parallel("cliner24", 1)
        self.runtime.submit("cliner24", "anna", "one")
        self.runtime.submit("cliner24", "worker", "two")
        claimed = self.runtime.claim("cliner24", "anna")
        self.assertIsNotNone(claimed)
        self.assertIsNone(self.runtime.claim("cliner24", "worker"))
        self.runtime.finish("cliner24", claimed["job_id"], actor="anna", result={"text": "ok"})
        self.assertIsNotNone(self.runtime.claim("cliner24", "worker"))

    def test_05_stats_unknown_tokens_stay_unknown(self):
        self.runtime.submit("cliner24", "anna", "one")
        job = self.runtime.claim("cliner24", "anna")
        self.runtime.finish("cliner24", job["job_id"], actor="anna", result={"text": "ok"})
        stats = {row["agent_id"]: row for row in self.runtime.usage("cliner24")}
        self.assertIsNone(stats["anna"]["tokens"])
        self.assertEqual(stats["anna"]["cost_kopecks"], 0)

    def test_06_status_contains_memory_chat_stats(self):
        self.runtime.remember("cliner24", "project", "shared fact")
        self.runtime.send_message("cliner24", "owner", "anna", "hello")
        view = self.service.status("cliner24")
        for key in ("memory", "messages", "delegations", "tool_history", "results",
                    "stats", "parallel", "max_parallel"):
            self.assertIn(key, view)
        self.assertEqual(view["parallel"], 2)


if __name__ == "__main__":
    unittest.main()
