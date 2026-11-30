import unittest

from src.data_protection import REDACTED, is_allowed_field, mask_secrets


class DataProtectionTests(unittest.TestCase):
    def test_masks_known_secret_patterns(self):
        samples = (
            "sk-proj-" + "X" * 30,
            "ghp_" + "X" * 30,
            "-----BEGIN OPENSSH PRIVATE KEY-----",
            "Bearer synthetic-token-value",
            'config: {"client_secret": "fake-fixture"}',
            "AKIA" + "A" * 16,
            "AIza" + "a" * 35,
        )
        for sample in samples:
            with self.subTest(sample=sample[:12]):
                masked = mask_secrets(sample)
                self.assertNotIn(sample, masked)
                self.assertIn(REDACTED, masked)

    def test_safe_text_is_unchanged_and_masking_is_idempotent(self):
        text = "task_id=123 model=alpha status=ok"
        self.assertEqual(mask_secrets(text), text)
        masked = mask_secrets("Bearer synthetic-token-value")
        self.assertEqual(mask_secrets(masked), masked)

    def test_non_string_is_rejected(self):
        for value in (None, 1, b"bytes"):
            with self.subTest(value=value), self.assertRaises(TypeError):
                mask_secrets(value)

    def test_field_whitelist(self):
        for name in ("task_id", "model_id", "name", "status"):
            self.assertTrue(is_allowed_field(name), name)
        for name in (".env", "secret", "api_key", "access_token", "password",
                     "personal_data", "KEY", "monkey", "", None, 123):
            self.assertFalse(is_allowed_field(name), name)


if __name__ == "__main__":
    unittest.main()
