import tempfile, unittest
from pathlib import Path
from contextlib import closing
from unittest.mock import patch
from src.database import DatabaseManager, SchemaVersionError
from src.provider_catalog import ProviderCatalog, StaleCatalogError
from src.tariff import UnknownTariffError, calculate_cost
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import datetime, timezone, timedelta

class CatalogTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup)
        self.db=DatabaseManager(str(Path(t.name)/'db.sqlite')); self.db.initialize(110000)
        self.cat=ProviderCatalog(self.db)
        self.cat.add_provider('p','Provider','builtin')
        self.cat.add_model('m','p','Model','model-api','L1')
    def test_dynamic(self):
        self.assertEqual(self.cat.list_providers(True),[])
        self.cat.set_provider_state('p',active=True)
        self.assertEqual(len(ProviderCatalog(self.db).list_providers(True)),1)
    def test_cycle(self):
        self.cat.add_provider('q','Backup','builtin'); self.cat.set_backup('p', 'q', expected_revision=3)
        with self.assertRaises(ValueError): self.cat.set_backup('q', 'p', expected_revision=4)
        self.assertIsNone(next(p for p in self.cat.list_providers() if p['provider_id']=='q')['backup_provider_id'])
    def test_backup_lifecycle(self):
        self.cat.add_provider("q", "Backup", "builtin")
        self.cat.add_provider("r", "Alternate", "builtin")
        self.cat.update_backup_provider("p", "q", 4)
        with self.assertRaises(StaleCatalogError):
            self.cat.update_backup_provider("p", "r", 4)
        with self.assertRaisesRegex(ValueError, "unchanged"):
            self.cat.update_backup_provider("p", "q", 5)
        self.cat.update_backup_provider("p", "r", 5)
        self.cat.set_provider_state("p", active=False, archived=True)
        self.cat.update_backup_provider("p", None, 7)
        with closing(self.db.connect()) as c:
            actions = c.execute("SELECT action FROM audit_events WHERE action LIKE 'backup_%' ORDER BY rowid")
            self.assertEqual([row[0] for row in actions], ["backup_assign", "backup_replace", "backup_remove"])

    def test_rejects_archived_chain_member(self):
        self.cat.add_provider("q", "Backup", "builtin")
        self.cat.add_provider("r", "Alternate", "builtin")
        self.cat.update_backup_provider("q", "r", 4)
        self.cat.set_provider_state("r", active=False, archived=True)
        with self.assertRaisesRegex(ValueError, "archived backup"):
            self.cat.update_backup_provider("p", "q", 6)

    def test_model_owner_transition_lifecycle(self):
        with self.assertRaises(ValueError):
            self.cat.transition_model_state("m", action="activate", expected_revision=2)
        revision = 2
        for action in ("verify", "activate", "disable", "archive", "restore"):
            revision = self.cat.transition_model_state("m", action=action, expected_revision=revision)
        with self.assertRaises(StaleCatalogError):
            self.cat.transition_model_state("m", action="verify", expected_revision=2)
        model, = self.cat.list_models()
        self.assertEqual((model["is_active"], model["is_archived"], model["verified"]), (0, 0, 0))
        self.assertEqual(revision, 7)


    def test_backup_rejects_self_and_four_member_cycle(self):
        for ident in ("q", "r", "s"):
            self.cat.add_provider(ident, ident, "builtin")
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.cat.update_backup_provider("p", "p", 5)
        for revision, (source, target) in enumerate(zip("pqr", "qrs"), 5):
            self.cat.update_backup_provider(source, target, revision)
        with self.assertRaisesRegex(ValueError, "cycle"):
            self.cat.update_backup_provider("s", "p", 8)
        self.assertIsNone(next(row for row in self.cat.list_providers() if row["provider_id"] == "s")["backup_provider_id"])
        self.assertEqual(self.cat.backup_catalog_snapshot()[0], 8)

    def test_concurrent_backup_writers_with_same_revision(self):
        for ident in ("q", "r"):
            self.cat.add_provider(ident, ident, "builtin")
        start = Barrier(2)

        def update(target):
            start.wait(timeout=5)
            try:
                self.cat.update_backup_provider("p", target, 4)
                return target
            except StaleCatalogError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = [result for result in pool.map(update, ("q", "r")) if result is not None]
        self.assertEqual(len(winners), 1)
        revision, providers = self.cat.backup_catalog_snapshot()
        self.assertEqual(revision, 5)
        self.assertEqual(next(row for row in providers if row["provider_id"] == "p")["backup_provider_id"], winners[0])

    def test_backup_rolls_back_change_and_revision_on_audit_error(self):
        self.cat.add_provider("q", "Reserve", "builtin")
        before = self.cat.backup_catalog_snapshot()
        with self.db.transaction() as connection:
            connection.execute(
                """CREATE TRIGGER fail_backup_audit BEFORE INSERT ON audit_events
                   WHEN NEW.action='backup_assign' BEGIN
                       SELECT RAISE(ABORT, 'test audit failure');
                   END"""
            )
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            self.cat.update_backup_provider("p", "q", 3)
        self.assertEqual(self.cat.backup_catalog_snapshot(), before)

    def test_archived_parent_blocks_model_restore_and_create(self):
        self.cat.transition_model_state("m", action="archive", expected_revision=2)
        self.cat.transition_provider_state("p", action="archive", expected_revision=3)
        with self.assertRaisesRegex(ValueError, "transition"):
            self.cat.transition_model_state("m", action="restore", expected_revision=4)
        with self.assertRaisesRegex(ValueError, "archived provider"):
            self.cat.add_model("new", "p", "New", "api", "L1", expected_revision=4)

    def test_tariff_history_and_exact_kopecks_per_thousand(self):
        first = datetime(2026, 1, 1, tzinfo=timezone.utc)
        second = first + timedelta(seconds=1)
        with patch.object(self.db, "_now_utc", return_value=first):
            self.cat.set_tariff("m", [100, 50, 0, 0, 0], "1.25")
            self.assertEqual(self.cat.estimate("m", [1000, 500, 0, 0, 0])["max_cost_kopecks"], 157)
        with patch.object(self.db, "_now_utc", return_value=second):
            self.cat.set_tariff("m", [200, 0, 0, 0, 0])
            self.assertEqual(self.cat.estimate("m", [1000, 0, 0, 0, 0])["max_cost_kopecks"], 200)
        with patch.object(self.db, "_now_utc", return_value=first):
            self.assertEqual(self.cat.estimate("m", [1000, 500, 0, 0, 0])["max_cost_kopecks"], 157)

    def test_tariff_validation_and_integer_overflow(self):
        maximum = 2**63 - 1
        self.assertEqual(calculate_cost([maximum, 0, 0, 0, 0], [1000, 0, 0, 0, 0]), maximum)
        with self.assertRaises(OverflowError):
            calculate_cost([maximum, 0, 0, 0, 0], [1001, 0, 0, 0, 0])
        for rate, multiplier in ((-1, "1"), (maximum + 1, "1"), (1, "NaN"), (1, "0")):
            with self.subTest(rate=rate, multiplier=multiplier), self.assertRaises(ValueError):
                self.cat.set_tariff("m", [rate, 0, 0, 0, 0], multiplier)
        self.assertEqual(self.cat.backup_catalog_snapshot()[0], 2)

    def test_tariff(self):
        with self.assertRaises(UnknownTariffError): self.cat.estimate('m',[1]*5)
        self.cat.set_tariff('m',[1]*5)
        self.assertEqual(self.cat.estimate('m',[1]*5),{'max_cost_kopecks':1,'paid_requests_allowed':False})
    def test_archive(self):
        self.cat.set_model_state('m',active=False,archived=True)
        self.assertEqual(self.cat.list_models()[0]['is_archived'],1)
    def test_audit(self):
        with closing(self.db.connect()) as c:
            self.assertEqual(c.execute('SELECT revision FROM catalog_revision').fetchone()[0],2)
            self.assertEqual(c.execute('SELECT count(*) FROM audit_events').fetchone()[0],2)
    def test_migrate(self):
        # Construct a real v1 schema using the unchanged migration 001.
        path=Path(self.db.db_path).with_name('old.sqlite'); path.touch()
        old=DatabaseManager(str(path))
        with closing(old._open_existing()) as c:
            c.execute('CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY NOT NULL, applied_at_utc TEXT NOT NULL) STRICT')
            now=old._now_utc(); old._migration_001(c,110000,now.isoformat(),old._moscow_date_from_utc(now))
            c.execute('INSERT INTO schema_migrations VALUES(1,?)',(now.isoformat(),))
            c.execute("INSERT INTO providers(provider_id,name,protocol) VALUES('old','Old','builtin')"); c.commit()
        with self.assertRaises(SchemaVersionError): old.connect()
        with patch.object(old,'_migration_002',side_effect=RuntimeError('failure')):
            with self.assertRaises(RuntimeError): old.upgrade()
        old.upgrade(); old.upgrade()
        self.assertEqual(old.get_schema_version(),9)
        self.assertEqual(ProviderCatalog(old).list_providers()[0]['provider_id'],'old')
        self.assertTrue(old.check_integrity())
