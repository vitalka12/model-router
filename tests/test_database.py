"""Isolated SQLite schema acceptance tests (04.1)."""
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from src.database import (DatabaseManager, DatabaseNotFoundError,
    DatabaseCorruptError, DatabaseInaccessibleError, SchemaVersionError,
    validate_money, validate_result_json)

DAY = '2026-01-15'
TABLES = set('model_tariffs catalog_revision approvals audit_events daily_budget financial_lock financial_operations financial_transactions max_recorded_financial_date model_registry provider_api_keys provider_requests providers reservations schema_migrations task_attempts task_errors tasks'.split())

class Clock:
    def now_utc(self):
        return datetime(2026, 1, 15, 10, 30, tzinfo=timezone.utc)

class TestDatabase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'test.sqlite'
        self.db = DatabaseManager(str(self.path), time_source=Clock())

    def init(self):
        self.db.initialize(110000)
        c = self.db.connect()
        self.addCleanup(c.close)
        return c

    def insert(self, c, table, **fields):
        c.execute(f"INSERT INTO {table} ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})", tuple(fields.values()))

    def rejects(self, code, fn, *args, **kwargs):
        with self.assertRaises(sqlite3.IntegrityError) as cm:
            fn(*args, **kwargs)
        self.assertEqual(cm.exception.sqlite_errorname, code)

    def base(self,c):
        for p in ('p1','p2'):
            self.insert(c,'providers',provider_id=p,name=p,protocol='builtin')
        self.insert(c,'model_registry',model_id='m1',provider_id='p1',name='m1',complexity_level='L1',cost_is_known=1,cost_per_unit_kopecks=0)
        for t in ('t1','t2'):
            self.insert(c,'tasks',task_id=t,user_query_hash='hash',financial_date_msk=DAY)

    def op(self,c,oid,kind='reserve',result='{}'):
        self.insert(c,'financial_operations',operation_id=oid,operation_type=kind,parameters_fingerprint=oid,result_code='success',result_json=result,financial_date_msk=DAY)

    def approval(self,c,aid):
        self.insert(c,'approvals',approval_id=aid,task_id='t1',provider_id='p1',model_id='m1',request_content_hash='hash',max_cost_kopecks=5000,expires_at_utc='2026-01-16T00:00:00+00:00',status='approved')

    def reserve(self,c,rid,oid,aid=None,task='t1',amount=5000):
        self.insert(c,'reservations',reservation_id=rid,operation_id=oid,approval_id=aid,task_id=task,amount_kopecks=amount,parameters_fingerprint=oid,financial_date_msk=DAY)

    def request(self,c,rid='r1',aid='a1',qid='q1',**changes):
        fields=dict(request_id=qid,reservation_id=rid,approval_id=aid,task_id='t1',provider_id='p1',model_id='m1',request_content_hash='hash',max_cost_kopecks=5000)
        fields.update(changes)
        self.insert(c,'provider_requests',**fields)

    def chain(self,c):
        self.base(c); self.approval(c,'a1'); self.op(c,'o1'); self.reserve(c,'r1','o1','a1'); self.request(c)

    def test_01_initialization(self):
        self.assertFalse(self.path.exists()); c=self.init()
        self.assertTrue(self.path.exists())
        self.assertEqual(tuple(c.execute('SELECT financial_date_msk,limit_kopecks FROM daily_budget').fetchone()),(DAY,110000))

    def test_02_tables(self):
        c=self.init(); rows=c.execute("SELECT name,strict FROM pragma_table_list WHERE schema='main' AND type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        self.assertEqual({r[0] for r in rows}, TABLES | {"approval_bindings", "approval_agents", "metered_tariffs", "approval_metering", "metered_settlements", "free_quota_models", "free_quota_operations", "free_permits", "provider_cooldowns", "routing_decisions", "routing_decision_links", "model_quality_observations"}); self.assertTrue(all(r[1]==1 for r in rows))

    def test_03_version(self):
        self.init(); self.assertEqual(self.db.get_schema_version(),9)

    def test_04_reopen(self):
        c=self.init(); self.base(c); c.commit(); c.close()
        with closing(DatabaseManager(str(self.path)).connect()) as other:
            self.assertEqual(other.execute('SELECT count(*) FROM tasks').fetchone()[0],2)

    def test_05_reinitialize(self):
        c=self.init(); self.base(c); c.commit(); c.close(); self.db.initialize(1)
        with closing(self.db.connect()) as other:
            self.assertEqual(other.execute('SELECT limit_kopecks FROM daily_budget').fetchone()[0],110000)
            self.assertEqual(other.execute('SELECT count(*) FROM tasks').fetchone()[0],2)
            self.assertEqual(other.execute('SELECT count(*) FROM schema_migrations').fetchone()[0],9)

    def test_06_concurrent(self):
        barrier=threading.Barrier(5); outcomes=[]; lock=threading.Lock()
        def worker():
            try:
                barrier.wait(5); DatabaseManager(str(self.path),time_source=Clock()).initialize(110000)
                result=None
            except Exception as exc: result=exc
            with lock: outcomes.append(result)
        threads=[threading.Thread(target=worker,daemon=True) for _ in range(5)]
        for t in threads: t.start()
        for t in threads: t.join(40)
        self.assertFalse(any(t.is_alive() for t in threads)); self.assertEqual(len(outcomes),5); self.assertIn(None,outcomes)
        for e in outcomes:
            if e is not None: self.assertIsInstance(e,(SchemaVersionError,DatabaseInaccessibleError))
        self.assertTrue(self.db.check_integrity()); self.assertEqual(self.db.get_schema_version(),9)

    def test_07_migration_rollback(self):
        def fail(conn,*args,**kwargs):
            conn.execute('CREATE TABLE partial_test (id INTEGER) STRICT'); raise RuntimeError('injected migration failure')
        with patch.object(self.db,'_migration_001',side_effect=fail):
            with self.assertRaisesRegex(RuntimeError,'injected migration failure'): self.db.initialize(110000)
        with closing(sqlite3.connect(self.path)) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0],0)

    def test_08_newer_version(self):
        c=self.init(); c.execute('UPDATE schema_migrations SET version=10 WHERE version=9'); c.commit(); c.close()
        with self.assertRaises(SchemaVersionError): self.db.connect()

    def test_09_foreign_keys(self): self.assertEqual(self.init().execute('PRAGMA foreign_keys').fetchone()[0],1)
    def test_10_wal(self): self.assertEqual(self.init().execute('PRAGMA journal_mode').fetchone()[0],'wal')
    def test_11_timeout(self): self.assertEqual(self.init().execute('PRAGMA busy_timeout').fetchone()[0],30000)

    def test_12_restrict(self):
        c=self.init(); self.base(c)
        with self.assertRaises(sqlite3.IntegrityError): c.execute("DELETE FROM providers WHERE provider_id='p1'")
        self.assertEqual(c.execute('SELECT count(*) FROM providers').fetchone()[0],2)

    def test_13_composite(self):
        c=self.init(); self.base(c); self.approval(c,'a1'); self.op(c,'o1')
        fk='SQLITE_CONSTRAINT_FOREIGNKEY'
        self.rejects(fk,self.insert,c,'task_attempts',attempt_id='x',task_id='t1',model_id='m1',provider_id='p2')
        self.rejects(fk,self.reserve,c,'r1','o1','a1',task='t2')
        self.rejects(fk,self.reserve,c,'r1','o1','a1',amount=4999)
        self.reserve(c,'r1','o1','a1'); self.approval(c,'a2')
        self.rejects(fk,self.request,c,aid='a2')
        self.rejects(fk,self.request,c,request_content_hash='wrong')
        self.request(c)

    def test_14_unique_operation(self):
        c=self.init(); self.base(c); self.op(c,'o1'); self.reserve(c,'r1','o1')
        self.rejects('SQLITE_CONSTRAINT_UNIQUE',self.reserve,c,'r2','o1')

    def test_15_unique_approval(self):
        c=self.init(); self.chain(c); self.op(c,'o2')
        self.rejects('SQLITE_CONSTRAINT_UNIQUE',self.reserve,c,'r2','o2','a1')
        self.rejects('SQLITE_CONSTRAINT_UNIQUE',self.request,c,qid='q2')

    def test_16_money_types(self):
        c=self.init()
        for v in (True,False,1.5,1.0,'1'):
            with self.subTest(v=v),self.assertRaises(TypeError): validate_money(v)
        for v in (2**63,-2**63-1):
            with self.assertRaises(OverflowError): validate_money(v)
        with self.assertRaises(sqlite3.IntegrityError) as cm: c.execute('UPDATE daily_budget SET limit_kopecks=1.5')
        self.assertIn('datatype',str(cm.exception).lower()) if 'datatype' in str(cm.exception).lower() else self.assertIn('INTEGER',str(cm.exception))

    def test_17_negative(self):
        c=self.init()
        with self.assertRaises(ValueError): validate_money(-1)
        self.rejects('SQLITE_CONSTRAINT_CHECK',c.execute,'UPDATE daily_budget SET limit_kopecks=-1')

    def tx(self,c,oid,kind,amount):
        self.insert(c,'financial_transactions',transaction_id=oid,operation_id=oid,parameters_fingerprint=oid,request_id='q1',reservation_id='r1',amount_kopecks=amount,type=kind,financial_date_msk=DAY)

    def test_18_zero_charge(self):
        c=self.init(); self.chain(c); self.op(c,'settle','settle'); self.tx(c,'settle','charge',0); c.commit()
        self.assertEqual(c.execute('SELECT amount_kopecks FROM financial_transactions').fetchone()[0],0)

    def test_19_zero_audit(self):
        c=self.init()
        for i,amount in enumerate((0,None)):
            self.insert(c,'audit_events',event_id=str(i),actor='owner',action='test',entity_type='test',entity_id='test',amount_kopecks=amount,result='success',financial_date_msk=DAY)
        self.assertEqual([r[0] for r in c.execute('SELECT amount_kopecks FROM audit_events ORDER BY event_id')],[0,None])

    def test_20_unknown_cost(self):
        c=self.init(); self.base(c)
        self.insert(c,'model_registry',model_id='unknown',provider_id='p1',name='unknown',complexity_level='L1')
        self.assertEqual(tuple(c.execute("SELECT cost_is_known,cost_per_unit_kopecks FROM model_registry WHERE model_id='unknown'").fetchone()),(0,None))
        self.assertEqual(tuple(c.execute("SELECT cost_is_known,cost_per_unit_kopecks FROM model_registry WHERE model_id='m1'").fetchone()),(1,0))
        self.rejects('SQLITE_CONSTRAINT_CHECK',c.execute,"UPDATE model_registry SET cost_per_unit_kopecks=0 WHERE model_id='unknown'")

    def test_21_signs(self):
        c=self.init(); self.chain(c)
        for kind,op,good,bad in [('reservation','reserve',1,(0,-1)),('charge','settle',0,(-1,)),('release','release',-1,(0,1)),('refund','refund',-1,(0,1))]:
            self.op(c,kind,op); self.tx(c,kind,kind,good)
            for i,v in enumerate(bad):
                oid=f'{kind}-bad-{i}'; self.op(c,oid,op)
                self.rejects('SQLITE_CONSTRAINT_CHECK',self.tx,c,oid,kind,v)
        self.assertEqual(c.execute('SELECT count(*) FROM financial_transactions').fetchone()[0],4)

    def test_22_missing(self):
        with self.assertRaises(DatabaseNotFoundError): self.db.connect()
        self.assertFalse(self.path.exists())

    def test_23_corrupt(self):
        self.path.write_bytes(b'not a sqlite database'*100)
        with self.assertRaises(DatabaseCorruptError): self.db.connect()

    def test_24_rollback_close(self):
        self.init().close()
        with self.assertRaisesRegex(RuntimeError,'injected'):
            with self.db.transaction() as c:
                self.base(c); raise RuntimeError('injected')
        with self.assertRaises(sqlite3.ProgrammingError): c.execute('SELECT 1')
        with closing(self.db.connect()) as other: self.assertEqual(other.execute('SELECT count(*) FROM tasks').fetchone()[0],0)

    def test_25_json(self):
        c=self.init()
        for i,v in enumerate(({},[],{'a':1},'[1]')):
            result=validate_result_json(v); self.assertIsInstance(json.loads(result),(dict,list)); self.op(c,str(i),result=result)
        for v in ('null','1','"text"','{','[NaN]','[Infinity]',{'a':float('nan')},{'a':float('inf')}):
            with self.subTest(v=v),self.assertRaises((TypeError,ValueError)): validate_result_json(v)
        for i,v in enumerate(('null','1','"text"','{','[NaN]','[Infinity]')):
            self.rejects('SQLITE_CONSTRAINT_CHECK',self.op,c,'bad'+str(i),result=v)

    def test_26_existing_empty(self):
        self.path.touch()
        with self.assertRaises(SchemaVersionError): self.db.initialize(110000)
        with closing(sqlite3.connect(self.path)) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0],0)

if __name__=='__main__': unittest.main()
