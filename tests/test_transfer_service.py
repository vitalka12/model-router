import unittest

from src.owner_ipc import _READ
from src.transfer_service import TransferService
from src.task_transfer import TransferDenied


class TransferServiceTests(unittest.TestCase):
    def test_missing_memory_directory_fails_closed(self):
        service = TransferService("router.sqlite3", None, None)
        with self.assertRaisesRegex(TransferDenied, "memory_directory_unavailable"):
            service.prepare("task", "first", goal="Goal")

    def test_owner_ipc_exposes_transfer_prepare(self):
        self.assertIn("prepare", _READ["transfer"])


if __name__ == "__main__":
    unittest.main()
