from hashlib import sha256
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing

from src.attempt_manager import AttemptManager
from src.database import DatabaseManager
from src.error_tracker import ErrorTracker
from src.finance import FinanceController
from src.memory_adapter import MemoryAdapter
from src.provider_catalog import ProviderCatalog
from src.shutdown import EmergencyShutdown
from src.task_handoff import HandoffDenied, TaskHandoff


class TaskHandoffTests(unittest.TestCase):
    goal = "Summarize the synthetic results"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.db = DatabaseManager(str(root / "router.sqlite"))
        self.db.initialize(110000)
        self.finance = FinanceController(self.db, 110000)
        self.catalog = ProviderCatalog(self.db)
        self.catalog.add_provider("provider", "Provider", "builtin")
        self.catalog.set_verified("provider", "provider", True)
        self.catalog.set_provider_state("provider", active=True)
        for model in ("model-a", "model-b"):
            self.catalog.add_model(model, "provider", model, model, "L1",
                                   context_window_tokens=2048, max_output_tokens=256)
            self.catalog.set_verified("model", model, True)
            self.catalog.set_model_state(model, active=True)
            self.catalog.set_tariff(model, [0] * 5)
            self.finance.free_quota.configure(
                model, "fixture-pool", pool_rules={"day": (5, 10000)},
                model_rules={"minute": (1, 2048)},
            )
        self.memory = MemoryAdapter(root / "memory", role="controller")
        self.memory.initialize()
        self.attempts = AttemptManager(self.db)
        self.errors = ErrorTracker(self.db)
        self.handoff = TaskHandoff(None, self.finance, MemoryAdapter(root / "memory", role="model"))
        with self.db.transaction() as connection:
            day = self.db._moscow_date_from_utc(self.db._now_utc())
            for task in ("task", "other"):
                connection.execute(
                    """INSERT INTO tasks(task_id,user_query_hash,complexity_level,financial_date_msk)
                       VALUES (?,?,'L1',?)""",
                    (task, sha256(self.goal.encode()).hexdigest(), day),
                )
        self.fail("task", "first", "model-a")

    def fail(self, task, attempt, model):
        self.assertTrue(self.attempts.start_attempt(task, attempt, model, "provider")["created"])
        return self.errors.record_error(task, attempt, "no_progress", sha256(attempt.encode()).hexdigest())

    def plan(self, **options):
        return self.handoff.plan("task", "first", goal=self.goal, **options)

    def test_retry_after_temporarily_excludes_provider_from_router(self):
        from datetime import timedelta
        from unittest.mock import patch
        from src.provider_transport import ProviderHTTPError
        from src.router import TaskRouter

        now = self.db._now_utc()
        self.assertTrue(self.catalog.record_transport_failure("provider", ProviderHTTPError(429, 10)))
        router = TaskRouter(None, self.finance)
        kwargs = {"tokens": (10, 10, 0, 0, 0), "complexity_level": "L1"}
        decision = router.recommend(self.goal, **kwargs)
        self.assertIsNone(decision["recommended_model_id"])
        self.assertTrue(all(item["reason"] == "provider_cooldown" for item in decision["excluded_candidates"]))
        with patch.object(self.db._time_source, "now_utc", return_value=now + timedelta(seconds=11)):
            self.assertIsNotNone(router.recommend(self.goal, **kwargs)["recommended_model_id"])

    def test_handoff_refuses_exhausted_free_quota(self):
        self.assertTrue(self.finance.free_quota.reserve("held", "model-b", 64))
        with self.assertRaisesRegex(HandoffDenied, "free_quota_unavailable"):
            self.plan()

    def test_full_handoff_between_two_mock_models(self):
        def model_a():
            return self.memory.save_text_artifact(b"task", b"first", "partial", "Synthetic partial result")

        def model_b(packet):
            ref, = packet["artifacts"]
            item = self.memory.get_text_artifact(
                packet["task_id"].encode(), ref["attempt_id"].encode(), ref["name"], version=ref["version"]
            )
            self.assertEqual(item["sha256"], ref["sha256"])
            self.assertEqual(item["trust"], "untrusted")
            self.assertTrue(self.attempts.start_attempt("task", "second", packet["recommended_model_id"], "provider")["created"])
            return self.attempts.register_success("task", "second")

        saved = model_a()
        packet = self.plan(completed_actions=["Read fixture", " read  fixture "],
                           remaining_actions=["Summarize"], artifacts=[("first", "partial")] * 2)
        self.assertEqual(packet["recommended_model_id"], "model-b")
        self.assertEqual(packet["goal"], self.goal)
        self.assertEqual(packet["complexity_level"], "L1")
        self.assertEqual(packet["reason"], "previous_attempt_failed")
        self.assertEqual(packet["completed_actions"], ["Read fixture"])
        self.assertEqual(packet["remaining_actions"], ["Summarize"])
        self.assertEqual(packet["errors"], [{"attempt_id": "first", "error_type": "no_progress"}])
        self.assertEqual(packet["artifacts"][0]["sha256"], saved["sha256"])
        self.assertNotIn("Synthetic partial result", str(packet))
        self.assertFalse(packet["execution_allowed"])
        self.assertFalse(packet["paid_requests_allowed"])
        self.assertTrue(model_b(packet)["success"])
        self.assertEqual(self.finance.get_budget()["spent_kopecks"], 0)

    def test_context_budget_and_scope(self):
        packet = self.plan(remaining_actions=[str(i) + "x" * 499 for i in range(12)])
        self.assertTrue(packet["truncated"])
        self.assertLessEqual(self.handoff._size(packet) + 256 + 128, 2048)
        self.assertEqual(packet["task_id"], "task")
        self.assertEqual(packet["source_attempt_id"], "first")
        self.assertEqual(packet["goal"], self.goal)
        self.assertEqual(packet["complexity_level"], "L1")
        self.assertIsNotNone(packet["recommended_model_id"])
        self.assertGreater(packet["catalog_revision"], 0)
        self.assertFalse(packet["execution_allowed"])
        self.assertFalse(packet["paid_requests_allowed"])
        self.fail("other", "foreign", "model-a")
        self.memory.save_text_artifact(b"other", b"foreign", "partial", "Foreign text")
        with self.assertRaisesRegex(HandoffDenied, "artifact_scope_mismatch"):
            self.plan(artifacts=[("foreign", "partial")])
        with self.assertRaisesRegex(HandoffDenied, "task_goal_mismatch"):
            self.handoff.plan("task", "first", goal="Different goal")
        with self.assertRaisesRegex(ValueError, "handoff_source_unavailable"):
            self.handoff.plan("task", "foreign", goal=self.goal)

    def test_corrupt_artifact_refused(self):
        self.memory.save_text_artifact(b"task", b"first", "result", "Original")
        with closing(sqlite3.connect(self.memory.path)) as conn, conn:
            conn.execute("UPDATE artifact_contents SET body=?", (b"Changed",))
        with self.assertRaisesRegex(HandoffDenied, "artifact_unavailable_or_invalid"):
            self.plan(artifacts=[("first", "result")])

    def test_three_unique_failed_attempts_block_handoff(self):
        self.errors.record_error("task", "first", "tool_error", "1" * 64)
        self.assertEqual(self.errors.get_error_count("task"), 1)
        self.plan()
        self.fail("task", "second", "model-b")
        self.fail("task", "third", "model-a")
        with self.assertRaisesRegex(HandoffDenied, "attempt_limit"):
            self.handoff.plan("task", "third", goal=self.goal)
        self.assertFalse(self.attempts.start_attempt("task", "fourth")["created"])

    def test_emergency_stop_and_financial_lock(self):
        with self.db.transaction() as connection:
            now = self.db._now_utc()
            connection.execute(
                """INSERT INTO financial_lock(lock_id,reason,triggered_at_utc,financial_date_msk)
                   VALUES ('fixture','fixture',?,?)""",
                (now.isoformat(), self.db._moscow_date_from_utc(now)),
            )
        with self.assertRaisesRegex(HandoffDenied, "financial_lock_or_clock"):
            self.plan()
        EmergencyShutdown(self.db).trigger()
        with self.assertRaisesRegex(HandoffDenied, "emergency_stop"):
            self.plan()

    def test_ranking_is_deterministic_with_sufficient_observed_history(self):
        from unittest.mock import patch
        from src.router import TaskRouter

        evidence = {"models": [
            {"model_id": "model-a", "sufficient_sample": True,
             "success_rate_percent": 95, "average_duration_seconds": 4},
            {"model_id": "model-b", "sufficient_sample": True,
             "success_rate_percent": 85, "average_duration_seconds": 1},
        ]}
        router = TaskRouter(None, self.finance)
        parameters = {"tokens": (10, 10, 0, 0, 0), "complexity_level": "L1"}
        with patch("src.router.ModelEffectiveness.get_model_effectiveness", return_value=evidence):
            for mode, model in (("free_only", "model-a"), ("cost", "model-a"),
                                ("balanced", "model-a"), ("quality", "model-a"), ("speed", "model-b")):
                with self.subTest(mode=mode):
                    first = router.recommend(self.goal, mode=mode, **parameters)
                    self.assertEqual(first["recommended_model_id"], model)
                    self.assertEqual(first, router.recommend(self.goal, mode=mode, **parameters))

    def test_routing_modes_cannot_override_trusted_agent_scope(self):
        from src.router import TaskRouter

        policy = {
            "task_agents": {"task": "agent"},
            "agent_limits": {"agent": {"daily": 100}},
            "free_agent_limits": {"agent": {"day": (3, 4096)}},
            "agent_scope": {"agent": {"models": ["model-b"], "providers": ["provider"]}},
            "per_request_limit": 100, "provider_daily_limits": {}, "model_daily_limits": {},
        }
        controller = FinanceController(self.db, financial_policy=policy)
        router = TaskRouter(None, controller)
        parameters = {"tokens": (30, 10, 0, 0, 0), "complexity_level": "L1", "task_id": "task"}
        for mode in ("balanced", "free_only", "cost", "quality", "speed"):
            with self.subTest(mode=mode):
                result = router.recommend(self.goal, mode=mode, **parameters)
                self.assertEqual(result["recommended_model_id"], "model-b")
                self.assertIn({"model_id": "model-a", "reason": "agent_scope"}, result["excluded_candidates"])
                self.assertEqual(result["quality"], "unknown")
        self.assertEqual(router.recommend(self.goal, **{**parameters, "task_id": "other"})["reason"],
                         "unknown_agent")
        self.assertIsNone(router.recommend(self.goal, **parameters, streaming=True)["recommended_model_id"])

    def test_router_explains_exhausted_free_quota_without_paid_fallback(self):
        from src.router import TaskRouter

        with self.db.transaction() as connection:
            connection.execute("UPDATE providers SET daily_limit_kopecks=10000,individual_limit_kopecks=10000")
        self.catalog.set_tariff("model-b", [1, 0, 0, 0, 0])
        self.assertTrue(self.finance.free_quota.reserve("held", "model-a", 64))
        result = TaskRouter(None, self.finance).recommend(
            self.goal, tokens=(32, 16, 0, 0, 0), complexity_level="L1",
        )
        self.assertIsNone(result["recommended_model_id"])
        self.assertEqual(result["reason"], "free_quota_unavailable")
        self.assertEqual({item["model_id"]: item["reason"] for item in result["excluded_candidates"]}, {
            "model-a": "free_quota_unavailable",
            "model-b": "paid_fallback_requires_explicit_selection",
        })

    def test_paid_candidate_requires_approval(self):
        with self.db.transaction() as connection:
            connection.execute("UPDATE providers SET daily_limit_kopecks=10000,individual_limit_kopecks=10000")
        self.catalog.set_tariff("model-b", [1, 0, 0, 0, 0])
        with self.assertRaisesRegex(HandoffDenied, "approval_required"):
            self.plan()
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 0)
