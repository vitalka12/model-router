"""Persistent attempt outcomes. No raw error messages are stored."""
import re
import uuid
from contextlib import closing
from src.database import _validate_utc_datetime
from src.finance import validate_identifier

ERROR_TYPES=frozenset(('tool_error','mcp_argument_error','terminal_command_error','context_exceeded','no_progress','duplicate_call','repeated_error','response_loop'))

class ErrorTracker:
    def __init__(self, db, max_failed_attempts=3):
        if type(max_failed_attempts) is not int or max_failed_attempts!=3: raise ValueError('three attempts required')
        self.db=db
    @staticmethod
    def _count(c,task_id):
        return c.execute("SELECT count(*) FROM task_attempts WHERE task_id=? AND status='failed'",(task_id,)).fetchone()[0]
    def get_error_count(self,task_id):
        validate_identifier(task_id,'task_id')
        with closing(self.db.connect()) as c:
            if not c.execute('SELECT 1 FROM tasks WHERE task_id=?',(task_id,)).fetchone(): raise KeyError('task')
            return self._count(c,task_id)
    def record_error(self,task_id,attempt_id,error_type,message_hash):
        validate_identifier(task_id,'task_id'); validate_identifier(attempt_id,'attempt_id')
        if error_type not in ERROR_TYPES or not isinstance(message_hash,str) or not re.fullmatch('[0-9a-f]{64}',message_hash): raise ValueError('invalid error metadata')
        with self.db.transaction() as c:
            attempt=c.execute('SELECT status FROM task_attempts WHERE task_id=? AND attempt_id=?',(task_id,attempt_id)).fetchone()
            if attempt is None: raise KeyError('attempt')
            old=c.execute('SELECT error_id FROM task_errors WHERE task_id=? AND attempt_id=? AND error_type=? AND message_hash=?',(task_id,attempt_id,error_type,message_hash)).fetchone()
            if old: return {'error_id':old[0],'deduplicated':True,'attempt_id':attempt_id,'error_count':self._count(c,task_id)}
            if attempt[0] not in ('pending','failed'): raise ValueError('attempt terminal')
            now=_validate_utc_datetime(self.db._now_utc(),'now'); eid=str(uuid.uuid4())
            c.execute('INSERT INTO task_errors(error_id,task_id,attempt_id,error_type,message_hash,created_at_utc) VALUES(?,?,?,?,?,?)',(eid,task_id,attempt_id,error_type,message_hash,now))
            c.execute("UPDATE task_attempts SET status='failed',finished_at_utc=? WHERE attempt_id=? AND status='pending'",(now,attempt_id))
            count=self._count(c,task_id)
            if count>=3: c.execute("UPDATE tasks SET status='blocked',updated_at_utc=? WHERE task_id=? AND status IN ('pending','in_progress')",(now,task_id))
            return {'error_id':eid,'deduplicated':False,'attempt_id':attempt_id,'error_count':count,'escalation_required':count>=3}
