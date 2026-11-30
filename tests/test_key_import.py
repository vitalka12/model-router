import json
import tempfile
import unittest
from pathlib import Path

from panel.catalog_management import CatalogManagementService
from src.database import DatabaseManager
from src.key_import import (
    KeyImportError, import_provider_key, provider_key_status, store_provider_key_value,
)
from src.secret_store import SecretStore


class KeyImportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = self.root / "router.sqlite3"
        self.vault = self.root / "vault"
        DatabaseManager(str(self.database)).initialize(110000)
        CatalogManagementService(str(self.database)).create_provider(
            "deepseek", "DeepSeek", "openai_compatible", "https://api.deepseek.com",
        )

    def prompt(self, *values):
        iterator = iter(values)
        return lambda _message: next(iterator)

    def store(self):
        return SecretStore("dpapi", db=DatabaseManager(str(self.database)),
                           directory=self.vault)

    def test_01_import_status_and_round_trip(self):
        key = "sk-test-deepseek-fixture"
        result = import_provider_key(
            self.database, self.vault, "deepseek",
            prompt=self.prompt(key, key),
        )
        self.assertEqual(result["status"], "present")
        self.assertEqual(result["provider_id"], "deepseek")
        self.assertNotIn(key, json.dumps(result))
        self.assertEqual(self.store().get_secret("deepseek"), key)
        self.assertEqual(provider_key_status(self.database, self.vault, "deepseek")["status"], "present")

    def test_02_existing_key_requires_replace(self):
        key = "sk-test-first"
        import_provider_key(self.database, self.vault, "deepseek",
                            prompt=self.prompt(key, key))
        with self.assertRaises(KeyImportError):
            import_provider_key(self.database, self.vault, "deepseek",
                                prompt=self.prompt("sk-test-second", "sk-test-second"))
        replacement = "sk-test-second"
        result = import_provider_key(
            self.database, self.vault, "deepseek", replace=True,
            prompt=self.prompt(replacement, replacement),
        )
        self.assertEqual(result["status"], "present")
        self.assertEqual(self.store().get_secret("deepseek"), replacement)
        self.assertEqual(len(list(self.vault.glob("*.dpapi"))), 1)

    def test_03_mismatch_and_whitespace_are_refused(self):
        with self.assertRaises(KeyImportError):
            import_provider_key(self.database, self.vault, "deepseek",
                                prompt=self.prompt("sk-one", "sk-two"))
        with self.assertRaises(KeyImportError):
            import_provider_key(self.database, self.vault, "deepseek",
                                prompt=self.prompt(" sk-space", " sk-space"))
        self.assertEqual(provider_key_status(self.database, self.vault, "deepseek")["status"], "absent")

    def test_04_unknown_provider_and_invalid_id(self):
        with self.assertRaises(KeyImportError):
            import_provider_key(self.database, self.vault, "missing",
                                prompt=self.prompt("sk", "sk"))
        with self.assertRaises(KeyImportError):
            import_provider_key(self.database, self.vault, "../deepseek",
                                prompt=self.prompt("sk", "sk"))

    def test_05_cli_status_does_not_print_secret(self):
        key = "sk-test-cli-fixture"
        import_provider_key(self.database, self.vault, "deepseek",
                            prompt=self.prompt(key, key))
        from scripts.provider_key_import import main
        from unittest.mock import patch
        with patch("sys.stdout") as output:
            code = main(["--database", str(self.database), "--vault", str(self.vault),
                         "--provider", "deepseek", "--status"])
        self.assertEqual(code, 0)
        rendered = "".join(str(call.args[0]) for call in output.write.call_args_list)
        self.assertNotIn(key, rendered)
        self.assertIn('"status": "present"', rendered)

    def test_06_panel_value_import_returns_metadata_only(self):
        key = "sk-test-panel-fixture"
        result = store_provider_key_value(self.database, self.vault, "deepseek", key)
        self.assertEqual(result["status"], "present")
        self.assertNotIn(key, json.dumps(result))
        self.assertEqual(self.store().get_secret("deepseek"), key)
        with self.assertRaises(KeyImportError):
            store_provider_key_value(self.database, self.vault, "deepseek", "sk-test-next")
        replaced = store_provider_key_value(self.database, self.vault, "deepseek",
                                            "sk-test-next", replace=True)
        self.assertEqual(replaced["status"], "present")
        self.assertEqual(self.store().get_secret("deepseek"), "sk-test-next")


if __name__ == "__main__":
    unittest.main()
