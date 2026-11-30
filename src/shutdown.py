"""Durable owner emergency stop for local routing and execution."""

from contextlib import closing

from src.provider_catalog import ProviderCatalog


class StaleShutdownState(ValueError):
    pass


class EmergencyShutdown:
    def __init__(self, db):
        self.db = db

    @staticmethod
    def state_in(connection):
        event = connection.execute(
            """SELECT rowid, action FROM audit_events
               WHERE actor='owner' AND action IN ('router_emergency_stop', 'router_emergency_resume')
                 AND entity_type='router' AND entity_id='local' AND result='success'
               ORDER BY rowid DESC LIMIT 1"""
        ).fetchone()
        return (event["action"] == "router_emergency_stop", event["rowid"]) if event else (False, 0)

    @classmethod
    def is_stopped_in(cls, connection):
        return cls.state_in(connection)[0]

    def state(self):
        with closing(self.db.connect()) as connection:
            return self.state_in(connection)

    def is_stopped(self):
        return self.state()[0]

    def trigger(self, expected_revision=None):
        with self.db.transaction() as connection:
            stopped, revision = self.state_in(connection)
            if expected_revision is not None and (
                type(expected_revision) is not int or revision != expected_revision
            ):
                raise StaleShutdownState("Emergency state changed")
            if not stopped:
                from src.paid_policy import invalidate_unused_approvals
                now = self.db._now_utc()
                invalidate_unused_approvals(
                    connection, now=now,
                    day=self.db._moscow_date_from_utc(now),
                    action="approval_invalidated_emergency_stop",
                )
                ProviderCatalog(self.db)._audit(
                    connection, "router_emergency_stop", "router", "local"
                )

    def resume(self, expected_revision):
        with self.db.transaction() as connection:
            stopped, revision = self.state_in(connection)
            if not stopped or type(expected_revision) is not int or revision != expected_revision:
                raise StaleShutdownState("Emergency state changed")
            ProviderCatalog(self.db)._audit(
                connection, "router_emergency_resume", "router", "local"
            )
