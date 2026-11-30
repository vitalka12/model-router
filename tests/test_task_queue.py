import tempfile
import unittest

from src.task_queue import QueueError, TaskQueue


class TaskQueueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = temp.name
        self.clock = [1000]
        self.queue = TaskQueue(
            self.directory, max_running=2, max_per_agent=1, clock=lambda: self.clock[0],
        )
        self.queue.initialize()

    def test_enqueue_is_idempotent_and_conflicts_are_rejected(self):
        self.assertTrue(self.queue.enqueue("op1", "agent-a", "task1")["queued"])
        duplicate = self.queue.enqueue("op1", "agent-a", "task1")
        self.assertFalse(duplicate["queued"])
        self.assertEqual(duplicate["reason"], "duplicate")
        with self.assertRaisesRegex(QueueError, "conflict"):
            self.queue.enqueue("op1", "agent-b", "task1")
        with self.assertRaisesRegex(QueueError, "conflict"):
            self.queue.enqueue("op1", "agent-a", "task2")

    def test_per_agent_limit_releases_after_completion(self):
        self.assertTrue(self.queue.enqueue("op1", "agent-a", "task1")["queued"])
        limited = self.queue.enqueue("op2", "agent-a", "task2")
        self.assertFalse(limited["queued"])
        self.assertEqual(limited["reason"], "agent_limit")
        claimed = self.queue.claim("agent-a")
        self.assertEqual(claimed["operation_id"], "op1")
        self.assertTrue(self.queue.complete("op1"))
        self.assertTrue(self.queue.enqueue("op2", "agent-a", "task2")["queued"])

    def test_priority_order_and_global_running_limit(self):
        queue = TaskQueue(self.directory, max_running=2, max_per_agent=2, clock=lambda: self.clock[0])
        queue.initialize()
        self.assertTrue(queue.enqueue("low", "agent-a", "task1", priority=0)["queued"])
        self.assertTrue(queue.enqueue("high", "agent-a", "task2", priority=10)["queued"])
        first = queue.claim("agent-a")
        self.assertEqual(first["operation_id"], "high")
        self.assertTrue(queue.complete("high"))
        second = queue.claim("agent-a")
        self.assertEqual(second["operation_id"], "low")

    def test_global_limit_between_agents(self):
        queue = TaskQueue(self.directory, max_running=1, max_per_agent=2, clock=lambda: self.clock[0])
        queue.initialize()
        queue.enqueue("op1", "agent-a", "task1")
        queue.enqueue("op2", "agent-b", "task2")
        self.assertEqual(queue.claim("agent-a")["operation_id"], "op1")
        self.assertIsNone(queue.claim("agent-b"))
        queue.complete("op1")
        self.assertEqual(queue.claim("agent-b")["operation_id"], "op2")

    def test_cancel_and_complete_transitions(self):
        self.queue.enqueue("op1", "agent-a", "task1", priority=5)
        self.assertTrue(self.queue.cancel("op1"))
        self.assertFalse(self.queue.cancel("op1"))
        self.assertIsNone(self.queue.claim("agent-a"))
        self.queue.enqueue("op2", "agent-a", "task2", priority=5)
        self.queue.claim("agent-a")
        with self.assertRaisesRegex(QueueError, "not cancellable"):
            self.queue.cancel("op2")
        self.assertTrue(self.queue.complete("op2"))
        self.assertFalse(self.queue.complete("op2"))
        self.queue.enqueue("op3", "agent-a", "task3")
        with self.assertRaisesRegex(QueueError, "not running"):
            self.queue.complete("op3")

    def test_lost_lease_becomes_uncertain_and_is_not_retried(self):
        self.queue.enqueue("op1", "agent-a", "task1")
        self.assertEqual(self.queue.claim("agent-a", lease_seconds=10)["operation_id"], "op1")
        self.clock[0] += 20
        self.assertEqual(self.queue.recover(), 1)
        self.assertEqual(self.queue.status("op1")["state"], "uncertain")
        self.assertIsNone(self.queue.claim("agent-a"))
        with self.assertRaisesRegex(QueueError, "not running"):
            self.queue.complete("op1")
        self.queue.enqueue("op2", "agent-a", "task2")
        self.assertEqual(self.queue.claim("agent-a")["operation_id"], "op2")

    def test_validation_and_uninitialized_queue(self):
        with self.assertRaises(QueueError):
            TaskQueue(self.directory, max_running=0)
        with self.assertRaises(QueueError):
            TaskQueue(self.directory, max_per_agent=True)
        for operation, agent, task in (("", "a", "t"), ("op", "bad id", "t"), ("op", "a", "t" * 200)):
            with self.subTest(operation=operation), self.assertRaises(QueueError):
                self.queue.enqueue(operation, agent, task)
        with self.assertRaises(QueueError):
            self.queue.enqueue("op", "agent", "task", priority=True)
        with self.assertRaises(QueueError):
            self.queue.enqueue("op", "agent", "task", payload_digest="bad")
        with self.assertRaises(QueueError):
            self.queue.claim("agent", lease_seconds=0)
        with self.assertRaises(QueueError):
            self.queue.status("missing")
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaisesRegex(QueueError, "not initialized"):
                TaskQueue(empty).enqueue("op", "agent", "task")


if __name__ == "__main__":
    unittest.main()
