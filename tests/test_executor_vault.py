
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.executor_vault import ExecutorVault
from src.secret_store import (
    _dpapi,
    SecretStoreUnavailableError,
)


@unittest.skipUnless(os.name == "nt", "Windows required")
class ExecutorVaultTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

        self.directory = Path(self.temp.name)
        self.vault = ExecutorVault(self.directory)

        self.provider = "test-provider"
        self.reference = "a" * 32
        self.secret = "synthetic-test-key-123"

        self.path = self.directory / (
            self.reference + ".dpapi"
        )

        self.entropy = (
            "MODEL-ROUTER/v1/"
            + self.provider
            + "/"
            + self.reference
        ).encode("utf-8")

        encrypted = _dpapi(
            self.secret.encode("utf-8"),
            self.entropy,
        )

        self.path.write_bytes(encrypted)

    def test_01_roundtrip(self):
        result = self.vault.get_secret(
            self.provider, self.reference
        )
        self.assertEqual(result, self.secret)

    def test_02_no_database(self):
        with patch(
            "sqlite3.connect",
            side_effect=AssertionError(
                "Database access forbidden"
            ),
        ):
            self.assertEqual(
                self.vault.get_secret(
                    self.provider, self.reference
                ),
                self.secret,
            )

    def test_03_wrong_provider(self):
        with self.assertRaises(
            SecretStoreUnavailableError
        ):
            self.vault.get_secret(
                "another-provider", self.reference
            )

    def test_04_invalid_reference(self):
        for value in (
            "../secret",
            "",
            "A" * 32,
            "a" * 31,
            None,
        ):
            with self.subTest(value=value):
                with self.assertRaises(
                    SecretStoreUnavailableError
                ):
                    self.vault.get_secret(
                        self.provider, value
                    )

    def test_05_missing_file(self):
        self.path.unlink()

        with self.assertRaises(
            SecretStoreUnavailableError
        ):
            self.vault.get_secret(
                self.provider, self.reference
            )

    def test_06_corrupt_blob(self):
        self.path.write_bytes(b"invalid-data")

        with self.assertRaises(
            SecretStoreUnavailableError
        ):
            self.vault.get_secret(
                self.provider, self.reference
            )

    def test_07_oversized_blob(self):
        self.path.write_bytes(b"x" * 65537)

        with self.assertRaises(
            SecretStoreUnavailableError
        ):
            self.vault.get_secret(
                self.provider, self.reference
            )

    def test_08_empty_blob(self):
        self.path.write_bytes(b"")

        with self.assertRaises(
            SecretStoreUnavailableError
        ):
            self.vault.get_secret(
                self.provider, self.reference
            )

    def test_09_relative_directory(self):
        vault = ExecutorVault(Path("relative"))

        with self.assertRaises(
            SecretStoreUnavailableError
        ):
            vault.get_secret(
                self.provider, self.reference
            )

    def test_10_error_does_not_leak_secret(self):
        with patch(
            "src.executor_vault._dpapi",
            side_effect=RuntimeError(self.secret),
        ):
            with self.assertRaises(
                SecretStoreUnavailableError
            ) as error:
                self.vault.get_secret(
                    self.provider, self.reference
                )

        self.assertNotIn(
            self.secret, str(error.exception)
        )

    def test_11_invalid_provider(self):
        for value in ("../provider", "", None):
            with self.subTest(value=value):
                with self.assertRaises(
                    SecretStoreUnavailableError
                ):
                    self.vault.get_secret(
                        value, self.reference
                    )

    def test_12_directory_instead_of_file(self):
        self.path.unlink()
        self.path.mkdir()

        with self.assertRaises(
            SecretStoreUnavailableError
        ):
            self.vault.get_secret(
                self.provider, self.reference
            )

    def test_13_symbolic_link(self):
        target = self.directory / "target.bin"
        self.path.rename(target)

        try:
            self.path.symlink_to(target)
        except OSError:
            self.skipTest(
                "Windows symlink permission unavailable"
            )

        with self.assertRaises(
            SecretStoreUnavailableError
        ):
            self.vault.get_secret(
                self.provider, self.reference
            )


if __name__ == "__main__":
    unittest.main()
