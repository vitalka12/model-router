import tempfile, unittest
from pathlib import Path
from src.database import DatabaseManager
from src.classifier import TaskClassifier
from src.error_tracker import ErrorTracker
from src.escalation import EscalationManager
from src.router import TaskRouter

class CoreTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup)
        self.db=DatabaseManager(str(Path(t.name)/'db.sqlite')); self.db.initialize(110000)
        with self.db.transaction() as c:
            c.execute("INSERT INTO tasks(task_id,user_query_hash,complexity_level,financial_date_msk) VALUES('t','hash','L2','2026-01-01')")
            for i in range(3): c.execute('INSERT INTO task_attempts(attempt_id,task_id) VALUES(?,?)',(str(i),'t'))
        self.tracker=ErrorTracker(self.db)
    def test_levels(self):
        for q,l in [('опечатка','L1'),('создай функцию','L2'),('pytest','L3'),('architecture','L4'),('security test','L5')]: self.assertEqual(TaskClassifier().classify(q)['complexity_level'],l)
    def test_empty(self):
        with self.assertRaises(ValueError): TaskClassifier().classify(' ')
    def test_dedup(self):
        a=self.tracker.record_error('t','0','tool_error','a'*64)
        b=self.tracker.record_error('t','0','tool_error','a'*64)
        self.assertEqual(a['error_id'],b['error_id']); self.assertTrue(b['deduplicated'])
        self.tracker.record_error('t','0','no_progress','b'*64)
        self.assertEqual(self.tracker.get_error_count('t'),1)
    def test_escalation(self):
        for i in range(3): self.tracker.record_error('t',str(i),'tool_error','a'*64)
        r=EscalationManager(self.db).check_escalation('t'); self.assertTrue(r['escalation_required']); self.assertEqual(r['recommended_level'],'L3'); self.assertFalse(r['execution_allowed'])
        with self.db.transaction() as c: self.assertEqual(c.execute("SELECT status FROM tasks WHERE task_id='t'").fetchone()[0],'blocked')
    def test_invalid_hash(self):
        with self.assertRaises(ValueError): self.tracker.record_error('t','0','tool_error','raw secret')
    def test_wrong_task(self):
        with self.assertRaises(KeyError): self.tracker.record_error('other','0','tool_error','a'*64)
    def test_no_finance(self): self.assertIsNone(TaskRouter(None).recommend('test')['recommended_model_id'])
