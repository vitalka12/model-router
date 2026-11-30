"""Durable owner policy for paid model requests.

State is derived from append-only owner audit events, so it survives restarts
without a schema migration. The policy never enables provider execution by
itself and never changes limits or budgets.
"""

from __future__ import annotations

from contextlib import closing
from uuid import uuid4

ENABLE_ACTION = "router_paid_requests_enable"
DISABLE_ACTION = "router_paid_requests_disable"


def invalidate_unused_approvals(connection, *, now, day, action):
    """Reject approvals that have no provider request and audit each change."""
    rows = connection.execute(
        """SELECT a.approval_id FROM approvals AS a
           WHERE a.status IN ('pending', 'approved')
             AND NOT EXISTS (
                 SELECT 1 FROM provider_requests AS p
                 WHERE p.approval_id = a.approval_id)"""
    ).fetchall()
    stamp = now.isoformat()
    for row in rows:
        connection.execute(
            "UPDATE approvals SET status='rejected' WHERE approval_id=?",
            (row["approval_id"],),
        )
        connection.execute(
            "UPDATE approval_bindings SET invalidated_at_utc=? WHERE approval_id=?",
            (stamp, row["approval_id"]),
        )
        connection.execute(
            """INSERT INTO audit_events
               (event_id, actor, action, entity_type, entity_id, result,
                financial_date_msk, created_at_utc)
               VALUES (?, 'owner', ?, 'approval', ?, 'success', ?, ?)""",
            (uuid4().hex, action, row["approval_id"], day, stamp),
        )
    return len(rows)


class PaidPolicyConflict(ValueError):
    pass


class PaidPolicy:
    def __init__(self, db):
        self.db = db

    @staticmethod
    def state_in(connection):
        row = connection.execute(
            """SELECT rowid, action FROM audit_events
               WHERE actor='owner' AND action IN (?, ?)
                 AND entity_type='router' AND entity_id='local' AND result='success'
               ORDER BY rowid DESC LIMIT 1""",
            (ENABLE_ACTION, DISABLE_ACTION),
        ).fetchone()
        return (row["action"] == ENABLE_ACTION, row["rowid"]) if row else (False, 0)

    @classmethod
    def is_enabled_in(cls, connection):
        return cls.state_in(connection)[0]

    def state(self):
        with closing(self.db.connect()) as connection:
            connection.execute("BEGIN")
            enabled, revision = self.state_in(connection)
            return {"enabled": enabled, "revision": revision}
