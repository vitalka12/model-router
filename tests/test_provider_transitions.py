
import tempfile
import unittest
from pathlib import Path
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from src.database import DatabaseManager
from src.provider_catalog import (
    ProviderCatalog,
    StaleCatalogError,
)


class ProviderTransitionTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)

        self.db = DatabaseManager(
            str(Path(temp.name) / "test.sqlite")
        )
        self.db.initialize(110000)

        self.cat = ProviderCatalog(self.db)
        self.cat.add_provider("p", "Provider", "builtin")

    def revision(self):
        with closing(self.db.connect()) as c:
            return c.execute(
                "SELECT revision FROM catalog_revision WHERE id=1"
            ).fetchone()[0]

    def state(self):
        return self.cat.get_provider_configuration("p")

    def snapshot(self):
        with closing(self.db.connect()) as c:
            return tuple(c.iterdump())

    def transition(self, action, revision=None):
        if revision is None:
            revision = self.revision()

        return self.cat.transition_provider_state(
            "p",
            action=action,
            expected_revision=revision,
        )

    def activate(self):
        self.transition("verify")
        return self.transition("activate")

    def assert_rejected(self, action):
        before = self.snapshot()

        with self.assertRaises(ValueError):
            self.transition(action)

        self.assertEqual(before, self.snapshot())

    def test_01_verify(self):
        result = self.transition("verify")
        self.assertTrue(result["verified"])
        self.assertFalse(result["is_active"])

    def test_02_activate(self):
        result = self.activate()
        self.assertTrue(result["is_active"])
        self.assertTrue(result["verified"])

    def test_03_unverified_activation(self):
        self.assert_rejected("activate")

    def test_04_disable(self):
        self.activate()
        result = self.transition("disable")
        self.assertFalse(result["is_active"])
        self.assertTrue(result["verified"])

    def test_05_archive(self):
        self.transition("verify")
        result = self.transition("archive")
        self.assertTrue(result["is_archived"])
        self.assertFalse(result["verified"])
        self.assertFalse(result["is_active"])

    def test_06_restore(self):
        self.transition("archive")
        result = self.transition("restore")
        self.assertFalse(result["is_archived"])
        self.assertFalse(result["is_active"])
        self.assertFalse(result["verified"])

    def test_07_archived_activation(self):
        self.transition("archive")
        self.assert_rejected("activate")

    def test_08_archived_verification(self):
        self.transition("archive")
        self.assert_rejected("verify")

    def test_09_active_archive(self):
        self.activate()
        self.assert_rejected("archive")

    def test_10_duplicate_activation(self):
        self.activate()
        self.assert_rejected("activate")

    def test_11_duplicate_verification(self):
        self.transition("verify")
        self.assert_rejected("verify")

    def test_12_duplicate_archive(self):
        self.transition("archive")
        self.assert_rejected("archive")

    def test_13_invalid_restore(self):
        self.assert_rejected("restore")

    def test_14_invalid_disable(self):
        self.assert_rejected("disable")

    def test_15_invalid_action(self):
        self.assert_rejected("delete")

    def test_16_stale_revision(self):
        revision = self.revision()
        self.transition("verify")
        before = self.snapshot()

        with self.assertRaises(StaleCatalogError):
            self.transition("activate", revision)

        self.assertEqual(before, self.snapshot())

    def test_17_invalid_revision_types(self):
        before = self.snapshot()

        for value in (True, -1, "1", 1.5, 2**63):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.transition("verify", value)

        self.assertEqual(before, self.snapshot())

    def test_18_missing_provider(self):
        before = self.snapshot()

        with self.assertRaises(KeyError):
            self.cat.transition_provider_state(
                "missing",
                action="verify",
                expected_revision=self.revision(),
            )

        self.assertEqual(before, self.snapshot())

    def test_19_active_models_block_archive(self):
        self.cat.add_model(
            "m", "p", "Model", "api-model", "L1"
        )
        self.cat.set_model_state("m", active=True)
        self.assert_rejected("archive")

    def test_20_backup_reference_blocks_archive(self):
        self.cat.add_provider("q", "Backup", "builtin")
        self.cat.set_backup("q", "p", expected_revision=self.revision())
        self.assert_rejected("archive")

    def test_21_archive_resets_model_verification(self):
        self.cat.add_model(
            "m", "p", "Model", "api-model", "L1"
        )
        self.cat.set_verified("model", "m", True)
        self.transition("archive")

        model = self.cat.list_models()[0]
        self.assertEqual(model["verified"], 0)
        self.assertEqual(model["is_active"], 0)

    def test_22_disable_preserves_models(self):
        self.cat.add_model(
            "m", "p", "Model", "api-model", "L1"
        )
        self.cat.set_model_state("m", active=True)
        self.cat.set_verified("model", "m", True)
        self.activate()

        before = self.cat.list_models()
        self.transition("disable")

        self.assertEqual(before, self.cat.list_models())

    def test_23_unrelated_models_unchanged(self):
        self.cat.add_provider("q", "Other", "builtin")
        self.cat.add_model(
            "other", "q", "Other", "other-api", "L1"
        )
        self.cat.set_verified("model", "other", True)
        self.cat.set_model_state("other", active=True)

        before = self.cat.list_models()
        self.transition("archive")
        self.transition("restore")

        self.assertEqual(before, self.cat.list_models())

    def test_24_revision_increment(self):
        before = self.revision()
        result = self.transition("verify")

        self.assertEqual(self.revision(), before + 1)
        self.assertEqual(
            result["catalog_revision"], before + 1
        )

    def test_25_audit_event(self):
        self.transition("verify")

        with closing(self.db.connect()) as c:
            count = c.execute(
                """
                SELECT COUNT(*) FROM audit_events
                WHERE action='provider_verify'
                AND entity_id='p'
                AND actor='owner'
                AND result='success'
                """
            ).fetchone()[0]

        self.assertEqual(count, 1)

    def test_26_audit_failure_rolls_back(self):
        with self.db.transaction() as c:
            c.execute(
                """
                CREATE TRIGGER reject_transition_audit
                BEFORE INSERT ON audit_events
                WHEN NEW.action='provider_verify'
                BEGIN
                    SELECT RAISE(ABORT, 'test failure');
                END
                """
            )

        before = self.snapshot()

        import sqlite3

        with self.assertRaises(sqlite3.IntegrityError):
            self.transition("verify")

        self.assertEqual(before, self.snapshot())

    def test_27_concurrent_revision(self):
        revision = self.revision()
        barrier = Barrier(2)

        def worker():
            barrier.wait(timeout=10)

            try:
                self.transition("verify", revision)
                return "success"
            except StaleCatalogError:
                return "stale"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(lambda _: worker(), range(2))
            )

        self.assertCountEqual(
            results, ["success", "stale"]
        )
        self.assertEqual(self.revision(), revision + 1)

    def test_28_paid_execution_forbidden(self):
        for action in (
            "verify",
            "activate",
            "disable",
            "archive",
            "restore",
        ):
            result = self.transition(action)

            self.assertFalse(result["execution_allowed"])
            self.assertFalse(
                result["paid_requests_allowed"]
            )

    def test_29_configuration_preserved(self):
        before = self.state()

        self.transition("archive")
        self.transition("restore")

        after = self.state()

        for key in (
            "provider_id",
            "name",
            "protocol",
            "base_url",
            "priority",
            "timeout_seconds",
            "daily_limit_kopecks",
            "individual_limit_kopecks",
        ):
            self.assertEqual(before[key], after[key])

    def test_30_tariff_preserved(self):
        self.cat.add_model(
            "m", "p", "Model", "api-model", "L1"
        )
        self.cat.set_tariff("m", [1000] * 5)

        before = self.cat.estimate("m", [10] * 5)

        self.transition("archive")
        self.transition("restore")

        after = self.cat.estimate("m", [10] * 5)

        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
