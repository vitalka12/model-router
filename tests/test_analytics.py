import unittest

from src import analytics


def record(source, model, day, cost, **tokens):
    value = {"source": source, "model_id": model, "date": day, "cost_kopecks": cost,
             "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
             "cache_write_tokens": 0, "reasoning_tokens": 0}
    value.update(tokens)
    return value


RECORDS = [
    record("synthetic", "a", "2026-11-01", 1, input_tokens=10),
    record("synthetic", "a", "2026-11-02", 2, output_tokens=20),
    record("owner", "b", "2026-11-02", 3, reasoning_tokens=5),
    record("synthetic", "a", "2026-11-03", 4, input_tokens=40),
]


class AnalyticsTests(unittest.TestCase):
    def test_period_boundaries_are_inclusive_and_exact(self):
        summary = analytics.summarize(RECORDS, start_date="2026-11-01", end_date="2026-11-02")
        self.assertEqual(summary["totals"], {
            "records": 3, "cost_kopecks": 6, "input_tokens": 10, "output_tokens": 20,
            "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 5,
        })
        self.assertEqual([(row["source"], row["model_id"]) for row in summary["rows"]],
                         [("owner", "b"), ("synthetic", "a")])
        self.assertEqual(summary["rows"][1]["cost_kopecks"], 3)
        self.assertEqual(summary["rows"][1]["records"], 2)

    def test_export_is_deterministic_and_verifiable(self):
        summary = analytics.summarize(RECORDS, start_date="2026-11-01", end_date="2026-11-03")
        first = analytics.export_csv(summary)
        second = analytics.export_csv(summary)
        self.assertEqual(first, second)
        self.assertTrue(analytics.verify_export(first["csv"], first["sha256"]))
        self.assertFalse(analytics.verify_export(first["csv"] + b"x", first["sha256"]))
        self.assertIn(b"source,model_id,records,cost_kopecks", first["csv"])
        self.assertTrue(first["csv"].endswith(b"\n"))
        self.assertEqual(first["rows"], 2)

    def test_input_is_not_mutated(self):
        before = [dict(item) for item in RECORDS]
        analytics.summarize(RECORDS, start_date="2026-11-01", end_date="2026-11-03")
        self.assertEqual(RECORDS, before)

    def test_invalid_period_records_and_export_fail_closed(self):
        with self.assertRaises(analytics.AnalyticsError):
            analytics.summarize(RECORDS, start_date="2026-11-03", end_date="2026-11-01")
        with self.assertRaises(analytics.AnalyticsError):
            analytics.summarize(RECORDS, start_date="2026-13-01", end_date="2026-11-03")
        for invalid in (
            [record("", "a", "2026-11-01", 1)],
            [record("src", "", "2026-11-01", 1)],
            [record("src", "a", "2026-11-01", -1)],
            [record("src", "a", "2026-11-01", True)],
            [record("src", "a", "2026-11-01", 1, input_tokens=-1)],
            [{"source": "src", "model_id": "a", "date": "2026-11-01", "cost_kopecks": 1}],
            ["not-a-record"],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(analytics.AnalyticsError):
                analytics.summarize(invalid, start_date="2026-11-01", end_date="2026-11-03")
        with self.assertRaises(analytics.AnalyticsError):
            analytics.export_csv({"rows": []})
        with self.assertRaises(analytics.AnalyticsError):
            analytics.verify_export("not-bytes", "0" * 64)


if __name__ == "__main__":
    unittest.main()
