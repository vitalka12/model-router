import unittest
import tempfile
from pathlib import Path
from src.database import DatabaseManager, DatabaseError
from src.finance import FinanceController
from src.recovery import recover
from router_mcp.config import strict_bool, strict_int

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.db=DatabaseManager(str(Path(tmp.name)/'db'))
        self.db.initialize(110000); self.f=FinanceController(self.db)
        with self.db.transaction() as c:
            c.execute("INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) VALUES ('t','h','2026-01-15')")
        self.r=self.f.reserve(30000,task_id='t',operation_id='r')['reservation_id']
    def test_restart(self):
        self.f.mark_uncertain(reservation_id=self.r,operation_id='u')
        f=FinanceController(self.db)
        self.assertTrue(recover(f)['healthy'])
        self.assertEqual(f.get_budget()['reserved_kopecks'],30000)
    def test_settlement(self):
        self.f.settle(22000,reservation_id=self.r,operation_id='s')
        self.assertTrue(recover(self.f)['healthy'])
    def test_mismatch(self):
        with self.db.transaction() as c:
            c.execute("UPDATE financial_transactions SET amount_kopecks=1 WHERE type='reservation'")
        self.assertFalse(recover(self.f)['healthy'])
        self.assertTrue(recover(self.f)['financial_lock_active'])
        self.assertFalse(self.f.reserve(1,task_id='t',operation_id='r2')['reserved'])
        with self.db.transaction() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM financial_lock WHERE reason='ledger_integrity'").fetchone()[0],1)
    def test_missing(self):
        with self.assertRaises(DatabaseError): recover(FinanceController())
    def test_types(self):
        for v in ('false',0,1,None):
            with self.assertRaises(ValueError): strict_bool(v)
        for v in (True,1.5,'110000',-1):
            with self.assertRaises(ValueError): strict_int(v)
