import tempfile
import unittest
from pathlib import Path

from src.approval import ApprovalGateway
from src.database import DatabaseManager
from src.finance import FinanceController
from src.paid_policy import PaidPolicyConflict
from src.provider_catalog import ProviderCatalog
from src.shutdown import EmergencyShutdown


class PaidPolicyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = DatabaseManager(str(Path(directory.name) / "policy.sqlite"))
        self.db.initialize(110000)
        self.finance = FinanceController(self.db, 110000)

    def test_01_default_is_disabled(self):
        state = self.finance.paid_requests_state()
        self.assertFalse(state["enabled"])
        result = self.finance.check_budget(100)
        self.assertFalse(result["allowed"])
        self.assertEqual(result["reason"], "paid_requests_disabled")
        self.assertFalse(result["paid_requests_allowed"])

    def test_02_enable_survives_restart(self):
        enabled = self.finance.set_paid_requests(True, 0)
        self.assertTrue(enabled["enabled"])
        self.assertGreater(enabled["revision"], 0)
        restarted = FinanceController(self.db, 110000)
        self.assertTrue(restarted.paid_requests_state()["enabled"])
        result = restarted.check_budget(100)
        self.assertTrue(result["allowed"])
        self.assertTrue(result["requires_approval"])
        self.assertEqual(result["reason"], None)
        self.assertTrue(result["paid_requests_allowed"])

    def test_03_disable_invalidates_unused_approval(self):
        self.finance.set_paid_requests(True, 0)
        catalog = ProviderCatalog(self.db)
        catalog.add_provider("provider", "Provider", "builtin")
        catalog.set_verified("provider", "provider", True)
        catalog.set_provider_state("provider", active=True)
        catalog.add_model("model", "provider", "Model", "api", "L1")
        catalog.set_verified("model", "model", True)
        catalog.set_model_state("model", active=True)
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) VALUES ('t','fixture',?)",
                (self.db._moscow_date_from_utc(self.db._now_utc()),),
            )
            conn.execute(
                "INSERT INTO task_attempts(attempt_id,task_id,model_id,provider_id) "
                "VALUES ('a','t','model','provider')"
            )
        gateway = ApprovalGateway(self.db, self.finance)
        approval = gateway.create(
            task_id="t", attempt_id="a", provider_id="provider", model_id="model",
            request_bytes=b"fixture", max_cost_kopecks=100,
        )
        revision = self.finance.paid_requests_state()["revision"]
        disabled = self.finance.set_paid_requests(False, revision)
        self.assertFalse(disabled["enabled"])
        self.assertGreaterEqual(disabled["invalidated_approvals"], 1)
        with self.db.transaction() as conn:
            row = conn.execute("SELECT status FROM approvals WHERE approval_id=?", (approval,)).fetchone()
            binding = conn.execute(
                "SELECT invalidated_at_utc FROM approval_bindings WHERE approval_id=?", (approval,)
            ).fetchone()
        self.assertEqual(row["status"], "rejected")
        self.assertIsNotNone(binding["invalidated_at_utc"])

    def test_04_emergency_blocks_enable_and_budget(self):
        EmergencyShutdown(self.db).trigger()
        with self.assertRaises(PaidPolicyConflict):
            self.finance.set_paid_requests(True, 0)
        result = self.finance.check_budget(100)
        self.assertFalse(result["allowed"])
        self.assertEqual(result["reason"], "emergency_stop")

    def test_05_revision_conflict_and_insufficient_budget(self):
        with self.assertRaises(PaidPolicyConflict):
            self.finance.set_paid_requests(True, 99)
        self.finance.set_paid_requests(True, 0)
        revision = self.finance.paid_requests_state()["revision"]
        self.finance.set_paid_requests(True, revision)  # idempotent
        result = self.finance.check_budget(110001)
        self.assertFalse(result["allowed"])
        self.assertEqual(result["reason"], "insufficient_budget")

    def test_06_disable_is_idempotent_and_rejects_after_off(self):
        self.finance.set_paid_requests(True, 0)
        revision = self.finance.paid_requests_state()["revision"]
        self.finance.set_paid_requests(False, revision)
        second = self.finance.set_paid_requests(False, self.finance.paid_requests_state()["revision"])
        self.assertFalse(second["changed"])
        self.assertEqual(self.finance.check_budget(10)["reason"], "paid_requests_disabled")

    def test_07_emergency_blocks_enabled_policy(self):
        self.finance.set_paid_requests(True, 0)
        EmergencyShutdown(self.db).trigger()
        result = self.finance.check_budget(100)
        self.assertFalse(result["allowed"])
        self.assertEqual(result["reason"], "emergency_stop")
        self.assertTrue(result["paid_requests_allowed"])

    def test_08_disable_after_reservation_blocks_dispatch_without_release(self):
        self.finance.set_paid_requests(True, 0)
        catalog = ProviderCatalog(self.db)
        catalog.add_provider("provider", "Provider", "builtin")
        catalog.set_verified("provider", "provider", True)
        catalog.set_provider_state("provider", active=True)
        catalog.add_model("model", "provider", "Model", "api", "L1")
        catalog.set_verified("model", "model", True)
        catalog.set_model_state("model", active=True)
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) VALUES ('t','fixture',?)",
                (self.db._moscow_date_from_utc(self.db._now_utc()),),
            )
            conn.execute(
                "INSERT INTO task_attempts(attempt_id,task_id,model_id,provider_id) "
                "VALUES ('a','t','model','provider')"
            )
        gateway = ApprovalGateway(self.db, self.finance)
        approval = gateway.create(
            task_id="t", attempt_id="a", provider_id="provider", model_id="model",
            request_bytes=b"dispatch", max_cost_kopecks=100,
        )
        self.assertEqual(gateway.submit(approval), "pending")
        self.assertEqual(gateway.decide(approval, "approved"), "approved")
        reserved = gateway.reserve_simulation(
            approval, task_id="t", attempt_id="a", provider_id="provider",
            model_id="model", request_bytes=b"dispatch", amount_kopecks=100,
        )
        self.assertTrue(reserved["reserved"])
        request_id = reserved["request_id"]
        self.finance.set_paid_requests(False, self.finance.paid_requests_state()["revision"])
        self.assertFalse(self.finance._claim_simulation(request_id, b"dispatch"))
        with self.db.transaction() as conn:
            state = conn.execute(
                "SELECT status FROM reservations WHERE reservation_id=?",
                (reserved["reservation_id"],),
            ).fetchone()[0]
        self.assertEqual(state, "reserved")


if __name__ == "__main__":
    unittest.main()
