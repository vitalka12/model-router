import unittest

from src.task_transfer import TaskTransfer, TransferDenied, validate_package


def package(**overrides):
    value = {
        "task_id": "task", "source_attempt_id": "first", "goal": "Goal",
        "complexity_level": "L1", "recommended_model_id": "model-b",
        "catalog_revision": 7, "execution_allowed": False,
        "paid_requests_allowed": False, "trust": "untrusted",
    }
    value.update(overrides)
    return value


STATE = {"catalog_revision": 7, "stopped": False, "attempt_count": 2}


class FakeHandoff:
    def __init__(self, value):
        self.value = value

    def plan(self, task_id, source_attempt_id, *, goal, **options):
        return dict(self.value)


class TaskTransferTests(unittest.TestCase):
    def test_two_attempts_can_transfer_and_third_failure_is_denied(self):
        result = validate_package(package(), state=STATE)
        self.assertEqual(result["target_model_id"], "model-b")
        self.assertFalse(result["execution_allowed"])
        self.assertFalse(result["paid_requests_allowed"])
        with self.assertRaisesRegex(TransferDenied, "attempt_limit"):
            validate_package(package(), state={**STATE, "attempt_count": 3})

    def test_stop_and_stale_catalog_are_denied(self):
        with self.assertRaisesRegex(TransferDenied, "emergency_stop"):
            validate_package(package(), state={**STATE, "stopped": True})
        with self.assertRaisesRegex(TransferDenied, "catalog_changed"):
            validate_package(package(), state={**STATE, "catalog_revision": 8})

    def test_model_and_execution_flags_are_enforced(self):
        with self.assertRaisesRegex(TransferDenied, "model_mismatch"):
            validate_package(package(), state=STATE, model_id="model-a")
        for field in ("execution_allowed", "paid_requests_allowed"):
            with self.subTest(field=field), self.assertRaisesRegex(TransferDenied, "execution_not_allowed"):
                validate_package(package(**{field: True}), state=STATE)

    def test_invalid_packages_and_state_fail_closed(self):
        for invalid in (
            {"task_id": "task"},
            package(goal=""),
            package(catalog_revision="7"),
            package(trust=None),
            ["not", "a", "package"],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(TransferDenied):
                validate_package(invalid, state=STATE)
        for invalid in (
            {"catalog_revision": 7, "stopped": False},
            {"catalog_revision": -1, "stopped": False, "attempt_count": 0},
            {"catalog_revision": 7, "stopped": 0, "attempt_count": 0},
            {"catalog_revision": 7, "stopped": False, "attempt_count": True},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(TransferDenied):
                validate_package(package(), state=invalid)

    def test_prepare_rechecks_state_after_handoff(self):
        transfer = TaskTransfer(FakeHandoff(package()))
        result = transfer.prepare("task", "first", goal="Goal", state=STATE)
        self.assertTrue(result["transfer_allowed"])
        self.assertEqual(result["package"]["recommended_model_id"], "model-b")
        with self.assertRaisesRegex(TransferDenied, "attempt_limit"):
            transfer.prepare("task", "first", goal="Goal", state={**STATE, "attempt_count": 3})

    def test_accept_rechecks_package_without_changes(self):
        transfer = TaskTransfer(FakeHandoff(package()))
        self.assertEqual(transfer.accept(package(), state=STATE, model_id="model-b"), {
            "transfer_allowed": True, "target_model_id": "model-b",
            "execution_allowed": False, "paid_requests_allowed": False, "reason": "ready",
        })

    def test_prepare_packs_context_and_preserves_goal(self):
        transfer = TaskTransfer(FakeHandoff(package()))
        result = transfer.prepare(
            "task", "first", goal="Goal", state=STATE,
            context_items=[
                {"kind": "constraint", "text": "Rule", "priority": 2},
                {"kind": "optional", "text": "x" * 4000, "priority": 0},
            ],
            context_max_tokens=200,
        )
        self.assertIn("context", result)
        self.assertEqual(result["context"]["items"][0]["kind"], "goal")
        self.assertEqual(result["context"]["items"][0]["text"], "Goal")
        self.assertTrue(result["context"]["required_preserved"])
        self.assertTrue(result["context"]["truncated"])
        self.assertFalse(result["context"]["execution_allowed"])

    def test_incomplete_or_invalid_context_request_is_denied(self):
        transfer = TaskTransfer(FakeHandoff(package()))
        with self.assertRaisesRegex(TransferDenied, "incomplete"):
            transfer.prepare("task", "first", goal="Goal", state=STATE,
                             context_items=[{"kind": "goal", "text": "Goal"}])
        with self.assertRaisesRegex(TransferDenied, "incomplete"):
            transfer.prepare("task", "first", goal="Goal", state=STATE, context_max_tokens=10)
        with self.assertRaisesRegex(TransferDenied, "invalid context items"):
            transfer.prepare("task", "first", goal="Goal", state=STATE,
                             context_items="not-a-list", context_max_tokens=10)
        with self.assertRaisesRegex(TransferDenied, "context: context substitution"):
            transfer.prepare(
                "task", "first", goal="Goal", state=STATE,
                context_items=[{"kind": "artifact", "text": "body", "priority": 1,
                                "sha256": "0" * 64}],
                context_max_tokens=1000,
            )


if __name__ == "__main__":
    unittest.main()
