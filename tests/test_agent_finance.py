import tempfile
import unittest
from pathlib import Path

from src.agent_finance import AgentFinanceBridge, FinanceBridgeError
from src.approval import ApprovalGateway
from src.database import DatabaseManager
from src.finance import FinanceController
from src.provider_catalog import ProviderCatalog


class AgentFinanceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = DatabaseManager(str(Path(directory.name) / "router.sqlite3"))
        self.db.initialize(110000)
        self.finance = FinanceController(self.db, 110000)
        self.finance.set_paid_requests(True, 0)
        catalog = ProviderCatalog(self.db)
        catalog.add_provider("provider", "Provider", "builtin")
        catalog.set_verified("provider", "provider", True)
        catalog.set_provider_state("provider", active=True)
        catalog.add_model("model", "provider", "Model", "api", "L1")
        catalog.set_verified("model", "model", True)
        catalog.set_model_state("model", active=True)
        with self.db.transaction() as c:
            c.execute("INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) VALUES ('task','h',?)",
                      (self.db._moscow_date_from_utc(self.db._now_utc()),))
            c.execute("INSERT INTO task_attempts(attempt_id,task_id,model_id,provider_id) VALUES ('attempt','task','model','provider')")
        self.gateway = ApprovalGateway(self.db, self.finance)
        self.approval = self.gateway.create(task_id="task", attempt_id="attempt",
                                            provider_id="provider", model_id="model",
                                            request_bytes=b"request", max_cost_kopecks=100)
        self.gateway.submit(self.approval)
        self.gateway.decide(self.approval, "approved")
        self.bridge = AgentFinanceBridge(directory.name, self.gateway, self.finance)
        self.bridge.initialize()

    def prepare(self):
        return self.bridge.prepare("cliner24", "job-1", task_id="task", attempt_id="attempt",
                                   approval_id=self.approval, request_bytes=b"request",
                                   max_cost_kopecks=100)

    def test_01_prepare_dispatch_settle(self):
        row = self.prepare()
        self.assertEqual(row["state"], "reserved")
        self.assertTrue(self.bridge.dispatch("cliner24", "job-1", b"request"))
        row = self.bridge.settle("cliner24", "job-1", 80)
        self.assertEqual(row["state"], "settled")
        self.assertEqual(row["actual_cost_kopecks"], 80)
        with self.db.transaction() as c:
            self.assertEqual(c.execute("SELECT status FROM reservations WHERE reservation_id=?",
                                       (row["reservation_id"],)).fetchone()[0], "settled")

    def test_02_recovery_before_dispatch_releases(self):
        row = self.prepare()
        self.assertEqual(self.bridge.recover("cliner24", "job-1"), "released")
        with self.db.transaction() as c:
            self.assertEqual(c.execute("SELECT status FROM reservations WHERE reservation_id=?",
                                       (row["reservation_id"],)).fetchone()[0], "released")

    def test_03_recovery_after_dispatch_is_uncertain(self):
        self.prepare()
        self.assertTrue(self.bridge.dispatch("cliner24", "job-1", b"request"))
        self.assertEqual(self.bridge.recover("cliner24", "job-1"), "uncertain")
        with self.db.transaction() as c:
            self.assertEqual(c.execute("SELECT status FROM reservations WHERE reservation_id=?",
                                       (self.bridge._row("cliner24", "job-1")["reservation_id"],)).fetchone()[0], "uncertain")

    def test_04_idempotency_and_isolation(self):
        self.prepare()
        again = self.prepare()
        self.assertEqual(again["state"], "reserved")
        with self.assertRaises(FinanceBridgeError):
            self.bridge._row("other", "job-1")

    def test_05_dispatch_marker_wins_over_reserved_outbox(self):
        row = self.prepare()
        self.assertTrue(self.finance._claim_simulation(row["request_id"], b"request"))
        self.assertEqual(self.bridge.recover("cliner24", "job-1"), "uncertain")
        with self.db.transaction() as c:
            self.assertEqual(c.execute("SELECT status FROM reservations WHERE reservation_id=?",
                                       (row["reservation_id"],)).fetchone()[0], "uncertain")
