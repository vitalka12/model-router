import threading
import time
import unittest

from src import load_profile


class LoadProfileTests(unittest.TestCase):
    def test_counts_and_percentiles(self):
        result = load_profile.run(lambda index: index % 2 == 0, workers=2, limit=10)
        self.assertEqual(result["requests"], 10)
        self.assertEqual(result["successes"], 5)
        self.assertEqual(result["refusals"], 5)
        self.assertEqual(result["errors"], 0)
        self.assertLessEqual(result["min_ns"], result["p95_ns"])
        self.assertLessEqual(result["p95_ns"], result["max_ns"])
        self.assertFalse(result["execution_allowed"])

    def test_exceptions_and_invalid_results_are_errors(self):
        def workload(index):
            if index == 3:
                raise RuntimeError("synthetic failure")
            if index == 4:
                return None
            return True

        result = load_profile.run(workload, workers=1, limit=6)
        self.assertEqual(result["successes"], 4)
        self.assertEqual(result["errors"], 2)

    def test_concurrency_is_bounded_by_workers(self):
        lock = threading.Lock()
        state = {"active": 0, "maximum": 0}

        def workload(index):
            with lock:
                state["active"] += 1
                state["maximum"] = max(state["maximum"], state["active"])
            time.sleep(0.01)
            with lock:
                state["active"] -= 1
            return True

        result = load_profile.run(workload, workers=2, limit=8)
        self.assertEqual(result["successes"], 8)
        self.assertLessEqual(state["maximum"], 2)
        self.assertGreaterEqual(state["maximum"], 1)

    def test_validation_and_independent_restart(self):
        for kwargs in ({"workers": 0}, {"workers": 65}, {"limit": 0}, {"limit": 100001},
                       {"workers": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(load_profile.LoadProfileError):
                load_profile.run(lambda index: True, **kwargs)
        with self.assertRaises(load_profile.LoadProfileError):
            load_profile.run("not-callable")
        first = load_profile.run(lambda index: True, workers=1, limit=3)
        second = load_profile.run(lambda index: True, workers=1, limit=3)
        self.assertEqual(first["requests"], second["requests"])
        self.assertEqual(first["successes"], second["successes"])


if __name__ == "__main__":
    unittest.main()
