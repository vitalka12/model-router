import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path
from threading import Barrier
from src.database import DatabaseManager, DatabaseError, TimeSource
from src.finance import FinanceController

class Clock(TimeSource):
    now = datetime(2026, 1, 15, 10, tzinfo=timezone.utc)
    def now_utc(self):
        return self.now

class TestReserve(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Clock()
        self.db = DatabaseManager(str(Path(tmp.name)/'test.sqlite'), self.clock)
        self.db.initialize(110000)
        self.f = FinanceController(self.db)
        with self.db.transaction() as c:
            c.execute("INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) VALUES ('t','hash','2026-01-15')")
    def reserve(self, amount=30000, op='o', task='t'):
        return self.f.reserve(amount, task_id=task, operation_id=op)
    def count(self, table):
        with self.db.transaction() as c:
            return c.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]
    def test_success(self):
        r=self.reserve()
        self.assertTrue(r['reserved'])
        self.assertEqual(self.f.get_budget()['available_kopecks'],80000)
        for t in ('reservations','financial_transactions','financial_operations','audit_events'):
            self.assertEqual(self.count(t),1)
        self.assertTrue(self.db.check_integrity())
    def test_insufficient(self):
        self.assertEqual(self.reserve(110001)['reason'],'insufficient_budget')
        self.assertEqual(self.count('reservations'),0)
        self.assertEqual(self.count('audit_events'),1)
    def test_exact_limit(self):
        self.assertTrue(self.reserve(110000)['reserved'])
        self.assertFalse(self.f.get_budget()['can_reserve'])
    def test_repeat(self):
        self.assertEqual(self.reserve(),self.reserve())
        self.assertEqual(self.count('reservations'),1)
        self.assertEqual(self.count('financial_transactions'),1)
    def test_repeat_denial(self):
        r=self.reserve(120000)
        self.clock.now += timedelta(days=1)
        self.assertEqual(r,self.reserve(120000))
        self.assertEqual(self.count('financial_operations'),1)
    def test_conflict(self):
        r=self.reserve()
        self.assertEqual(self.reserve(40000)['reason'],'operation_id_conflict')
        self.assertEqual(self.reserve(),r)
        self.assertEqual(self.count('reservations'),1)
    def test_missing_task(self):
        self.assertEqual(self.reserve(task='missing')['reason'],'task_not_found')
        self.assertEqual(self.count('reservations'),0)
    def test_invalid_amount(self):
        for v in (True,0,-1,1.5,'100',2**63):
            with self.subTest(v=v), self.assertRaises((TypeError,ValueError,OverflowError)):
                self.reserve(v)
        self.assertEqual(self.count('financial_operations'),0)
    def test_invalid_id(self):
        with self.assertRaises(ValueError): self.reserve(op=' ')
    def test_concurrent(self):
        barrier=Barrier(2)
        def worker(i):
            f=FinanceController(DatabaseManager(self.db.db_path,self.clock))
            barrier.wait(timeout=10)
            return f.reserve(70000,task_id='t',operation_id=str(i))
        with ThreadPoolExecutor(2) as pool:
            results=list(pool.map(worker,range(2)))
        self.assertEqual(sum(r['reserved'] for r in results),1)
        self.assertEqual(self.f.get_budget()['available_kopecks'],40000)
    def test_restart(self):
        r=self.reserve()
        self.f=FinanceController(DatabaseManager(self.db.db_path,self.clock))
        self.assertEqual(self.reserve(),r)
        self.assertEqual(self.f.get_budget()['reserved_kopecks'],30000)
    def test_midnight(self):
        self.reserve()
        self.clock.now=datetime(2026,1,15,21,tzinfo=timezone.utc)
        self.assertTrue(self.reserve(80000,'next')['reserved'])
        self.assertEqual(self.f.get_budget()['available_kopecks'],0)
        self.assertEqual(self.f.get_budget()['financial_date_msk'],'2026-01-16')
    def test_rollback_clock(self):
        self.clock.now+=timedelta(hours=1)
        self.reserve()
        self.clock.now-=timedelta(minutes=1)
        self.assertEqual(self.reserve(op='next')['reason'],'clock_rollback')
    def test_lock(self):
        with self.db.transaction() as c:
            c.execute("INSERT INTO financial_lock(lock_id,reason,triggered_at_utc,financial_date_msk) VALUES ('l','test','2026-01-15T10:00:00+00:00','2026-01-15')")
        self.assertEqual(self.reserve()['reason'],'financial_lock')
    def test_audit_failure_rolls_back(self):
        with self.db.transaction() as c:
            c.execute("CREATE TRIGGER fail_audit BEFORE INSERT ON audit_events BEGIN SELECT RAISE(ABORT,'test'); END")
        with self.assertRaises(DatabaseError): self.reserve()
        for t in ('reservations','financial_transactions','financial_operations','audit_events'):
            self.assertEqual(self.count(t),0)
        self.assertEqual(self.f.get_budget()['available_kopecks'],110000)
    def test_no_db(self):
        with self.assertRaises(DatabaseError):
            FinanceController().reserve(100,task_id='t',operation_id='o')
    def test_no_provider_request_or_approval(self):
        self.reserve()
        self.assertEqual(self.count('provider_requests'),0)
        self.assertEqual(self.count('approvals'),0)
        self.assertFalse(self.f.check_budget(100)['allowed'])
