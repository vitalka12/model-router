import unittest

from src import learning


def record(model, success, cost, duration):
    return {"model_id": model, "success": success, "cost_kopecks": cost, "duration_ms": duration}


RECORDS = [
    record("a", True, 10, 100),
    record("a", False, 20, 200),
    record("b", True, 5, 50),
    record("b", True, 15, 150),
    record("c", False, 30, 300),
    record("c", True, 25, 250),
]


class LearningTests(unittest.TestCase):
    def test_split_is_deterministic_and_disjoint(self):
        first = learning.split_records(RECORDS, holdout_every=3)
        second = learning.split_records(RECORDS, holdout_every=3)
        self.assertEqual(first, second)
        self.assertTrue(first["disjoint"])
        self.assertEqual(len(first["train"]) + len(first["holdout"]), len(RECORDS))
        train = {tuple(sorted(item.items())) for item in first["train"]}
        holdout = {tuple(sorted(item.items())) for item in first["holdout"]}
        self.assertFalse(train & holdout)

    def test_holdout_change_does_not_affect_train_metrics(self):
        first = learning.evaluate(RECORDS, learning.PROFILES["balanced"], holdout_every=3)
        changed = [dict(item) for item in RECORDS]
        changed[0] = record("a", True, 999, 999)
        second = learning.evaluate(changed, learning.PROFILES["balanced"], holdout_every=3)
        self.assertEqual(first["train"], second["train"])
        self.assertNotEqual(first["holdout"], second["holdout"])

    def test_profiles_are_validated(self):
        for name in learning.MODES:
            self.assertEqual(learning.validate_profile(learning.PROFILES[name]), learning.PROFILES[name])
        for invalid in (
            {"quality": 1000}, {"quality": 500, "cost": 400, "speed": 0, "reliability": 0},
            {"quality": True, "cost": 1000, "speed": 0, "reliability": 0},
            {"quality": 1001, "cost": 0, "speed": 0, "reliability": -1},
            ["not", "a", "profile"],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(learning.LearningError):
                learning.validate_profile(invalid)

    def test_records_and_limits_are_validated(self):
        for invalid in (
            [record("a", True, -1, 10)],
            [record("a", True, 1, -1)],
            [record("a", 1, 1, 1)],
            [{"model_id": "a", "success": True, "cost_kopecks": 1}],
            [record("", True, 1, 1)],
            [record("a", True, 1, 1)],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(learning.LearningError):
                learning.evaluate(invalid, learning.PROFILES["balanced"])
        with self.assertRaises(learning.LearningError):
            learning.evaluate(RECORDS, learning.PROFILES["balanced"], holdout_every=1)
        with self.assertRaises(learning.LearningError):
            learning.split_records(RECORDS, holdout_every=11)

    def test_proposal_is_not_applied_without_owner(self):
        records = [record("a", True, 10 + i, 10 + i) for i in range(6)]
        proposal = learning.propose(
            records, baseline=learning.PROFILES["cost"], candidate=learning.PROFILES["quality"],
        )
        self.assertTrue(proposal["recommended"])
        self.assertTrue(proposal["activation_required"])
        self.assertFalse(proposal["active"])
        self.assertFalse(proposal["applied"])
        self.assertNotEqual(proposal["baseline"], proposal["candidate"])
        with self.assertRaises(PermissionError):
            learning.activate(proposal)
        activated = learning.activate(proposal, owner=True)
        self.assertEqual(activated, {
            "active": True, "profile": learning.PROFILES["quality"], "source": "owner_activation",
        })

    def test_rank_candidates_respects_profile(self):
        candidates = [
            {"model_id": "cheap", "max_cost_kopecks": 10},
            {"model_id": "quality", "max_cost_kopecks": 100},
        ]
        observations = {
            "cheap": {"success_rate_percent": 60, "average_duration_seconds": 3},
            "quality": {"success_rate_percent": 95, "average_duration_seconds": 1},
        }
        self.assertEqual(learning.rank_candidates(
            candidates, observations, learning.PROFILES["quality"],
        )["model_id"], "quality")
        self.assertEqual(learning.rank_candidates(
            candidates, observations, learning.PROFILES["cost"],
        )["model_id"], "cheap")
        self.assertEqual(learning.rank_candidates(
            candidates, observations, learning.PROFILES["speed"],
        )["model_id"], "quality")
        self.assertEqual(learning.rank_candidates(
            candidates, {}, learning.PROFILES["balanced"],
        )["model_id"], "cheap")

    def test_rank_candidates_validation(self):
        with self.assertRaises(learning.LearningError):
            learning.rank_candidates([], {}, learning.PROFILES["balanced"])
        with self.assertRaises(learning.LearningError):
            learning.rank_candidates([{"model_id": "a"}], {}, learning.PROFILES["balanced"])
        with self.assertRaises(learning.LearningError):
            learning.rank_candidates([{"model_id": "a", "max_cost_kopecks": -1}], {},
                                     learning.PROFILES["balanced"])
        with self.assertRaises(learning.LearningError):
            learning.rank_candidates([{"model_id": "a", "max_cost_kopecks": 1}],
                                     {"a": {"success_rate_percent": 101}},
                                     learning.PROFILES["balanced"])

    def test_worse_candidate_cannot_be_activated(self):
        records = [record("a", True, 10 + i, 10 + i) for i in range(6)]
        proposal = learning.propose(
            records, baseline=learning.PROFILES["quality"], candidate=learning.PROFILES["cost"],
        )
        self.assertFalse(proposal["recommended"])
        with self.assertRaises(learning.LearningError):
            learning.activate(proposal, owner=True)


if __name__ == "__main__":
    unittest.main()
