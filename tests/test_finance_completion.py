"""Additional internal accounting acceptance tests."""
import unittest
import tempfile
from pathlib import Path
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor
from src.database import DatabaseManager, DatabaseError, TimeSource
from src.finance import FinanceController

class Clock(TimeSource):
    now = datetime(2026,1,15,10,tzinfo=timezone.utc)
    def now_utc(self): return self.now

class TestFinanceCompletion(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.clock=Clock(); self.db=DatabaseManager(str(Path(tmp.name)/'db'),self.clock)
        self.db.initialize(110000); self.f=FinanceController(self.db)
        with self.db.transaction() as c:
            c.execute("INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) VALUES ('t','h','2026-01-15')")
        self.r=self.f.reserve(30000,task_id='t',operation_id='r')['reservation_id']
    def call(self,kind,oid='x',cost=None):
        fn=getattr(self.f,kind); kw=dict(reservation_id=self.r,operation_id=oid)
        return fn(cost,**kw) if kind in ('settle','reconcile') else fn(**kw)
    def ledger(self):
        with self.db.transaction() as c:
            return [tuple(r) for r in c.execute('SELECT type,amount_kopecks FROM financial_transactions ORDER BY rowid')]
    def test_replay(self):
        a=self.call('settle',cost=22000); self.assertEqual(a,self.call('settle',cost=22000))
        self.assertEqual(self.ledger(),[('reservation',30000),('charge',22000),('release',-8000)])
    def test_conflict(self):
        self.call('settle',cost=22000); self.assertEqual(self.call('settle',cost=1)['reason'],'operation_id_conflict')
        self.assertEqual(self.f.get_budget()['spent_kopecks'],22000)
    def test_second_operation(self):
        self.call('settle',cost=22000); self.assertFalse(self.call('settle','y',1)['settled'])
        self.assertEqual(self.f.get_budget()['spent_kopecks'],22000)
    def test_missing(self):
        self.assertFalse(self.f.settle(1,reservation_id='missing',operation_id='x')['settled'])
        self.assertEqual(len(self.ledger()),1)
    def test_invalid_amounts(self):
        for v in (-1,1.2,True,'1',None,2**63):
            with self.subTest(v=v), self.assertRaises((TypeError,ValueError,OverflowError)):
                self.call('settle',cost=v)
        self.assertEqual(len(self.ledger()),1)
    def test_release(self):
        a=self.call('release'); self.assertTrue(a['released']); self.assertEqual(a,self.call('release'))
        self.assertEqual(self.f.get_budget()['available_kopecks'],110000)
        self.assertEqual(self.ledger(),[('reservation',30000),('release',-30000)])
    def test_release_after_settle(self):
        self.call('settle',cost=22000); self.assertFalse(self.call('release','y')['released'])
        self.assertEqual(len(self.ledger()),3)
    def test_uncertain(self):
        self.assertTrue(self.call('mark_uncertain')['uncertain']); self.assertFalse(self.call('release','y')['released'])
        self.assertFalse(self.call('settle','z',1)['settled']); self.assertEqual(self.f.get_budget()['reserved_kopecks'],30000)
        self.assertEqual(len(self.ledger()),1)
    def test_reconcile(self):
        self.call('mark_uncertain'); self.assertTrue(self.call('reconcile','y',22000)['reconciled'])
        self.assertEqual(self.f.get_budget()['available_kopecks'],88000)
        self.assertFalse(self.call('reconcile','z',1)['reconciled'])
    def test_reconcile_zero(self):
        self.call('mark_uncertain'); self.call('reconcile','y',0)
        self.assertEqual(self.ledger(),[('reservation',30000),('charge',0),('release',-30000)])
    def test_midnight(self):
        self.clock.now += timedelta(days=1); self.assertEqual(self.f.get_budget()['reserved_kopecks'],30000)
        self.call('settle',cost=22000); self.assertEqual(self.f.get_budget()['spent_kopecks'],22000)
        with self.db.transaction() as c:
            self.assertEqual(c.execute("SELECT financial_date_msk FROM financial_transactions WHERE type='charge'").fetchone()[0],'2026-01-16')
    def test_clock_rollback(self):
        self.clock.now -= timedelta(hours=1); self.assertTrue(self.call('settle',cost=22000)['settled'])
        self.assertTrue(self.f.get_budget()['financial_lock_active'])
    def test_audit_rollback(self):
        with self.db.transaction() as c:
            c.execute("CREATE TRIGGER fail_audit BEFORE INSERT ON audit_events BEGIN SELECT RAISE(ABORT,'test'); END")
        with self.assertRaises(DatabaseError): self.call('settle',cost=22000)
        self.assertEqual(len(self.ledger()),1); self.assertEqual(self.f.get_budget()['reserved_kopecks'],30000)
    def test_concurrent(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda oid:self.call('settle',oid,22000),['x','y']))
        self.assertEqual(sum(r['settled'] for r in results),1); self.assertEqual(self.f.get_budget()['spent_kopecks'],22000)
    def test_history(self):
        self.call('settle',cost=22000)
        rows=self.f.get_transaction_history(task_id='t',operation_type='settle',financial_date_msk='2026-01-15')
        self.assertEqual(len(rows),1); self.assertEqual(len(rows[0]['transactions']),2); self.assertEqual(len(rows[0]['audit_events']),1)
        self.assertEqual(len(self.f.get_transaction_history(limit=1,offset=1)),1)
        self.assertTrue(self.db.check_integrity())
    def test_paid_disabled(self):
        self.assertFalse(self.f.check_budget(1)['allowed'])
