import tempfile
import unittest
from pathlib import Path

from src.learning import PROFILES
from src.learning_store import LearningStore, LearningStoreError


def proposal(baseline, candidate, improvement=10):
    return {
        "baseline": {"profile": baseline},
        "candidate": {"profile": candidate},
        "improvement_ppm": improvement,
        "recommended": improvement > 0,
        "activation_required": True,
        "active": False,
        "applied": False,
    }


class LearningStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = temp.name
        self.clock = [1000]
        self.store = LearningStore(self.directory, clock=lambda: self.clock[0])
        self.store.initialize()

    def test_record_and_history_store_profiles_only(self):
        first = self.store.record(proposal(PROFILES["cost"], PROFILES["quality"]))
        second = self.store.record(proposal(PROFILES["quality"], PROFILES["speed"], 5))
        self.assertLess(first, second)
        history = self.store.history()
        self.assertEqual([item["proposal_id"] for item in history], [second, first])
        self.assertEqual(history[1]["baseline"], PROFILES["cost"])
        self.assertEqual(history[1]["candidate"], PROFILES["quality"])
        self.assertNotIn("train", str(history))
        self.assertNotIn("holdout", str(history))

    def test_activation_requires_owner_and_improvement(self):
        improving = self.store.record(proposal(PROFILES["cost"], PROFILES["quality"]))
        flat = self.store.record(proposal(PROFILES["cost"], PROFILES["speed"], 0))
        with self.assertRaises(PermissionError):
            self.store.activate(improving)
        with self.assertRaisesRegex(LearningStoreError, "without improvement"):
            self.store.activate(flat, owner=True)
        result = self.store.activate(improving, owner=True)
        self.assertTrue(result["active"])
        self.assertEqual(result["profile"], PROFILES["quality"])
        self.assertEqual(self.store.active_profile()["proposal_id"], improving)
        self.assertTrue(self.store.history()[0]["active"] is False)
        self.assertTrue(self.store.history()[1]["active"])

    def test_persistence_and_rollback(self):
        first = self.store.record(proposal(PROFILES["cost"], PROFILES["quality"]))
        second = self.store.record(proposal(PROFILES["quality"], PROFILES["speed"], 20))
        self.store.activate(first, owner=True)
        reloaded = LearningStore(self.directory, clock=lambda: self.clock[0])
        self.assertEqual(reloaded.active_profile()["proposal_id"], first)
        reloaded.activate(second, owner=True)
        self.assertEqual(reloaded.active_profile()["profile"], PROFILES["speed"])
        reloaded.activate(first, owner=True)
        self.assertEqual(reloaded.active_profile()["profile"], PROFILES["quality"])
        active = [item["proposal_id"] for item in reloaded.history() if item["active"]]
        self.assertEqual(active, [first])
        self.assertEqual(Path(self.directory, "model-router-learning.sqlite3").is_file(), True)

    def test_validation_fails_closed(self):
        with self.assertRaises(LearningStoreError):
            self.store.record(["not", "a", "proposal"])
        for invalid in (
            proposal(PROFILES["cost"], PROFILES["quality"], True),
            {**proposal(PROFILES["cost"], PROFILES["quality"]), "applied": True},
            {**proposal(PROFILES["cost"], PROFILES["quality"]), "active": True},
            {**proposal(PROFILES["cost"], PROFILES["quality"], 0), "recommended": True},
            {**proposal(PROFILES["cost"], PROFILES["quality"]), "baseline": {"profile": {"quality": 1000}}},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(LearningStoreError):
                self.store.record(invalid)
        with self.assertRaises(LearningStoreError):
            self.store.activate(0, owner=True)
        with self.assertRaises(LearningStoreError):
            self.store.activate(999, owner=True)
        with self.assertRaises(LearningStoreError):
            self.store.history(limit=0)

    def test_uninitialized_store_is_refused(self):
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaisesRegex(LearningStoreError, "not initialized"):
                LearningStore(empty).history()


if __name__ == "__main__":
    unittest.main()
