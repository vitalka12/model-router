import sqlite3
import tempfile
import unittest
from contextlib import closing
from hashlib import sha256

from src.memory_adapter import MemoryAdapter
from src.memory_scheduler import MemoryRetentionScheduler

NOW = "2026-11-30T00:00:00Z"
OLD = "2020-01-01T00:00:00Z"


def ref(value):
    return sha256(value).hexdigest()


class MemorySchedulerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = temp.name
        self.memory = MemoryAdapter(self.directory, role="controller")
        self.memory.initialize()
        self.scope = (b"task", b"attempt", "result")

    def save(self, text, scope=None):
        return self.memory.save_text_artifact(*(scope or self.scope), text)["version"]

    def set_time(self, version, value, scope=None):
        task, attempt, name = scope or self.scope
        with closing(sqlite3.connect(self.memory.path)) as connection, connection:
            connection.execute(
                """UPDATE text_artifacts SET created_at_utc=?
                   WHERE task_ref=? AND attempt_ref=? AND name=? AND version=?""",
                (value, ref(task), ref(attempt), name, version),
            )

    def test_tick_applies_retention_and_reports_status(self):
        for text in ("v1", "v2", "v3"):
            self.save(text)
        self.set_time(1, OLD)
        scheduler = MemoryRetentionScheduler(
            self.memory, policy={"max_age_days": 30, "max_versions_per_scope": 10},
            clock=lambda: NOW,
        )
        result = scheduler.tick()
        self.assertEqual(result["planned"], 1)
        self.assertEqual(result["deleted"], 1)
        self.assertEqual(scheduler.status()["last_run"], NOW)
        self.assertIsNone(scheduler.status()["last_error"])
        self.assertEqual(self.memory.get_text_artifact(*self.scope)["text"], "v3")

    def test_restart_is_idempotent_and_status_persists_in_instance(self):
        self.save("v1")
        self.save("v2")
        scheduler = MemoryRetentionScheduler(
            self.memory, policy={"max_age_days": 0, "max_versions_per_scope": 1},
            clock=lambda: NOW,
        )
        self.assertEqual(scheduler.tick()["deleted"], 1)
        restarted = MemoryRetentionScheduler(
            self.memory, policy={"max_age_days": 0, "max_versions_per_scope": 1},
            clock=lambda: NOW,
        )
        self.assertEqual(restarted.tick()["planned"], 0)

    def test_protected_names_survive_scheduler(self):
        protected = (b"task", b"attempt", "architecture")
        for text in ("a1", "a2", "a3"):
            self.save(text, protected)
        scheduler = MemoryRetentionScheduler(
            self.memory, policy={"max_age_days": 0, "max_versions_per_scope": 1},
            clock=lambda: NOW,
        )
        self.assertEqual(scheduler.tick()["deleted"], 0)
        self.assertEqual(self.memory.get_text_artifact(*protected, version=1)["text"], "a1")

    def test_read_only_role_cannot_run_scheduler(self):
        reader = MemoryAdapter(self.directory, role="model")
        scheduler = MemoryRetentionScheduler(reader, clock=lambda: NOW)
        with self.assertRaises(PermissionError):
            scheduler.tick()
        self.assertEqual(scheduler.status()["last_error"], "PermissionError")


if __name__ == "__main__":
    unittest.main()
