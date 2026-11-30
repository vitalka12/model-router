"""Internal accounting consistency checks; never repair or release money."""
from uuid import uuid4
from src.database import DatabaseError


def inspect_ledger(c):
    issues = []
    if c.execute('PRAGMA foreign_key_check').fetchone() is not None:
        issues.append('foreign_key_violation')
    if c.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
        issues.append('sqlite_integrity')
    if c.execute("""
        SELECT 1 FROM provider_requests q JOIN reservations r USING (reservation_id)
        JOIN approvals a ON a.approval_id=q.approval_id
        WHERE q.request_id <> 'sim-' || q.approval_id
           OR r.operation_id <> 'approval-' || q.approval_id
           OR a.status <> 'used'
           OR NOT (
               (q.status='pending' AND r.status='reserved' AND q.cost_is_known=0)
               OR (q.status='failed' AND r.status='released' AND q.cost_is_known=0)
               OR (q.status='uncertain' AND r.status='uncertain' AND q.cost_is_known=0)
               OR (q.status IN ('completed','reconciled') AND r.status='settled'
                   AND q.cost_is_known=1 AND EXISTS (
                       SELECT 1 FROM financial_transactions t
                       WHERE t.reservation_id=r.reservation_id AND t.type='charge'
                         AND t.amount_kopecks=q.actual_cost_kopecks
                   ))
           )
        LIMIT 1
    """).fetchone():
        issues.append('provider_request_state_invalid')
    for r in c.execute('SELECT * FROM reservations'):
        rid = r['reservation_id']
        rows = list(c.execute('SELECT t.*, o.operation_type, o.result_code, o.reservation_id AS op_rid, o.parameters_fingerprint AS op_fp FROM financial_transactions t JOIN financial_operations o ON o.operation_id=t.operation_id WHERE t.reservation_id=?', (rid,)))
        holds = [x for x in rows if x['type']=='reservation']
        charges = [x for x in rows if x['type']=='charge']
        releases = [x for x in rows if x['type']=='release']
        amount = r['amount_kopecks']
        valid = len(holds)==1 and holds[0]['amount_kopecks']==amount and holds[0]['operation_id']==r['operation_id'] and holds[0]['operation_type']=='reserve'
        valid = valid and all(x['op_rid']==rid and x['op_fp']==x['parameters_fingerprint'] and x['result_code']=='success' for x in rows)
        if r['status'] in ('reserved','uncertain'):
            valid = valid and not charges and not releases
        elif r['status']=='released':
            valid = valid and not charges and len(releases)==1 and releases[0]['amount_kopecks']==-amount and releases[0]['operation_type']=='release'
        elif r['status']=='settled':
            valid = valid and len(charges)==1 and charges[0]['operation_type'] in ('settle','reconcile')
            if len(charges)==1:
                remainder=max(0,amount-charges[0]['amount_kopecks'])
                valid = valid and len(releases)==int(remainder>0) and sum(x['amount_kopecks'] for x in releases)==-remainder and all(x['operation_id']==charges[0]['operation_id'] for x in releases)
        valid = valid and len(rows)==len(holds)+len(charges)+len(releases)
        if not valid:
            issues.append('reservation_ledger_mismatch')
    if c.execute('SELECT 1 FROM financial_transactions WHERE reservation_id IS NULL LIMIT 1').fetchone():
        issues.append('unlinked_transaction')
    return sorted(set(issues))


def enforce_integrity(c, day, stamp):
    issues=inspect_ledger(c)
    if issues and not c.execute("SELECT 1 FROM financial_lock WHERE reason='ledger_integrity' AND is_active=1").fetchone():
        lid=uuid4().hex
        c.execute('INSERT INTO financial_lock(lock_id,reason,triggered_at_utc,financial_date_msk,created_at_utc) VALUES (?,?,?,?,?)',(lid,'ledger_integrity',stamp,day,stamp))
        c.execute("INSERT INTO audit_events(event_id,actor,action,entity_type,entity_id,result,rejection_reason,financial_date_msk,created_at_utc) VALUES (?,'recovery','integrity_check','financial_lock',?,'error',?,?,?)",(uuid4().hex,lid,','.join(issues),day,stamp))
    return issues


def recover(finance):
    if finance._db is None:
        raise DatabaseError('DatabaseManager not configured')
    with finance._db.transaction() as c:
        budget, now=finance._budget_snapshot(c)
        issues=enforce_integrity(c,budget['financial_date_msk'],now.isoformat())
        return {'issues':issues,'healthy':not issues,'financial_lock_active':bool(issues or budget['financial_lock_active']), 'unresolved_reservations':c.execute("SELECT count(*) FROM reservations WHERE status IN ('reserved','uncertain')").fetchone()[0]}
