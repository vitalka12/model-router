import json
import unittest
from hashlib import sha256

from src import context_pack, token_budget


def bound(items):
    clean = [{
        "kind": value["kind"], "priority": value.get("priority", 0),
        "text": value["text"], "sha256": sha256(value["text"].encode()).hexdigest(),
    } for value in items]
    encoded = json.dumps({"items": clean}, ensure_ascii=False, separators=(",", ":"))
    return token_budget.estimate_text_upper_bound(encoded, framing_tokens=32)


def item(kind, text, priority=0, digest=None):
    value = {"kind": kind, "text": text, "priority": priority}
    if digest is not None:
        value["sha256"] = digest
    return value


class ContextPackTests(unittest.TestCase):
    def test_required_and_priority_order(self):
        goal = item("goal", "Task goal", 0)
        constraint = item("constraint", "Hard constraint", 3)
        high = item("optional", "High value detail", 2)
        low = item("optional", "Low value detail", 0)
        limit = bound([goal, constraint, high])
        packet = context_pack.pack([low, high, goal, constraint], max_tokens=limit)
        self.assertEqual([entry["text"] for entry in packet["items"]],
                         ["Task goal", "Hard constraint", "High value detail"])
        self.assertTrue(packet["truncated"])
        self.assertEqual(packet["omitted"][0]["reason"], "token_limit")
        self.assertNotIn("text", packet["omitted"][0])
        self.assertLessEqual(packet["packed_upper_bound"], limit)
        self.assertGreater(packet["saved_tokens"], 0)
        self.assertFalse(packet["execution_allowed"])
        self.assertFalse(packet["paid_requests_allowed"])

    def test_required_overflow_fails_closed(self):
        with self.assertRaises(context_pack.ContextOverflowError):
            context_pack.pack([item("goal", "x" * 200)], max_tokens=10)

    def test_missing_required_kind_is_incomplete(self):
        with self.assertRaises(context_pack.IncompleteContextError):
            context_pack.pack([item("optional", "detail")], max_tokens=1000)
        packet = context_pack.pack(
            [item("optional", "detail")], max_tokens=1000, required_kinds=(),
        )
        self.assertEqual(len(packet["items"]), 1)

    def test_substitution_is_rejected(self):
        text = "verified artifact"
        digest = sha256(text.encode()).hexdigest()
        packet = context_pack.pack(
            [item("goal", "goal"), item("artifact", text, 2, digest)], max_tokens=1000,
        )
        self.assertEqual(packet["items"][1]["sha256"], digest)
        with self.assertRaises(context_pack.ContextIntegrityError):
            context_pack.pack(
                [item("goal", "goal"), item("artifact", text, 2, "0" * 64)], max_tokens=1000,
            )
        with self.assertRaises(context_pack.ContextIntegrityError):
            context_pack.pack(
                [item("goal", "goal"), item("artifact", text, 2, "bad")], max_tokens=1000,
            )

    def test_duplicates_are_removed_and_savings_reported(self):
        goal = item("goal", "Goal")
        duplicate = item("optional", "  same   detail ", 1)
        same = item("optional", "Same detail", 0)
        packet = context_pack.pack([goal, duplicate, same], max_tokens=1000)
        self.assertEqual([entry["text"] for entry in packet["items"]], ["Goal", "  same   detail "])
        self.assertGreater(packet["saved_tokens"], 0)

    def test_deterministic_digest(self):
        items = [item("goal", "Goal"), item("optional", "A", 1), item("optional", "B", 1)]
        first = context_pack.pack(items, max_tokens=1000)
        second = context_pack.pack(items, max_tokens=1000)
        self.assertEqual(first, second)
        self.assertEqual(len(first["digest"]), 64)

    def test_no_truncation_when_everything_fits(self):
        packet = context_pack.pack(
            [item("goal", "Goal"), item("constraint", "Rule", 2)], max_tokens=1000,
        )
        self.assertFalse(packet["truncated"])
        self.assertEqual(packet["omitted"], [])
        self.assertEqual(packet["saved_tokens"], 0)

    def test_invalid_items_and_limits_fail_closed(self):
        cases = [
            {"kind": "unknown", "text": "x"},
            {"kind": "goal", "text": "x", "priority": 4},
            {"kind": "goal", "text": "x", "priority": True},
            {"kind": "goal", "text": "   "},
            {"kind": "goal", "text": "x", "extra": 1},
            {"kind": "goal", "text": 1},
            {"kind": "goal", "text": "x" * (context_pack.MAX_ITEM_BYTES + 1)},
        ]
        for value in cases:
            with self.subTest(value=value), self.assertRaises(context_pack.ContextError):
                context_pack.pack([value], max_tokens=1000)
        for limit in (0, True, -1):
            with self.subTest(limit=limit), self.assertRaises(context_pack.ContextError):
                context_pack.pack([item("goal", "Goal")], max_tokens=limit)
        with self.assertRaises(context_pack.ContextError):
            context_pack.pack([item("goal", "Goal")], max_tokens=1000, protocol="unknown")
        with self.assertRaises(context_pack.ContextError):
            context_pack.pack([item("goal", "Goal")], max_tokens=1000, required_kinds="goal")
        with self.assertRaises(context_pack.ContextError):
            context_pack.pack([item("goal", "Goal")] * (context_pack.MAX_ITEMS + 1), max_tokens=1000)


if __name__ == "__main__":
    unittest.main()
