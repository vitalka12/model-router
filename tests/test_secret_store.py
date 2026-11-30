import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from pathlib import Path
from unittest.mock import patch
from src.database import DatabaseManager
from src.provider_catalog import ProviderCatalog
from src.secret_store import SecretStore, SecretStoreUnavailableError, StaleKeyRevisionError, _dpapi

class VaultTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name); self.db=DatabaseManager(str(root/'db.sqlite')); self.db.initialize(110000)
        ProviderCatalog(self.db).add_provider('p','Test','openai_compatible','https://example.com/v1')
        self.vault=SecretStore(db=self.db,directory=root/'vault')
    def test_unconfigured(self):
        with self.assertRaises(SecretStoreUnavailableError): SecretStore().save_secret('p','fake')
    def test_bad_reference(self): self.assertFalse(self.vault.has_secret('../fake'))
    @unittest.skipUnless(os.name=='nt','Windows DPAPI required')
    def test_windows_roundtrip(self):
        ref=self.vault.save_secret('p','fake-test-key-123')
        self.assertNotIn(b'fake-test-key-123',self.vault._path(ref).read_bytes())
        self.assertEqual(self.vault.get_secret('p'),'fake-test-key-123')
        with self.assertRaises(SecretStoreUnavailableError): self.vault.save_secret('p','duplicate')
        self.vault.replace_secret('p','fake-replacement')
        self.assertEqual(self.vault.get_secret('p'),'fake-replacement')
        self.assertFalse(self.vault.has_secret(ref))
        self.vault.delete_secret('p')
        with self.assertRaises(SecretStoreUnavailableError): self.vault.get_secret('p')
    @unittest.skipUnless(os.name=='nt','Windows DPAPI required')
    def test_entropy(self):
        data=_dpapi(b'fake',b'a')
        with self.assertRaises(SecretStoreUnavailableError): _dpapi(data,b'b',True)
    def test_failed_write(self):
        with patch.object(self.vault,'is_available',return_value=True), patch('src.secret_store._dpapi',side_effect=RuntimeError('fake-sensitive')):
            with self.assertRaisesRegex(SecretStoreUnavailableError,'Protected key write failed'): self.vault.save_secret('p','fake-sensitive')
    def test_lifecycle_mock(self):
        # Fake backend only for testing transaction wiring, not encryption.
        def fake(data,entropy,decrypt=False): return data[::-1]
        with patch.object(self.vault,'is_available',return_value=True),patch('src.secret_store._dpapi',side_effect=fake):
            ref=self.vault.save_secret('p','fake-one'); self.assertEqual(self.vault.get_secret('p'),'fake-one')
            self.vault.replace_secret('p','fake-two'); self.assertFalse(self.vault.has_secret(ref))
            self.assertEqual(self.vault.get_secret('p'),'fake-two'); self.vault.delete_secret('p')
            with self.assertRaises(SecretStoreUnavailableError): self.vault.get_secret('p')

    def test_recovery_inventory_retains_orphans(self):
        with patch.object(self.vault,'is_available',return_value=True), patch('src.secret_store._dpapi',return_value=b'encrypted-fixture'):
            ref=self.vault.save_secret('p','fake-key')
            orphan=self.vault._path('a'*32)
            orphan.write_bytes(b'orphan-fixture')
            result=self.vault.inspect_recovery()
            self.assertEqual(result['orphan_count'],1)
            self.assertEqual(result['missing_count'],0)
            self.assertFalse(result['healthy'])
            self.assertTrue(orphan.exists())
            self.assertNotIn(ref,str(result))
            self.vault._path(ref).unlink()
            self.assertEqual(self.vault.inspect_recovery()['missing_count'],1)

    def test_recovery_invalid_blob(self):
        with patch.object(self.vault,'is_available',return_value=True), patch('src.secret_store._dpapi',return_value=b'encrypted-fixture'):
            ref=self.vault.save_secret('p','fake-key')
            self.vault._path(ref).write_bytes(b'')
            result=self.vault.inspect_recovery()
            self.assertEqual(result['invalid_count'],1)
            self.assertEqual(result['missing_count'],1)
            with self.assertRaises(SecretStoreUnavailableError): self.vault.get_secret('p')

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_recovery_after_aborted_key_audit(self):
        before = self.vault.provider_key_status("p")["catalog_revision"]
        with patch.object(self.vault, "_audit", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(SecretStoreUnavailableError):
                self.vault.save_secret("p", "synthetic-orphan", expected_revision=before)
        reopened = SecretStore(db=self.db, directory=self.vault.directory)
        self.assertEqual(reopened.provider_key_status("p")["status"], "absent")
        self.assertEqual(reopened.inspect_recovery()["orphan_count"], 1)
        reopened.save_secret("p", "synthetic-recovered", expected_revision=before)
        self.assertEqual(reopened.get_secret("p"), "synthetic-recovered")
        self.assertEqual(reopened.inspect_recovery()["orphan_count"], 1)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_nonempty_corrupt_blob_and_provider_binding(self):
        ProviderCatalog(self.db).add_provider("q", "Other", "builtin")
        ref = self.vault.save_secret("p", "synthetic-binding")
        with self.db.transaction() as connection:
            connection.execute("UPDATE provider_api_keys SET provider_id='q' WHERE provider_id='p'")
        with self.assertRaises(SecretStoreUnavailableError):
            self.vault.get_secret("q")
        with self.db.transaction() as connection:
            connection.execute("UPDATE provider_api_keys SET provider_id='p' WHERE provider_id='q'")
        self.vault._path(ref).write_bytes(b"synthetic-corrupt-blob")
        with self.assertRaises(SecretStoreUnavailableError):
            self.vault.get_secret("p")

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_concurrent_key_replacements_reject_stale_revision(self):
        self.vault.save_secret("p", "synthetic-initial")
        revision = self.vault.provider_key_status("p")["catalog_revision"]
        start = Barrier(2)

        def replace(value):
            start.wait(timeout=5)
            try:
                self.vault.replace_secret("p", value, expected_revision=revision)
                return value
            except StaleKeyRevisionError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = [value for value in pool.map(replace, ("synthetic-one", "synthetic-two")) if value is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.vault.get_secret("p"), winners[0])
        self.assertEqual(self.vault.provider_key_status("p")["catalog_revision"], revision + 1)
        self.assertTrue(self.vault.inspect_recovery()["healthy"])

    def test_recovery_unavailable(self):
        with self.assertRaises(SecretStoreUnavailableError): SecretStore().inspect_recovery()
