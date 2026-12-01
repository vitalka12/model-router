import tempfile
import unittest
from pathlib import Path

from src.agent_runtime import (
    AgentConflictError, AgentRoleError, AgentRuntime, RuntimeError_,
)


class AgentRuntimeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.clock = [1000]
        self.runtime = AgentRuntime(directory.name, max_parallel=2, clock=lambda: self.clock[0])
        self.runtime.initialize()
        self.runtime.register_agent("anna", "cliner24", "director", models=("m1", "m2"),
                                    tools=("crm", "mail"), budget_kopecks=1000)

    def test_01_hierarchy_and_scope_subset(self):
        self.runtime.register_agent("analyst", "cliner24", "analyst", actor="anna",
                                    parent_id="anna", models=("m1",), tools=("crm",),
                                    budget_kopecks=300)
        with self.assertRaises(RuntimeError_):
            self.runtime.register_agent("bad", "cliner24", "agent", actor="anna",
                                        parent_id="anna", models=("m3",), tools=("crm",))
        with self.assertRaises(RuntimeError_):
            self.runtime.register_agent("bad2", "cliner24", "agent", actor="anna",
                                        parent_id="anna", tools=("crm",), budget_kopecks=2000)

    def test_02_parallel_limit_and_claim(self):
        self.runtime.register_agent("one", "cliner24", "agent", models=("m1",), tools=("crm",), budget_kopecks=100)
        self.runtime.register_agent("two", "cliner24", "agent", models=("m1",), tools=("crm",), budget_kopecks=100)
        self.runtime.submit("cliner24", "one", "a")
        self.runtime.submit("cliner24", "two", "b")
        self.assertIsNotNone(self.runtime.claim("cliner24", "one"))
        self.assertIsNotNone(self.runtime.claim("cliner24", "two"))
        self.runtime.submit("cliner24", "one", "c")
        self.assertIsNone(self.runtime.claim("cliner24", "one"))

    def test_03_finish_retry_budget_and_result(self):
        self.runtime.register_agent("worker", "cliner24", "agent", models=("m1",), tools=("crm",), budget_kopecks=100)
        job = self.runtime.submit("cliner24", "worker", "work", max_attempts=2)
        self.runtime.claim("cliner24", "worker")
        retry = self.runtime.finish("cliner24", job["job_id"], actor="worker", error="temporary")
        self.assertEqual(retry["state"], "queued")
        self.runtime.claim("cliner24", "worker")
        done = self.runtime.finish("cliner24", job["job_id"], actor="worker", result={"ok": 1}, cost_kopecks=100)
        self.assertEqual(done["state"], "done")
        self.assertEqual(self.runtime.get_agent("cliner24", "worker")["spent_kopecks"], 100)
        with self.assertRaises(RuntimeError_):
            self.runtime.submit("cliner24", "worker", "over budget")
            self.runtime.claim("cliner24", "worker")
            self.runtime.finish("cliner24", "job-missing", actor="worker")

    def test_04_project_isolation_and_delegation(self):
        self.runtime.register_agent("worker", "cliner24", "agent", actor="anna",
                                    parent_id="anna", models=("m1",), tools=("crm",), budget_kopecks=100)
        job = self.runtime.submit("cliner24", "worker", "work")
        with self.assertRaises(RuntimeError_):
            self.runtime.get_job("other", job["job_id"])
        with self.assertRaises(RuntimeError_):
            self.runtime.submit("other", "worker", "work")
        child = self.runtime.register_agent("temp", "cliner24", "agent", actor="worker",
                                            parent_id="worker", models=("m1",), tools=("crm",),
                                            budget_kopecks=50, temporary=True, ttl_seconds=60)
        self.assertTrue(child["temporary"])
        with self.assertRaises(RuntimeError_):
            self.runtime.submit("other", "temp", "work")

    def test_06_human_readable_role_is_accepted(self):
        agent = self.runtime.register_agent(
            "dispatch", "cliner24", "Главный ИИ-диспетчер CLINER24.RU",
            models=("m1",), budget_kopecks=500,
        )
        self.assertEqual(agent["role"], "Главный ИИ-диспетчер CLINER24.RU")
        self.assertEqual(agent["budget_kopecks"], 500)
        for role in ("", "   ", "bad\nrole", "x" * 129, None):
            with self.subTest(role=role):
                with self.assertRaises(AgentRoleError):
                    self.runtime.register_agent("badrole", "cliner24", role)
        with self.assertRaises(AgentConflictError):
            self.runtime.register_agent("dispatch", "cliner24", "Повтор")

    def test_05_temporary_expiry_and_actions(self):
        self.runtime.register_agent("temp", "cliner24", "agent", actor="anna", parent_id="anna",
                                    models=("m1",), tools=("crm",), budget_kopecks=50,
                                    temporary=True, ttl_seconds=30)
        self.runtime.submit("cliner24", "temp", "work")
        self.clock[0] += 31
        self.assertIsNone(self.runtime.claim("cliner24", "temp"))
        actions = self.runtime.actions("cliner24")
        self.assertTrue(actions)

    def test_08_model_order_and_policy_are_stored(self):
        agent = self.runtime.register_agent(
            "ordered", "cliner24", "agent", actor="anna", parent_id="anna",
            models=("m2", "m1"), tools=(), budget_kopecks=10,
            scopes=["job.submit"],
            policy={"model_mode": "manual", "allowed_providers": ["p1"],
                    "min_quality": 3})
        self.assertEqual(agent["models"], ["m2", "m1"])
        self.assertEqual(agent["policy"]["model_mode"], "manual")
        updated = self.runtime.update_agent(
            "cliner24", "ordered", policy={"model_mode": "auto",
                                           "min_quality": 2},
            actor="owner")
        self.assertEqual(updated["policy"]["model_mode"], "auto")
        self.assertEqual(updated["models"], ["m2", "m1"])

    def test_09_instructions_are_stored_and_updated(self):
        agent = self.runtime.register_agent(
            "finance", "cliner24", "Финансовый директор", actor="anna",
            parent_id="anna", models=("m1",), tools=(), budget_kopecks=10,
            scopes=["job.submit"], instructions="Следи за комиссиями.\nНе трать бюджет.")
        self.assertEqual(agent["instructions"],
                         "Следи за комиссиями.\nНе трать бюджет.")
        updated = self.runtime.update_agent(
            "cliner24", "finance", instructions="Новая инструкция.", actor="owner")
        self.assertEqual(updated["instructions"], "Новая инструкция.")
        self.assertEqual(self.runtime.get_agent("cliner24", "finance")
                         ["instructions"], "Новая инструкция.")
        listed = {item["agent_id"]: item for item in
                  self.runtime.list_agents("cliner24")}
        self.assertEqual(listed["finance"]["instructions"], "Новая инструкция.")
        with self.assertRaises(Exception):
            self.runtime.register_agent(
                "bad", "cliner24", "agent", actor="anna", parent_id="anna",
                models=("m1",), budget_kopecks=1, scopes=["job.submit"],
                instructions="\x00bad")

    def test_07_agent_cannot_change_own_grant(self):
        from src.agent_permissions import PermissionDenied
        with self.assertRaises(PermissionDenied):
            self.runtime.update_agent("cliner24", "anna", budget_kopecks=999999,
                                      actor="anna")
        with self.assertRaises(PermissionDenied):
            self.runtime.update_agent("cliner24", "anna", scopes=("chat.send.project",),
                                      actor="anna")
        # The trusted owner path still works.
        updated = self.runtime.update_agent("cliner24", "anna", budget_kopecks=100,
                                            actor="owner")
        self.assertEqual(updated["budget_kopecks"], 100)
