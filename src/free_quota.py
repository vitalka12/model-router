"""Controller-owned synthetic quota ledger with conservative in-flight accounting."""

from contextlib import closing
from datetime import datetime, timezone
import json

from src.database import _validate_utc_datetime, validate_money
from src.shutdown import EmergencyShutdown


class FreeQuota:
    def __init__(self, db):
        self.db = db

    @staticmethod
    def _encode_rules(rules):
        if type(rules) is not dict or not rules:
            raise ValueError("Quota rules required")
        for period, limits in rules.items():
            if period not in {"minute", "day", "month"} and (
                type(period) is not str or not period.isascii() or not period.isdecimal()
                or len(period) > 8 or not 1 <= int(period) <= 31622400 or str(int(period)) != period
            ):
                raise ValueError("Invalid quota period")
            if type(limits) not in (list, tuple) or len(limits) != 2:
                raise ValueError("Expected request and token limits")
            for limit in limits:
                validate_money(limit, allow_zero=True)
        return json.dumps(rules, sort_keys=True, separators=(",", ":"))

    def configure(self, model_id, pool_id, *, pool_rules, model_rules):
        from src.finance import validate_identifier

        validate_identifier(pool_id, "pool_id")
        validate_identifier(model_id, "model_id")
        pool_rules = self._encode_rules(pool_rules)
        model_rules = self._encode_rules(model_rules)
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT pool_rules FROM free_quota_models WHERE pool_id=?", (pool_id,),
            ).fetchone()
            if existing is not None and existing[0] != pool_rules:
                raise ValueError("Conflicting shared quota rules")
            conn.execute("INSERT INTO free_quota_models VALUES (?,?,?,?)",
                         (model_id, pool_id, pool_rules, model_rules))

    @staticmethod
    def _window(period, now):
        if period == "month":
            current = datetime.fromtimestamp(now, timezone.utc)
            return int(current.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
        seconds = {"minute": 60, "day": 86400}.get(period)
        if seconds is None:
            seconds = int(period)
        return now - now % seconds

    def _confirmed_free(self, conn, model_id):
        metered = conn.execute(
            "SELECT rates,version FROM metered_tariffs WHERE model_id=? ORDER BY version DESC LIMIT 1",
            (model_id,),
        ).fetchone()
        if metered is not None:
            rates = json.loads(metered[0])
            standard = {"tokens:input", "tokens:output", "tokens:cache_read",
                        "tokens:cache_write", "tokens:reasoning"}
            if standard <= rates.keys() and all(type(rate) is int and rate == 0 for rate, _ in rates.values()):
                return "metered:" + str(metered[1])
            return None
        now = _validate_utc_datetime(self.db._now_utc(), "now_utc")
        legacy = conn.execute(
            """SELECT input_rate,output_rate,cache_read_rate,cache_write_rate,reasoning_rate,tariff_id
               FROM model_tariffs WHERE model_id=? AND effective_at_utc<=?
               ORDER BY effective_at_utc DESC LIMIT 1""", (model_id, now),
        ).fetchone()
        return "legacy:" + legacy[5] if legacy is not None and all(rate == 0 for rate in tuple(legacy)[:5]) else None

    def _eligible(self, conn, model_id, tokens, now):
        if EmergencyShutdown.is_stopped_in(conn):
            return False
        config = conn.execute(
            """SELECT q.* FROM free_quota_models q
               JOIN model_registry m USING (model_id) JOIN providers p USING (provider_id)
               WHERE q.model_id=? AND m.is_active=1 AND m.verified=1 AND m.is_archived=0
                 AND p.is_active=1 AND p.verified=1 AND p.is_archived=0
                 AND NOT EXISTS (SELECT 1 FROM provider_cooldowns d
                     WHERE d.provider_id=p.provider_id AND d.until_utc>?)""",
            (model_id, _validate_utc_datetime(self.db._now_utc(), "now_utc")),
        ).fetchone()
        if config is None or not self._confirmed_free(conn, model_id):
            return False
        for rules, field, identifier in (
            (config["pool_rules"], "pool_id", config["pool_id"]),
            (config["model_rules"], "model_id", model_id),
        ):
            for period, (requests, token_limit) in json.loads(rules).items():
                left_requests, left_tokens = requests - 1, token_limit - tokens
                start = self._window(period, now)
                entries = conn.execute(
                    f"""SELECT q.reserved_tokens,q.actual_tokens FROM free_quota_operations q
                        JOIN free_quota_models m USING (model_id) WHERE m.{field}=?
                        AND (q.state IN ('held','dispatched','uncertain')
                             OR (q.state='used' AND q.created_at>=?))""",
                    (identifier, start),
                )
                for reserved, actual in entries:
                    left_requests -= 1
                    left_tokens -= reserved if actual is None else actual
                    if min(left_requests, left_tokens) < 0:
                        break
                if min(left_requests, left_tokens) < 0:
                    return False
        return True

    def available(self, model_id, tokens):
        validate_money(tokens, allow_zero=True)
        with closing(self.db.connect()) as conn:
            conn.execute("BEGIN")
            return self._eligible(conn, model_id, tokens, int(self.db._now_utc().timestamp()))

    def reserve(self, operation_id, model_id, tokens):
        from src.finance import validate_identifier

        validate_identifier(operation_id, "operation_id")
        validate_money(tokens, allow_zero=True)
        with self.db.transaction() as conn:
            return self._reserve_in(conn, operation_id, model_id, tokens)

    def _reserve_in(self, conn, operation_id, model_id, tokens):
        now = int(self.db._now_utc().timestamp())
        if not self._eligible(conn, model_id, tokens, now):
            return False
        return bool(conn.execute(
            """INSERT INTO free_quota_operations VALUES (?,?,?,NULL,?,'held')
               ON CONFLICT(operation_id) DO NOTHING""", (operation_id, model_id, tokens, now),
        ).rowcount)

    def claim(self, operation_id):
        with self.db.transaction() as conn:
            if EmergencyShutdown.is_stopped_in(conn):
                return False
            operation = conn.execute(
                """SELECT model_id FROM free_quota_operations WHERE operation_id=? AND state='held'
                   AND NOT EXISTS (SELECT 1 FROM free_permits WHERE operation_id=?)""",
                (operation_id, operation_id),
            ).fetchone()
            if operation is None or not self._confirmed_free(conn, operation["model_id"]):
                return False
            return bool(conn.execute(
                """UPDATE free_quota_operations SET state='dispatched',created_at=?
                   WHERE operation_id=? AND state='held' AND model_id IN (
                       SELECT m.model_id FROM model_registry m JOIN providers p USING (provider_id)
                       WHERE m.is_active=1 AND m.is_archived=0 AND m.verified=1
                         AND p.is_active=1 AND p.is_archived=0 AND p.verified=1
                   )""",
                (int(self.db._now_utc().timestamp()), operation_id),
            ).rowcount)

    def finish(self, operation_id, *, actual_tokens=None, release=False):
        if release and actual_tokens is not None:
            raise ValueError("Release and measured usage conflict")
        if actual_tokens is not None:
            validate_money(actual_tokens, allow_zero=True)
        with self.db.transaction() as conn:
            if conn.execute("SELECT 1 FROM free_permits WHERE operation_id=?", (operation_id,)).fetchone():
                return False
            if release:
                return bool(conn.execute(
                    "UPDATE free_quota_operations SET state='released' WHERE operation_id=? AND state='held'",
                    (operation_id,),
                ).rowcount)
            if actual_tokens is None:
                return bool(conn.execute(
                    "UPDATE free_quota_operations SET state='uncertain' WHERE operation_id=? AND state='dispatched'",
                    (operation_id,),
                ).rowcount)
            return bool(conn.execute(
                """UPDATE free_quota_operations SET actual_tokens=?,state='used'
                   WHERE operation_id=? AND state IN ('dispatched','uncertain')""",
                (actual_tokens, operation_id),
            ).rowcount)

    def recover(self):
        """After exclusive controller restart, retain anything possibly accepted."""
        with self.db.transaction() as conn:
            return conn.execute(
                "UPDATE free_quota_operations SET state='uncertain' WHERE state='dispatched'"
            ).rowcount
