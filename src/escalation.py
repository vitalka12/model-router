"""Read-only escalation recommendation, not an approval or model switch."""
from contextlib import closing
from src.error_tracker import ErrorTracker
from src.finance import validate_identifier

class EscalationManager:
    def __init__(self,db): self.db=db
    def check_escalation(self,task_id):
        validate_identifier(task_id,'task_id')
        with closing(self.db.connect()) as c:
            c.execute('BEGIN')
            task=c.execute('SELECT status,complexity_level FROM tasks WHERE task_id=?',(task_id,)).fetchone()
            if task is None: raise KeyError('task')
            count=ErrorTracker._count(c,task_id)
            required=count>=3 and task[0]!='completed'
            level=task[1]
            return {'escalation_required':required,'failed_attempts':count,'recommended_level':f'L{min(5,int(level[1])+1)}' if required and level else None,'reason':'attempt_limit' if required else 'below_limit_or_completed','execution_allowed':False,'requires_owner_decision':required}
