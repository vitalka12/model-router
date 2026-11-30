import tempfile
import unittest
from pathlib import Path

from src.database import DatabaseManager
from src.attempt_manager import AttemptManager
from src.error_tracker import ErrorTracker
from src.loop_detector import LoopDetector
from src.escalation import EscalationManager
from src.model_effectiveness import ModelEffectiveness


class TestStage06Lifecycle(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        self.path = Path(self.tmp.name) / "router.sqlite3"
        self.db = DatabaseManager(str(self.path))
        self.db.initialize(110000)

        self.attempts = AttemptManager(self.db)
        self.errors = ErrorTracker(self.db)
        self.loops = LoopDetector(self.db)
        self.escalation = EscalationManager(self.db)

        with self.db.transaction() as c:
            c.execute(
                """INSERT INTO tasks
                   (task_id, status, complexity_level, user_query_hash, financial_date_msk)
                   VALUES ('task1', 'pending', 'L2', 'test_hash', '2026-01-01')"""
            )

    def fail_attempt(self, attempt_id, digest="a" * 64):
        result = self.attempts.start_attempt(
            "task1", attempt_id
        )
        self.assertTrue(result["created"])

        return self.errors.record_error(
            "task1", attempt_id, "tool_error", digest
        )

    def test_01_start_attempt(self):
        result = self.attempts.start_attempt("task1", "a1")
        self.assertTrue(result["created"])
        self.assertFalse(result["execution_allowed"])

    def test_02_duplicate_attempt(self):
        self.attempts.start_attempt("task1", "a1")
        result = self.attempts.start_attempt("task1", "a1")
        self.assertFalse(result["created"])
        self.assertTrue(result["deduplicated"])

    def test_03_parallel_attempt_denied(self):
        self.attempts.start_attempt("task1", "a1")
        result = self.attempts.start_attempt("task1", "a2")
        self.assertFalse(result["created"])
        self.assertEqual(
            result["reason"], "attempt_already_pending"
        )

    def test_04_duplicate_error(self):
        self.fail_attempt("a1")

        result = self.errors.record_error(
            "task1", "a1", "tool_error", "a" * 64
        )

        self.assertTrue(result["deduplicated"])
        self.assertEqual(result["error_count"], 1)

    def test_05_multiple_errors_one_attempt(self):
        self.fail_attempt("a1")

        self.errors.record_error(
            "task1", "a1", "tool_error", "b" * 64
        )

        self.assertEqual(
            self.errors.get_error_count("task1"), 1
        )

    def test_06_loop_detected(self):
        self.fail_attempt("a1")
        self.fail_attempt("a2")

        result = self.loops.check_loop("task1")

        self.assertTrue(result["loop_detected"])
        self.assertEqual(result["repeated_attempts"], 2)
        self.assertFalse(result["escalation_required"])

    def test_07_different_errors_not_loop(self):
        self.fail_attempt("a1", "a" * 64)
        self.fail_attempt("a2", "b" * 64)

        result = self.loops.check_loop("task1")
        self.assertFalse(result["loop_detected"])

    def test_08_three_failures_block(self):
        for i in range(3):
            self.fail_attempt(f"a{i}")

        result = self.attempts.start_attempt("task1", "a4")

        self.assertFalse(result["created"])
        self.assertEqual(result["failed_attempts"], 3)

        state = self.loops.check_loop("task1")
        self.assertTrue(state["routing_blocked"])
        self.assertEqual(state["task_status"], "blocked")

    def test_09_escalation(self):
        for i in range(3):
            self.fail_attempt(f"a{i}")

        result = self.escalation.check_escalation("task1")

        self.assertTrue(result["escalation_required"])
        self.assertEqual(result["recommended_level"], "L3")
        self.assertTrue(result["requires_owner_decision"])
        self.assertFalse(result["execution_allowed"])

    def test_10_restart_preserves_block(self):
        for i in range(3):
            self.fail_attempt(f"a{i}")

        reopened = DatabaseManager(str(self.path))
        result = AttemptManager(reopened).start_attempt(
            "task1", "a4"
        )

        self.assertFalse(result["created"])
        self.assertEqual(result["failed_attempts"], 3)

    def test_11_success(self):
        self.attempts.start_attempt("task1", "a1")

        result = self.attempts.register_success(
            "task1", "a1"
        )

        self.assertTrue(result["success"])

        state = self.loops.check_loop("task1")
        self.assertEqual(state["task_status"], "completed")
        self.assertTrue(state["routing_blocked"])

    def test_12_success_idempotent(self):
        self.attempts.start_attempt("task1", "a1")
        self.attempts.register_success("task1", "a1")

        result = self.attempts.register_success(
            "task1", "a1"
        )

        self.assertTrue(result["deduplicated"])

    def test_13_failed_attempt_cannot_succeed(self):
        self.fail_attempt("a1")

        with self.assertRaises(ValueError):
            self.attempts.register_success("task1", "a1")

    def test_14_unknown_task(self):
        with self.assertRaises(KeyError):
            self.loops.check_loop("unknown")

    def test_15_empty_model_statistics(self):
        result = ModelEffectiveness(
            self.db
        ).get_model_effectiveness()

        self.assertEqual(result["count"], 0)
        self.assertFalse(result["paid_requests_allowed"])

    def test_16_unknown_model_statistics(self):
        with self.assertRaises(KeyError):
            ModelEffectiveness(
                self.db
            ).get_model_effectiveness("unknown")


if __name__ == "__main__":
    unittest.main()

