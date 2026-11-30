import unittest

from src import token_budget as tb
from src.tariff import separate_inclusive_tokens


class TokenBudgetTests(unittest.TestCase):
    def test_input_upper_bound_is_conservative_for_utf8(self):
        for text in ("a", "hello world", "Привет, мир", "emoji 😀🚀", "é"):
            with self.subTest(text=text):
                bound = tb.estimate_input_upper_bound("openai_compatible", text)
                self.assertGreaterEqual(bound, len(text.encode("utf-8")))
                self.assertEqual(bound, len(text.encode("utf-8")) + tb.DEFAULT_FRAMING_TOKENS)

    def test_protocol_allowance_and_unknown_protocol(self):
        self.assertEqual(tb.estimate_input_upper_bound("ollama", "abc", framing_tokens=64),
                         len(b"abc") + 64)
        with self.assertRaises(tb.TokenBudgetError):
            tb.estimate_input_upper_bound("unknown", "abc")

    def test_invalid_text_and_limits_fail_closed(self):
        for text in ("", 123, None):
            with self.subTest(text=text), self.assertRaises(tb.TokenBudgetError):
                tb.estimate_text_upper_bound(text)
        with self.assertRaises(tb.TokenBudgetError):
            tb.estimate_text_upper_bound("\ud800")
        with self.assertRaises(tb.TokenBudgetError):
            tb.estimate_text_upper_bound("x" * (tb.MAX_TEXT_BYTES + 1))
        with self.assertRaises(tb.TokenBudgetError):
            tb.estimate_text_upper_bound("x", framing_tokens=-1)

    def test_packet_upper_bound_matches_handoff_reservation(self):
        packet = {"task_id": "task", "goal": "цель", "items": ["a", "б"]}
        expected = len(tb.encode_packet(packet)) + 128 + 768
        self.assertEqual(
            tb.estimate_packet_upper_bound(packet, framing_tokens=128, reserve_tokens=768),
            expected,
        )
        with self.assertRaises(tb.TokenBudgetError):
            tb.estimate_packet_upper_bound(["not", "a", "packet"])

    def test_disjoint_bounds_match_inclusive_split(self):
        text = "x" * 68
        bounds = tb.disjoint_bounds(text, 50, cache_read=10, cache_write=5, reasoning=7)
        self.assertEqual(bounds, separate_inclusive_tokens(
            100, 50, cache_read=10, cache_write=5, reasoning=7,
        ))
        self.assertEqual(tb.total_tokens(bounds), 150)

    def test_cache_and_reasoning_overflow_are_rejected(self):
        with self.assertRaises(tb.TokenBudgetError):
            tb.disjoint_bounds("x", 10, cache_read=100)
        with self.assertRaises(tb.TokenBudgetError):
            tb.disjoint_bounds("x", 10, reasoning=11)
        for value in (0, True, 16385):
            with self.subTest(value=value), self.assertRaises(tb.TokenBudgetError):
                tb.disjoint_bounds("x", value)
        with self.assertRaises(tb.TokenBudgetError):
            tb.disjoint_bounds("x", 10, cache_read=-1)

    def test_context_fit_boundary(self):
        bounds = {"input": 60, "output": 40, "cache_read": 0, "cache_write": 0, "reasoning": 0}
        self.assertTrue(tb.fits_context(bounds, 100))
        self.assertFalse(tb.fits_context(bounds, 99))
        with self.assertRaises(tb.TokenBudgetError):
            tb.fits_context(bounds, -1)
        with self.assertRaises(tb.TokenBudgetError):
            tb.total_tokens({**bounds, "extra": 0})

    def test_reduce_text_preserves_required_and_reports_savings(self):
        text = "goal:keep|" + "x" * 400
        result = tb.reduce_text(text, 64, required=("goal:keep",))
        self.assertTrue(result["truncated"])
        self.assertIn("goal:keep", result["text"])
        self.assertLessEqual(result["reduced_bytes"], 64)
        self.assertGreater(result["saved_bytes"], 0)
        self.assertEqual(result["text"], text[:len(result["text"])])
        savings = tb.measure_savings(text, result["text"])
        self.assertEqual(savings["saved_bytes"], result["saved_bytes"])
        self.assertGreater(savings["saved_ppm"], 0)

    def test_reduce_text_never_splits_utf8(self):
        text = "цель:" + "я" * 200
        result = tb.reduce_text(text, 48, required=("цель:",))
        self.assertEqual(result["text"].encode("utf-8").decode("utf-8"), result["text"])
        self.assertLessEqual(len(result["text"].encode("utf-8")), 48)
        self.assertTrue(result["text"].startswith("цель:"))
        self.assertGreater(result["saved_bytes"], 0)

    def test_reduce_text_refuses_missing_or_too_large_required(self):
        with self.assertRaises(tb.TokenBudgetError):
            tb.reduce_text("abc", 10, required=("zzz",))
        with self.assertRaises(tb.TokenBudgetError):
            tb.reduce_text("x" * 100 + "tail", 20, required=("tail",))
        with self.assertRaises(tb.TokenBudgetError):
            tb.reduce_text("abc", 10, required="abc")
        with self.assertRaises(tb.TokenBudgetError):
            tb.reduce_text("abc", -1)
        with self.assertRaises(tb.TokenBudgetError):
            tb.reduce_text(123, 10)

    def test_reduce_text_noop_when_it_fits(self):
        result = tb.reduce_text("abc", 10, required=("b",))
        self.assertEqual(result, {
            "text": "abc", "original_bytes": 3, "reduced_bytes": 3,
            "saved_bytes": 0, "truncated": False,
        })

    def test_measure_savings_rejects_growth_and_bad_input(self):
        with self.assertRaises(tb.TokenBudgetError):
            tb.measure_savings("a", "ab")
        with self.assertRaises(tb.TokenBudgetError):
            tb.measure_savings("a", 1)


if __name__ == "__main__":
    unittest.main()
