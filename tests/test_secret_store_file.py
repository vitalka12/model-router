"""Linux-style encrypted file vault, testable on Windows too."""

import os
import stat
import tempfile
import unittest
from pathlib import Path

from src.database import DatabaseManager
from src.provider_catalog import ProviderCatalog
from src.secret_store import (
    FILE_SUFFIX, SecretStore, SecretStoreUnavailableError, default_backend,
)


class FileSecretStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = DatabaseManager(str(self.root / "router.sqlite3"))
        self.db.initialize(110000)
        catalog = ProviderCatalog(self.db)
        catalog.add_provider("provider", "Provider", "builtin")
        self.vault = self.root / "vault"
        self.store = SecretStore("file", db=self.db, directory=self.vault)

    def test_01_save_read_replace_delete(self):
        self.assertTrue(self.store.is_available())
        self.assertEqual(self.store.provider_key_status("provider")["status"], "absent")
        self.store.save_secret("provider", "sk-file-backend-test")
        self.assertEqual(self.store.provider_key_status("provider")["status"], "present")
        self.assertEqual(self.store.get_secret("provider"), "sk-file-backend-test")
        self.store.replace_secret("provider", "sk-file-backend-test-2")
        self.assertEqual(self.store.get_secret("provider"), "sk-file-backend-test-2")
        self.store.delete_secret("provider")
        self.assertEqual(self.store.provider_key_status("provider")["status"], "absent")
        self.assertEqual(list(self.vault.glob("*" + FILE_SUFFIX)), [])

    def test_02_ciphertext_and_key_are_not_plaintext(self):
        self.store.save_secret("provider", "sk-never-plaintext")
        blobs = list(self.vault.glob("*" + FILE_SUFFIX))
        self.assertEqual(len(blobs), 1)
        raw = blobs[0].read_bytes()
        self.assertNotIn(b"sk-never-plaintext", raw)
        self.assertTrue(raw.startswith(b"MRFV1"))
        key = (self.vault / "vault.key").read_bytes()
        self.assertEqual(len(key), 32)
        self.assertNotIn(b"sk-never-plaintext", key)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(blobs[0]).st_mode) & 0o077, 0)
            self.assertEqual(stat.S_IMODE(os.stat(self.vault / "vault.key").st_mode) & 0o077, 0)

    def test_03_wrong_key_and_tampering_fail_closed(self):
        self.store.save_secret("provider", "sk-file-backend-test")
        blob = next(self.vault.glob("*" + FILE_SUFFIX))
        original = blob.read_bytes()
        blob.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        with self.assertRaises(SecretStoreUnavailableError):
            self.store.get_secret("provider")
        blob.write_bytes(original)
        (self.vault / "vault.key").write_bytes(os.urandom(32))
        with self.assertRaises(SecretStoreUnavailableError):
            self.store.get_secret("provider")

    def test_04_selftest_and_recovery_inventory(self):
        self.assertTrue(self.store.selftest())
        self.store.save_secret("provider", "sk-file-backend-test")
        inventory = self.store.inspect_recovery()
        self.assertTrue(inventory["healthy"])
        self.assertEqual(inventory["referenced_count"], 1)

    def test_05_platform_default(self):
        self.assertIn(default_backend(), {"dpapi", "file"})
        self.assertEqual(default_backend(), "dpapi" if os.name == "nt" else "file")


if __name__ == "__main__":
    unittest.main()
