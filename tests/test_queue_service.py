import tempfile
import unittest

from src.owner_ipc import _READ, _WRITE
from src.queue_service import QueueService
from src.task_queue import QueueError


class QueueServiceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = temp.name
        self.clock = [1000]
        self.service = QueueService(
            self.directory, max_running=2, max_per_agent=2, clock=lambda: self.clock[0],
        )
        self.service.initialize()

    def test_status_priority_cancel_and_recover(self):
        self.service.queue.enqueue("op1", "agent-a", "task-1", priority=0)
        self.service.queue.enqueue("op2", "agent-a", "task-2", priority=0)
        status = self.service.status()
        self.assertTrue(status["initialized"])
        self.assertEqual(status["stats"], {"queued": 2})
        self.assertEqual(len(status["rows"]), 2)
        self.assertEqual(self.service.set_priority("op2", 10), {"updated": True})
        claimed = self.service.queue.claim("agent-a")
        self.assertEqual(claimed["operation_id"], "op2")
        self.assertEqual(self.service.cancel("op1"), {"cancelled": True})
        self.clock[0] += 3600
        self.assertEqual(self.service.recover(), {"recovered": 1})
        self.assertEqual(self.service.status()["stats"], {"cancelled": 1, "uncertain": 1})
        with self.assertRaisesRegex(QueueError, "not queued"):
            self.service.set_priority("op2", 5)

    def test_uninitialized_status_and_recover(self):
        with tempfile.TemporaryDirectory() as empty:
            service = QueueService(empty)
            self.assertFalse(service.status()["initialized"])
            with self.assertRaisesRegex(QueueError, "not initialized"):
                service.recover()

    def test_owner_ipc_exposes_queue_groups(self):
        self.assertIn("status", _READ["queue"])
        self.assertEqual(_WRITE["queue"], {"recover", "cancel", "set_priority"})


if __name__ == "__main__":
    unittest.main()
