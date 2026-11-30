"""Тесты вспомогательных функций финансового модуля (подэтап 04.2.1)."""

import unittest

from src.database import validate_money
from src.finance import calculate_fingerprint, validate_identifier


class TestValidateIdentifier(unittest.TestCase):
    def test_valid_identifier(self):
        self.assertEqual(validate_identifier("reserve_001", "operation_id"), "reserve_001")
        self.assertEqual(validate_identifier("a", "field"), "a")

    def test_empty_string_rejected(self):
        with self.assertRaises(ValueError):
            validate_identifier("", "field_name")

    def test_leading_trailing_spaces_rejected(self):
        with self.assertRaises(ValueError):
            validate_identifier("  abc  ", "field_name")
        with self.assertRaises(ValueError):
            validate_identifier(" abc", "field_name")
        with self.assertRaises(ValueError):
            validate_identifier("abc ", "field_name")

    def test_max_length_128_allowed(self):
        valid = "a" * 128
        self.assertEqual(validate_identifier(valid, "field_name"), valid)

    def test_max_length_129_rejected(self):
        with self.assertRaises(ValueError):
            validate_identifier("a" * 129, "field_name")

    def test_instead_of_str_rejected(self):
        with self.assertRaises(TypeError):
            validate_identifier(12345, "field_name")

    def test_none_rejected(self):
        with self.assertRaises(TypeError):
            validate_identifier(None, "field_name")

    def test_unicode_control_cc_rejected(self):
        with self.assertRaises(ValueError):
            validate_identifier("abc\u0001def", "field_name")  # Cc

    def test_unicode_format_cf_rejected(self):
        with self.assertRaises(ValueError):
            validate_identifier("abc\u200ddef", "field_name")  # Cf (zero-width joiner)

    def test_unicode_surrogate_cs_rejected(self):
        with self.assertRaises(ValueError):
            validate_identifier("abc\uDC80def", "field_name")  # Cs (surrogate)


class TestCalculateFingerprint(unittest.TestCase):
    def test_result_is_64_hex_chars(self):
        result = calculate_fingerprint("reserve", {"amount": 5000, "task_id": "t1"})
        self.assertEqual(len(result), 64)
        self.assertTrue(all(c in "0123456789abcdef" for c in result))

    def test_deterministic(self):
        params = {"amount": 5000, "task_id": "t1", "reservation_id": "r1"}
        first = calculate_fingerprint("reserve", params)
        second = calculate_fingerprint("reserve", params)
        self.assertEqual(first, second)

    def test_parameter_order_irrelevant(self):
        p1 = {"amount": 5000, "task_id": "t1"}
        p2 = {"task_id": "t1", "amount": 5000}
        self.assertEqual(
            calculate_fingerprint("reserve", p1),
            calculate_fingerprint("reserve", p2),
        )

    def test_parameter_change_changes_fingerprint(self):
        p1 = {"amount": 5000, "task_id": "t1"}
        p2 = {"amount": 6000, "task_id": "t1"}
        self.assertNotEqual(
            calculate_fingerprint("reserve", p1),
            calculate_fingerprint("reserve", p2),
        )

    def test_operation_type_change_changes_fingerprint(self):
        params = {"amount": 5000, "task_id": "t1"}
        self.assertNotEqual(
            calculate_fingerprint("reserve", params),
            calculate_fingerprint("settle", params),
        )

    def test_none_parameter_allowed(self):
        result = calculate_fingerprint("settle", {"actual_cost": None, "request_id": "r1"})
        self.assertEqual(len(result), 64)

    def test_bool_parameter_rejected(self):
        with self.assertRaises(TypeError):
            calculate_fingerprint("reserve", {"flag": True})

    def test_float_parameter_rejected(self):
        with self.assertRaises(TypeError):
            calculate_fingerprint("reserve", {"amount": 5000.0})

    def test_list_parameter_rejected(self):
        with self.assertRaises(TypeError):
            calculate_fingerprint("reserve", {"tags": ["a", "b"]})

    def test_nested_dict_parameter_rejected(self):
        with self.assertRaises(TypeError):
            calculate_fingerprint("reserve", {"meta": {"key": "value"}})

    def test_unknown_operation_type_rejected(self):
        with self.assertRaises(ValueError):
            calculate_fingerprint("invalid_type", {"amount": 5000})

    def test_non_string_key_rejected(self):
        with self.assertRaises(TypeError):
            calculate_fingerprint("reserve", {1: "value"})


class TestValidateMoney(unittest.TestCase):
    def test_positive_integer(self):
        self.assertEqual(validate_money(5000), 5000)
        self.assertEqual(validate_money(1), 1)

    def test_zero_allowed_with_allow_zero_true(self):
        self.assertEqual(validate_money(0, allow_zero=True), 0)

    def test_zero_rejected_by_default(self):
        with self.assertRaises(ValueError):
            validate_money(0)

    def test_negative_rejected(self):
        with self.assertRaises(ValueError):
            validate_money(-1)

    def test_bool_rejected(self):
        with self.assertRaises(TypeError):
            validate_money(True)
        with self.assertRaises(TypeError):
            validate_money(False)

    def test_float_rejected(self):
        with self.assertRaises(TypeError):
            validate_money(5000.0)

    def test_str_rejected(self):
        with self.assertRaises(TypeError):
            validate_money("5000")

    def test_overflow_rejected(self):
        with self.assertRaises(OverflowError):
            validate_money(2**63)
        with self.assertRaises(OverflowError):
            validate_money(-(2**63) - 1)


if __name__ == "__main__":
    unittest.main()