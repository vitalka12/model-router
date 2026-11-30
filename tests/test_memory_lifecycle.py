import sqlite3
import tempfile
import unittest
from contextlib import closing
from hashlib import sha256

from src.memory_adapter import MemoryAdapter
from src.memory_lifecycle import MemoryLifecycleError, apply, plan

NOW = "2026-11-30T00:00:00Z"
OLD = "2020-01-01T00:00:00Z"


def ref(value):
    return sha256(value).hexdigest()


class MemoryLifecycleTests(unittest.TestCase):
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

    def count_contents(self, text=None):
        with closing(sqlite3.connect(self.memory.path)) as connection:
            if text is None:
                return connection.execute("SELECT count(*) FROM artifact_contents").fetchone()[0]
            return connection.execute(
                "SELECT count(*) FROM artifact_contents WHERE digest=?", (sha256(text.encode()).hexdigest(),),
            ).fetchone()[0]

    def test_count_retention_keeps_newest_and_is_idempotent(self):
        for text in ("v1", "v2", "v3"):
            self.save(text)
        value = plan(self.memory, policy={"max_age_days": 0, "max_versions_per_scope": 2}, now_utc=NOW)
        self.assertEqual([entry["version"] for entry in value["delete"]], [1])
        self.assertEqual(apply(self.memory, value), {"deleted": 1, "contents_deleted": 1, "dry_run": False})
        self.assertEqual(self.memory.get_text_artifact(*self.scope)["version"], 3)
        self.assertEqual(self.memory.get_text_artifact(*self.scope, version=2)["text"], "v2")
        with self.assertRaises(KeyError):
            self.memory.get_text_artifact(*self.scope, version=1)
        self.assertEqual(plan(self.memory, policy={"max_age_days": 0, "max_versions_per_scope": 2},
                              now_utc=NOW)["count"], 0)

    def test_age_retention_never_removes_newest(self):
        for text in ("v1", "v2", "v3"):
            self.save(text)
        self.set_time(1, OLD)
        self.set_time(2, OLD)
        value = plan(self.memory, policy={"max_age_days": 30, "max_versions_per_scope": 10}, now_utc=NOW)
        self.assertEqual(sorted(entry["version"] for entry in value["delete"]), [1, 2])
        apply(self.memory, value)
        self.assertEqual(self.memory.get_text_artifact(*self.scope)["text"], "v3")
        self.assertEqual(value["cutoff_utc"], "2026-10-31T00:00:00Z")

    def test_unknown_timestamp_is_not_age_deleted(self):
        self.save("v1")
        self.save("v2")
        self.set_time(1, "")
        value = plan(self.memory, policy={"max_age_days": 1, "max_versions_per_scope": 10}, now_utc=NOW)
        self.assertEqual(value["count"], 0)

    def test_scope_isolation(self):
        other = (b"other", b"attempt", "result")
        for text in ("a1", "a2", "a3"):
            self.save(text)
        self.save("b1", other)
        value = plan(self.memory, policy={"max_age_days": 0, "max_versions_per_scope": 1}, now_utc=NOW)
        self.assertEqual(len(value["delete"]), 2)
        self.assertTrue(all(entry["task_ref"] == ref(b"task") for entry in value["delete"]))
        apply(self.memory, value)
        self.assertEqual(self.memory.get_text_artifact(*other)["text"], "b1")
        self.assertEqual(self.memory.get_text_artifact(*self.scope)["text"], "a3")

    def test_trusted_roles_and_policy_validation(self):
        model = MemoryAdapter(self.directory, role="model")
        with self.assertRaises(PermissionError):
            plan(model)
        with self.assertRaises(PermissionError):
            apply(model, {"delete": []})
        for invalid in ({"max_age_days": -1}, {"max_age_days": True},
                        {"max_versions_per_scope": 0}, {"max_versions_per_scope": 10001},
                        {"extra": 1}, ["not", "a", "policy"]):
            with self.subTest(invalid=invalid), self.assertRaises(MemoryLifecycleError):
                plan(self.memory, policy=invalid)
        with self.assertRaises(MemoryLifecycleError):
            plan(self.memory, now_utc="not-a-time")
        with self.assertRaises(MemoryLifecycleError):
            apply(self.memory, {"delete": [{"bad": 1}]})
        with self.assertRaises(MemoryLifecycleError):
            apply(self.memory, {"delete": "not-a-list"})
        with self.assertRaises(MemoryLifecycleError):
            apply(self.memory, {"delete": []}, dry_run=1)

    def test_dry_run_does_not_delete_and_stale_plan_rolls_back(self):
        for text in ("v1", "v2", "v3"):
            self.save(text)
        value = plan(self.memory, policy={"max_age_days": 0, "max_versions_per_scope": 1}, now_utc=NOW)
        self.assertEqual(apply(self.memory, value, dry_run=True),
                         {"deleted": 2, "contents_deleted": 0, "dry_run": True})
        self.assertEqual(self.memory.get_text_artifact(*self.scope, version=1)["text"], "v1")
        with closing(sqlite3.connect(self.memory.path)) as connection, connection:
            connection.execute(
                """DELETE FROM text_artifacts
                   WHERE task_ref=? AND attempt_ref=? AND name=? AND version=1""",
                (ref(b"task"), ref(b"attempt"), "result"),
            )
        with self.assertRaisesRegex(MemoryLifecycleError, "stale"):
            apply(self.memory, value)
        self.assertEqual(self.memory.get_text_artifact(*self.scope, version=2)["text"], "v2")

    def test_shared_content_is_retained_and_unique_orphans_removed(self):
        other = (b"other", b"attempt", "result")
        third = (b"third", b"attempt", "result")
        self.save("shared")
        self.save("a-new")
        self.save("shared", other)
        self.save("unique-old", third)
        self.save("third-new", third)
        value = plan(self.memory, policy={"max_age_days": 0, "max_versions_per_scope": 1}, now_utc=NOW)
        self.assertEqual(len(value["delete"]), 2)
        self.assertEqual(apply(self.memory, value),
                         {"deleted": 2, "contents_deleted": 1, "dry_run": False})
        self.assertEqual(self.count_contents("shared"), 1)
        self.assertEqual(self.count_contents("unique-old"), 0)
        self.assertEqual(self.memory.get_text_artifact(*other)["text"], "shared")
        self.assertEqual(self.memory.get_text_artifact(*third)["text"], "third-new")

    def test_protected_names_are_never_deleted(self):
        protected_scope = (b"task", b"attempt", "goal")
        for text in ("g1", "g2", "g3"):
            self.save(text, protected_scope)
        for text in ("r1", "r2"):
            self.save(text)
        value = plan(self.memory, policy={"max_age_days": 0, "max_versions_per_scope": 1},
                     now_utc=NOW)
        self.assertEqual({entry["name"] for entry in value["delete"]}, {"result"})
        apply(self.memory, value)
        self.assertEqual(self.memory.get_text_artifact(*protected_scope, version=1)["text"], "g1")
        self.assertEqual(self.memory.get_text_artifact(*protected_scope, version=3)["text"], "g3")

    def test_plan_and_result_never_expose_artifact_bodies(self):
        self.save("old-body-must-not-leak")
        self.save("new-body")
        value = plan(self.memory, policy={"max_age_days": 0, "max_versions_per_scope": 1}, now_utc=NOW)
        self.assertNotIn("old-body-must-not-leak", str(value))
        result = apply(self.memory, value)
        self.assertNotIn("old-body-must-not-leak", str(result))


if __name__ == "__main__":
    unittest.main()
