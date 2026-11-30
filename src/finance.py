"""Финансовый контроллер (копейки, резервы, сверка).

Вспомогательные функции для подэтапа 04.2.1:
- валидация денежных значений через validate_money из database.py;
- валидация строковых идентификаторов;
- расчёт SHA-256 отпечатка финансовой операции.

Внутренний финансовый учет ROUTER-03. Не разрешает внешние платежи.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import unicodedata
from contextlib import closing
from uuid import uuid4
from datetime import date, datetime, timezone
from typing import Any, Dict, Optional

from src.paid_policy import PaidPolicy, invalidate_unused_approvals
from src.recovery import enforce_integrity
from src.database import DatabaseManager, DatabaseError, TimeSource, validate_money

_ALLOWED_OPERATION_TYPES = frozenset({
    "reserve",
    "settle",
    "release",
    "mark_uncertain",
    "reconcile",
})


def validate_identifier(value: str, field_name: str) -> str:
    """Валидация строкового идентификатора.

    Требования:
    - только строка;
    - не пустая строка;
    - нет пробелов по краям (не исправлять автоматически);
    - максимальная длина 128 символов;
    - нет управляющих символов.
    """
    if not isinstance(value, str):
        raise TypeError(
            f"{field_name} должен быть str, получен {type(value).__name__}"
        )
    if value == "":
        raise ValueError(f"{field_name} не может быть пустой строкой")
    if value != value.strip():
        raise ValueError(f"{field_name} не должен содержать пробелы по краям")
    if len(value) > 128:
        raise ValueError(
            f"{field_name} превышает максимальную длину 128 символов: {len(value)}"
        )
    for ch in value:
        if unicodedata.category(ch) in ("Cc", "Cf", "Cs"):
            raise ValueError(
                f"{field_name} содержит недопустимый символ Unicode категории {unicodedata.category(ch)}: U+{ord(ch):04X}"
            )
    return value


def _validate_fingerprint_parameter_value(value: Any) -> None:
    """Проверка допустимости одного значения параметра для fingerprint.

    Допускаются только str, int, None. Запрещены bool, float и произвольные объекты.
    """
    if value is None:
        return
    if isinstance(value, bool):
        raise TypeError("bool не является допустимым типом параметра для fingerprint")
    if isinstance(value, int):
        return
    if isinstance(value, str):
        return
    raise TypeError(
        f"недопустимый тип параметра для fingerprint: {type(value).__name__}"
    )


def calculate_fingerprint(operation_type: str, parameters: dict) -> str:
    """Расчёт SHA-256 отпечатка финансовой операции.

    Отпечаток считается из типа операции и нормализованных параметров.
    Одинаковые параметры в разном порядке дают одинаковый отпечаток.
    Изменение типа операции или любого параметра меняет отпечаток.
    В отпечаток не включается текущее время, секреты или персональные данные.

    Допустимые типы операций: reserve, settle, release, mark_uncertain, reconcile.
    Допустимые значения параметров: str, int, None. Запрещены bool, float и произвольные объекты.
    """
    if not isinstance(operation_type, str):
        raise TypeError(
            f"operation_type должен быть str, получен {type(operation_type).__name__}"
        )
    if operation_type not in _ALLOWED_OPERATION_TYPES:
        raise ValueError(
            f"Недопустимый тип операции: {operation_type}. "
            f"Допустимые: {sorted(_ALLOWED_OPERATION_TYPES)}"
        )
    if not isinstance(parameters, dict):
        raise TypeError(
            f"parameters должен быть dict, получен {type(parameters).__name__}"
        )

    for key, val in parameters.items():
        if not isinstance(key, str):
            raise TypeError(
                f"ключ параметра должен быть str, получен {type(key).__name__}"
            )
        _validate_fingerprint_parameter_value(val)

    payload = {
        "operation_type": operation_type,
        "parameters": parameters,
    }
    serialized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    return digest


class FinanceController:
    def __init__(
        self,
        db_manager: Optional[DatabaseManager] = None,
        daily_limit_kopecks: int = 110000,
        time_source: Optional[TimeSource] = None,
        *,
        per_request_limit=None,
        provider_daily_limits=None,
        model_daily_limits=None,
        financial_policy=None,
    ) -> None:
        """Инициализация финансового контроллера.

        db_manager — экземпляр DatabaseManager для доступа к SQLite.
        daily_limit_kopecks — доверенный суточный лимит из конфигурации владельца
            (используется, если в БД отсутствует строка daily_budget для текущей даты).
        time_source — доверенный источник времени (TimeSource из database.py).
        """
        from src.free_quota import FreeQuota

        self._db = db_manager
        self.free_quota = FreeQuota(db_manager) if db_manager is not None else None
        validate_money(daily_limit_kopecks, allow_zero=True, allow_negative=False)
        self._daily_limit_kopecks = daily_limit_kopecks
        self._time_source = time_source
        if per_request_limit is not None:
            validate_money(per_request_limit, allow_zero=True)
        self._per_request_limit = per_request_limit
        self._provider_daily_limits = self._validate_scope_limits(provider_daily_limits)
        self._model_daily_limits = self._validate_scope_limits(model_daily_limits)
        self._policy_required = financial_policy is not None
        self._policy_hash = None
        self._task_agents = {}
        self._agent_limits = {}
        self._free_agent_rules = {}
        self._agent_scope = {}
        if self._policy_required:
            required = {"task_agents", "agent_limits", "per_request_limit",
                        "provider_daily_limits", "model_daily_limits"}
            if (type(financial_policy) is not dict or not required <= set(financial_policy)
                    or set(financial_policy) - required - {"free_agent_limits", "agent_scope"}):
                raise ValueError("Invalid controller financial policy")
            if any(value is not None for value in (per_request_limit, provider_daily_limits, model_daily_limits)):
                raise ValueError("Conflicting controller financial policies")
            for key in ("task_agents", "agent_limits", "provider_daily_limits", "model_daily_limits"):
                if type(financial_policy[key]) is not dict:
                    raise ValueError("Invalid controller financial policy map")
            self._task_agents = dict(financial_policy["task_agents"])
            for task, agent in self._task_agents.items():
                validate_identifier(task, "task_id")
                validate_identifier(agent, "agent_id")
            for agent, limits in financial_policy["agent_limits"].items():
                validate_identifier(agent, "agent_id")
                if type(limits) is not dict or not limits or set(limits) - {"daily", "monthly"}:
                    raise ValueError("Invalid agent periods")
                for limit in limits.values():
                    validate_money(limit, allow_zero=True)
                self._agent_limits[agent] = dict(limits)
            if set(self._task_agents.values()) - self._agent_limits.keys():
                raise ValueError("Unknown agent in task assignments")
            request_limit = financial_policy["per_request_limit"]
            validate_money(request_limit, allow_zero=True)
            self._per_request_limit = request_limit
            self._provider_daily_limits = self._validate_scope_limits(financial_policy["provider_daily_limits"])
            self._model_daily_limits = self._validate_scope_limits(financial_policy["model_daily_limits"])
            free_rules = financial_policy.get("free_agent_limits", {})
            if type(free_rules) is not dict or set(free_rules) - self._agent_limits.keys():
                raise ValueError("Invalid free agent quota mapping")
            self._free_agent_rules = {agent: json.loads(FreeQuota._encode_rules(rules))
                                      for agent, rules in free_rules.items()}
            scope = financial_policy.get("agent_scope", {})
            if type(scope) is not dict or set(scope) - self._agent_limits.keys():
                raise ValueError("Invalid agent scope")
            for agent, filters in scope.items():
                if type(filters) is not dict or set(filters) != {"models", "providers"}:
                    raise ValueError("Invalid agent scope filters")
                for values in filters.values():
                    if type(values) is not list:
                        raise ValueError("Invalid agent scope identifiers")
                    for value in values:
                        validate_identifier(value, "scope_id")
                self._agent_scope[agent] = {key: frozenset(values) for key, values in filters.items()}
            policy_bytes = json.dumps(financial_policy, sort_keys=True, ensure_ascii=True,
                                      separators=(",", ":")).encode("ascii")
            self._policy_hash = hashlib.sha256(policy_bytes).hexdigest()

    def _trusted_task_agent(self, conn, task_id):
        from src.approval import ApprovalConflict

        agent = self._task_agents.get(task_id)
        if agent is None and (self._policy_required or self._has_bound_policy(conn)):
            raise ApprovalConflict("Unknown trusted task agent")
        prior = conn.execute(
            """SELECT DISTINCT aa.agent_id FROM approval_agents aa
               JOIN approval_bindings b USING (approval_id) WHERE b.task_id=?
               UNION SELECT agent_id FROM free_permits WHERE task_id=?""", (task_id, task_id),
        ).fetchall()
        if any(row[0] != agent for row in prior):
            raise ApprovalConflict("Trusted task agent changed")
        return agent

    @staticmethod
    def _has_bound_policy(conn):
        return conn.execute("SELECT 1 FROM approval_agents LIMIT 1").fetchone() is not None

    def _agent_limit_reason(self, conn, row, amount, day):
        agent = row["agent_id"]
        if not self._policy_required:
            return "agent_policy_unavailable" if self._has_bound_policy(conn) else None
        if agent is None or self._task_agents.get(row["task_id"]) != agent:
            return "unknown_agent"
        if row["policy_hash"] != self._policy_hash:
            return "financial_policy_changed"
        for period, limit in self._agent_limits[agent].items():
            start = day if period == "daily" else day[:7] + "-01"
            entries = conn.execute(
                """SELECT r.amount_kopecks FROM approval_agents a
                   JOIN reservations r USING (approval_id)
                   WHERE a.agent_id=? AND r.status IN ('reserved','uncertain')
                   UNION ALL
                   SELECT t.amount_kopecks FROM approval_agents a
                   JOIN reservations r USING (approval_id)
                   JOIN financial_transactions t USING (reservation_id)
                   WHERE a.agent_id=? AND t.type='charge' AND t.financial_date_msk BETWEEN ? AND ?""",
                (agent, agent, start, day),
            )
            remaining = limit - amount
            for (cost,) in entries:
                remaining -= cost
                if remaining < 0:
                    break
            if remaining < 0:
                return "agent_" + period + "_limit"
        return None


    @staticmethod
    def _validate_scope_limits(limits):
        limits = {} if limits is None else dict(limits)
        for identifier, limit in limits.items():
            validate_identifier(identifier, "scope_id")
            validate_money(limit, allow_zero=True)
        return limits

    def agent_can_select(self, agent, model_id, provider_id):
        if agent not in self._agent_scope:
            return True
        scope = self._agent_scope[agent]
        return model_id in scope["models"] and provider_id in scope["providers"]

    def _approval_limit_reason(self, conn, row, amount, day):
        identity_reason = self._agent_limit_reason(conn, row, amount, day)
        if identity_reason is not None:
            return identity_reason
        if self._policy_required and not self.agent_can_select(
            row["agent_id"], row["model_id"], row["provider_id"],
        ):
            return "agent_scope"
        if self._per_request_limit is not None and amount > self._per_request_limit:
            return "request_limit"
        for field, limits, reason in (
            ("provider_id", self._provider_daily_limits, "provider_daily_limit"),
            ("model_id", self._model_daily_limits, "model_daily_limit"),
        ):
            identifier = row[field]
            if identifier not in limits:
                continue
            remaining = limits[identifier] - amount
            scope = conn.execute(
                f"""SELECT r.amount_kopecks
                    FROM provider_requests p JOIN reservations r USING (reservation_id)
                    WHERE p.{field}=? AND r.status IN ('reserved', 'uncertain')
                    UNION ALL
                    SELECT t.amount_kopecks
                    FROM provider_requests p JOIN financial_transactions t USING (reservation_id)
                    WHERE p.{field}=? AND t.type='charge' AND t.financial_date_msk=?""",
                (identifier, identifier, day),
            )
            for (cost,) in scope:
                remaining -= cost
                if remaining < 0:
                    break
            if remaining < 0:
                return reason
        return None

    def paid_requests_state(self) -> Dict[str, Any]:
        with closing(self._db.connect()) as conn:
            conn.execute("BEGIN")
            budget, _now = self._budget_snapshot(conn)
            enabled, revision = PaidPolicy.state_in(conn)
            from src.shutdown import EmergencyShutdown
            return {
                "enabled": enabled,
                "revision": revision,
                "emergency_stop": EmergencyShutdown.is_stopped_in(conn),
                "financial_lock_active": budget["financial_lock_active"],
                "clock_rollback_detected": budget["clock_rollback_detected"],
                "available_kopecks": budget["available_kopecks"],
            }

    def set_paid_requests(self, enabled, expected_revision=None):
        """Owner-only durable switch. Disabling invalidates unused approvals."""
        if type(enabled) is not bool:
            raise ValueError("Invalid paid policy state")
        if expected_revision is not None and (
            type(expected_revision) is not int or expected_revision < 0
        ):
            raise ValueError("Invalid policy revision")
        from uuid import uuid4
        from src.paid_policy import PaidPolicyConflict, ENABLE_ACTION, DISABLE_ACTION
        from src.shutdown import EmergencyShutdown

        with self._db.transaction() as conn:
            budget, now = self._budget_snapshot(conn)
            current, revision = PaidPolicy.state_in(conn)
            if expected_revision is not None and revision != expected_revision:
                raise PaidPolicyConflict("Paid policy changed")
            if enabled == current:
                return {"enabled": current, "revision": revision, "changed": False}

            day = budget["financial_date_msk"]
            stamp = now.isoformat()
            if enabled:
                if (EmergencyShutdown.is_stopped_in(conn)
                        or budget["financial_lock_active"]
                        or budget["clock_rollback_detected"]
                        or budget["available_kopecks"] <= 0):
                    raise PaidPolicyConflict("Paid policy cannot be enabled")
                action = ENABLE_ACTION
            else:
                action = DISABLE_ACTION
                invalidated = invalidate_unused_approvals(
                    conn, now=now, day=day, action="approval_invalidated_paid_off",
                )
            conn.execute(
                """INSERT INTO audit_events
                   (event_id, actor, action, entity_type, entity_id, result,
                    financial_date_msk, created_at_utc)
                   VALUES (?, 'owner', ?, 'router', 'local', 'success', ?, ?)""",
                (uuid4().hex, action, day, stamp),
            )
            new_enabled, new_revision = PaidPolicy.state_in(conn)
        return {
            "enabled": new_enabled,
            "revision": new_revision,
            "changed": True,
            "invalidated_approvals": 0 if enabled else invalidated,
        }

    def check_budget(self, amount_kopecks: int) -> Dict[str, Any]:
        """Offline paid-request decision. Never executes a provider request."""
        validate_money(amount_kopecks)
        with closing(self._db.connect()) as conn:
            conn.execute("BEGIN")
            budget, _now = self._budget_snapshot(conn)
            enabled, revision = PaidPolicy.state_in(conn)
            from src.shutdown import EmergencyShutdown
            if EmergencyShutdown.is_stopped_in(conn):
                reason = "emergency_stop"
            elif budget["financial_lock_active"]:
                reason = "financial_lock"
            elif budget["clock_rollback_detected"]:
                reason = "clock_rollback"
            elif not enabled:
                reason = "paid_requests_disabled"
            elif amount_kopecks > budget["available_kopecks"]:
                reason = "insufficient_budget"
            else:
                reason = None
            return {
                "allowed": reason is None,
                "reason": reason,
                "max_cost_kopecks": amount_kopecks,
                "requires_approval": True,
                "paid_requests_allowed": enabled,
                "policy_revision": revision,
                "available_kopecks": budget["available_kopecks"],
            }

    def reserve(self, amount_kopecks: int, *, task_id: str,
                operation_id: str) -> Dict[str, Any]:
        """Internal reservation only; never authorizes provider requests."""
        validate_money(amount_kopecks)
        validate_identifier(task_id, "task_id")
        validate_identifier(operation_id, "operation_id")
        if self._db is None:
            raise DatabaseError("DatabaseManager не настроен")
        try:
            with self._db.transaction() as conn:
                from src.shutdown import EmergencyShutdown
                if EmergencyShutdown.is_stopped_in(conn):
                    return {"reserved": False, "reservation_id": None, "reason": "emergency_stop"}
                return self._reserve_in(conn, amount_kopecks, task_id, operation_id)
        except sqlite3.Error as exc:
            raise DatabaseError("Ошибка транзакции резервирования") from exc

    def _reserve_in(self, conn, amount_kopecks, task_id, operation_id, *, approval_id=None):
        fingerprint = calculate_fingerprint("reserve", {
            "task_id": task_id, "amount_kopecks": amount_kopecks,
            **({"approval_id": approval_id} if approval_id is not None else {}),
        })
        budget, now = self._budget_snapshot(conn)
        day = budget["financial_date_msk"]
        stamp = now.isoformat()
        if enforce_integrity(conn, day, stamp):
            return {"reserved": False, "reservation_id": None, "reason": "financial_lock"}
        exists = conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (task_id,)).fetchone() is not None
        previous = conn.execute(
            "SELECT operation_type, parameters_fingerprint, result_json FROM financial_operations WHERE operation_id=?",
            (operation_id,),
        ).fetchone()
        def audit(result, reason, reservation_id=None):
            conn.execute("""INSERT INTO audit_events
                (event_id, operation_id, actor, action, entity_type, entity_id,
                 task_id, reservation_id, amount_kopecks, operation_type,
                 result, rejection_reason, financial_date_msk, created_at_utc)
                VALUES (?, ?, 'finance_controller', 'reserve', 'financial_operation', ?, ?, ?, ?, 'reserve', ?, ?, ?, ?)""",
                (uuid4().hex, operation_id, operation_id, task_id if exists else None,
                 reservation_id, amount_kopecks, result, reason, day, stamp))
        if previous is not None:
            if previous[0] == "reserve" and previous[1] == fingerprint:
                result = json.loads(previous[2])
                if not isinstance(result, dict) or type(result.get("reserved")) is not bool:
                    raise DatabaseError("Некорректный сохраненный результат")
                return result
            audit("rejected", "operation_id_conflict")
            return {"reserved": False, "reservation_id": None, "reason": "operation_id_conflict"}
        reason = None
        if budget["clock_rollback_detected"]:
            reason = "clock_rollback"
        elif budget["financial_lock_active"]:
            reason = "financial_lock"
        elif not exists:
            reason = "task_not_found"
        elif amount_kopecks > budget["available_kopecks"]:
            reason = "insufficient_budget"
        if not budget["clock_rollback_detected"]:
            conn.execute("INSERT INTO daily_budget (financial_date_msk, limit_kopecks, updated_at_utc) VALUES (?, ?, ?) ON CONFLICT(financial_date_msk) DO NOTHING", (day, budget["limit_kopecks"], stamp))
            conn.execute("UPDATE max_recorded_financial_date SET max_financial_date_msk=?, max_recorded_utc=? WHERE id=1", (day, stamp))
        rid = uuid4().hex if reason is None else None
        result = {"reserved": reason is None, "reservation_id": rid,
                  "reason": reason, "operation_id": operation_id,
                  "amount_kopecks": amount_kopecks, "financial_date_msk": day}
        code = "success" if reason is None else "rejected"
        conn.execute("""INSERT INTO financial_operations
            (operation_id, operation_type, parameters_fingerprint, result_code,
             result_json, created_at_utc, financial_date_msk)
            VALUES (?, 'reserve', ?, ?, ?, ?, ?)""",
            (operation_id, fingerprint, code, json.dumps(result, allow_nan=False), stamp, day))
        if rid is not None:
            conn.execute("""INSERT INTO reservations
                (reservation_id, task_id, approval_id, operation_id, parameters_fingerprint,
                 amount_kopecks, status, financial_date_msk, created_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, 'reserved', ?, ?)""",
                (rid, task_id, approval_id, operation_id, fingerprint, amount_kopecks, day, stamp))
            conn.execute("UPDATE financial_operations SET reservation_id=? WHERE operation_id=?", (rid, operation_id))
            conn.execute("""INSERT INTO financial_transactions
                (transaction_id, operation_id, parameters_fingerprint, reservation_id,
                 amount_kopecks, type, financial_date_msk, created_at_utc)
                VALUES (?, ?, ?, ?, ?, 'reservation', ?, ?)""",
                (uuid4().hex, operation_id, fingerprint, rid, amount_kopecks, day, stamp))
        audit(code, reason, rid)
        return result

    def get_budget(self) -> Dict[str, Any]:
        """Получить согласованный снимок бюджета без изменения данных."""
        if self._db is None:
            raise DatabaseError("DatabaseManager не настроен")

        conn = self._db.connect()

        try:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN")

            result, _ = self._budget_snapshot(conn)
            conn.commit()
            return result

        except sqlite3.Error as exc:
            conn.rollback()
            raise DatabaseError(
                f"Ошибка чтения финансовых данных: {exc}"
            ) from exc

        except BaseException:
            conn.rollback()
            raise

        finally:
            conn.close()
    def _budget_snapshot(self, conn: sqlite3.Connection):
        """Read budget and trusted time on the caller transaction."""
        row = conn.execute(
            "SELECT max_financial_date_msk, max_recorded_utc "
            "FROM max_recorded_financial_date WHERE id = 1"
        ).fetchone()

        if row is None:
            raise DatabaseError(
                "Отсутствует контрольная финансовая запись"
            )

        max_date, recorded_raw = row

        try:
            if date.fromisoformat(max_date).isoformat() != max_date:
                raise ValueError("Expected YYYY-MM-DD")

            recorded_dt = datetime.fromisoformat(recorded_raw)

            if (
                recorded_dt.tzinfo is None
                or recorded_dt.utcoffset() is None
            ):
                raise ValueError("Timezone required")

            recorded_dt = recorded_dt.astimezone(timezone.utc)

            if self._db._moscow_date_from_utc(recorded_dt) != max_date:
                raise ValueError("Financial date mismatch")

        except (TypeError, ValueError, OverflowError) as exc:
            raise DatabaseError(
                "Некорректная контрольная финансовая запись"
            ) from exc

        source = (
            self._time_source
            if self._time_source is not None
            else self._db._time_source
        )

        now = source.now_utc()

        if not isinstance(now, datetime):
            raise DatabaseError("Некорректный тип времени")

        if now.tzinfo is None or now.utcoffset() is None:
            raise DatabaseError("Время не содержит часовой пояс")

        now = now.astimezone(timezone.utc)
        current_date = self._db._moscow_date_from_utc(now)

        clock_rollback_detected = (
            now < recorded_dt or current_date < max_date
        )

        effective_date = max(current_date, max_date)

        row = conn.execute(
            "SELECT limit_kopecks FROM daily_budget "
            "WHERE financial_date_msk = ?",
            (effective_date,),
        ).fetchone()

        if row is None:
            if effective_date <= max_date:
                raise DatabaseError(
                    "Отсутствует обязательная запись дневного бюджета"
                )

            limit_kopecks = self._daily_limit_kopecks
            budget_source = "config"
        else:
            limit_kopecks = row[0]
            budget_source = "database"

        spent_row = conn.execute(
            "SELECT COALESCE(SUM(amount_kopecks), 0) "
            "FROM financial_transactions "
            "WHERE type = 'charge' AND financial_date_msk = ?",
            (effective_date,),
        ).fetchone()

        reserved_row = conn.execute(
            "SELECT COALESCE(SUM(amount_kopecks), 0) "
            "FROM reservations "
            "WHERE status IN ('reserved', 'uncertain')"
        ).fetchone()

        if spent_row is None or reserved_row is None:
            raise DatabaseError(
                "Не удалось получить финансовые показатели"
            )

        try:
            limit_kopecks = validate_money(
                limit_kopecks, allow_zero=True
            )
            spent_kopecks = validate_money(
                spent_row[0], allow_zero=True
            )
            reserved_kopecks = validate_money(
                reserved_row[0], allow_zero=True
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise DatabaseError(
                "Некорректное денежное значение в базе"
            ) from exc

        financial_lock_active = conn.execute(
            "SELECT 1 FROM financial_lock "
            "WHERE is_active = 1 LIMIT 1"
        ).fetchone() is not None

        available_kopecks = (
            limit_kopecks
            - spent_kopecks
            - reserved_kopecks
        )

        can_reserve = (
            available_kopecks > 0
            and not financial_lock_active
            and not clock_rollback_detected
        )

        result = {
            "financial_date_msk": effective_date,
            "limit_kopecks": limit_kopecks,
            "spent_kopecks": spent_kopecks,
            "reserved_kopecks": reserved_kopecks,
            "available_kopecks": available_kopecks,
            "financial_lock_active": financial_lock_active,
            "budget_source": budget_source,
            "clock_rollback_detected": clock_rollback_detected,
            "can_reserve": can_reserve,
            "currency": "RUB",
            "unit": "kopecks",
        }

        return result, now

    def settle(self, actual_cost_kopecks: int, *, reservation_id: str, operation_id: str):
        validate_money(actual_cost_kopecks, allow_zero=True)
        return self._finish("settle", reservation_id, operation_id, actual_cost_kopecks)

    def release(self, *, reservation_id: str, operation_id: str):
        return self._finish("release", reservation_id, operation_id)

    def mark_uncertain(self, *, reservation_id: str, operation_id: str):
        return self._finish("mark_uncertain", reservation_id, operation_id)

    def reconcile(self, actual_cost_kopecks: int, *, reservation_id: str, operation_id: str):
        validate_money(actual_cost_kopecks, allow_zero=True)
        return self._finish("reconcile", reservation_id, operation_id, actual_cost_kopecks)

    @staticmethod
    def _simulation_dispatch_day(conn, request_id):
        row = conn.execute(
            """SELECT financial_date_msk FROM audit_events WHERE request_id=?
               AND actor='finance_controller' AND action='simulation_dispatch' AND result='success'""",
            (request_id,),
        ).fetchone()
        return row[0] if row is not None else None

    def _claim_simulation(self, request_id, request_bytes):
        """Persist the one-way dispatch boundary before invoking the mock."""
        from src.shutdown import EmergencyShutdown

        if not isinstance(request_bytes, bytes) or not 1 <= len(request_bytes) <= 1048576:
            return False
        digest = hashlib.sha256(request_bytes).hexdigest()
        with self._db.transaction() as conn:
            row = conn.execute(
                """SELECT q.reservation_id, q.status, q.provider_id, r.status AS reservation_status,
                          q.request_content_hash, r.financial_date_msk AS reservation_day,
                          b.catalog_revision, b.financial_date_msk, a.expires_at_utc, aa.policy_hash
                   FROM provider_requests q JOIN reservations r USING (reservation_id)
                   JOIN approvals a ON a.approval_id=q.approval_id
                   JOIN approval_bindings b ON b.approval_id=q.approval_id
                   LEFT JOIN approval_agents aa ON aa.approval_id=q.approval_id
                   JOIN tasks t ON t.task_id=q.task_id
                   JOIN task_attempts x ON x.attempt_id=b.attempt_id AND x.task_id=q.task_id
                   WHERE q.request_id=? AND q.request_id='sim-' || q.approval_id
                     AND r.operation_id='approval-' || q.approval_id AND a.status='used'
                     AND t.status IN ('pending','in_progress') AND x.status='pending'
                     AND x.provider_id=q.provider_id AND x.model_id=q.model_id""",
                (request_id,),
            ).fetchone()
            if (row is None or row["status"] != "pending" or row["reservation_status"] != "reserved"
                    or row["request_content_hash"] != digest
                    or row["policy_hash"] != self._policy_hash
                    or (self._policy_hash is None and self._has_bound_policy(conn))
                    or self._simulation_dispatch_day(conn, request_id) is not None):
                return False
            budget, now = self._budget_snapshot(conn)
            revision = conn.execute("SELECT revision FROM catalog_revision WHERE id=1").fetchone()[0]
            if (EmergencyShutdown.is_stopped_in(conn) or budget["financial_lock_active"]
                    or budget["clock_rollback_detected"] or not PaidPolicy.is_enabled_in(conn)
                    or revision != row["catalog_revision"]
                    or conn.execute("SELECT 1 FROM provider_cooldowns WHERE provider_id=? AND until_utc>?",
                                    (row["provider_id"], now.isoformat())).fetchone()
                    or budget["financial_date_msk"] != row["financial_date_msk"]
                    or budget["financial_date_msk"] != row["reservation_day"]
                    or now >= datetime.fromisoformat(row["expires_at_utc"])
                    or enforce_integrity(conn, budget["financial_date_msk"], now.isoformat())):
                return False
            conn.execute(
                """INSERT INTO audit_events
                   (event_id,actor,action,entity_type,entity_id,request_id,reservation_id,
                    result,financial_date_msk,created_at_utc)
                   VALUES (?,'finance_controller','simulation_dispatch','provider_request',?,?,?,
                           'success',?,?)""",
                (uuid4().hex, request_id, request_id, row["reservation_id"],
                 budget["financial_date_msk"], now.isoformat()),
            )
            return True

    def _finish_simulation(self, kind, reservation_id, approval_id, *, cost=None):
        if kind not in {"settle", "release", "mark_uncertain", "reconcile"}:
            raise ValueError("Unsupported simulation completion")
        if kind in {"settle", "reconcile"}:
            validate_money(cost, allow_zero=True)
        elif cost is not None:
            raise ValueError("Unexpected simulation cost")
        return self._finish(
            kind, reservation_id, "simulation-" + kind + "-" + reservation_id,
            cost, simulation_approval_id=approval_id,
        )

    def finish_metered_simulation(self, kind, reservation_id, approval_id, *, usage, confirmed_cost, tariff_version=None):
        """Complete a synthetic operation using trusted usage and billing evidence."""
        from src.tariff import UnknownTariffError, calculate_metered_cost

        if kind not in {"settle", "reconcile"}:
            raise ValueError("Unsupported metered completion")
        with closing(self._db.connect()) as conn:
            tariff = conn.execute(
                """SELECT t.version,t.rates,t.multiplier FROM approval_metering m
                   JOIN metered_tariffs t ON t.version=m.tariff_version
                   JOIN reservations r USING (approval_id)
                   WHERE r.reservation_id=? AND m.approval_id=?""", (reservation_id, approval_id),
            ).fetchone()
        if tariff is None:
            raise ValueError("Metered reservation unavailable")
        try:
            if tariff_version is not None and tariff_version != tariff["version"]:
                raise ValueError("Tariff version mismatch")
            validate_money(confirmed_cost, allow_zero=True)
            snapshot = dict(usage) if type(usage) is dict else None
            calculated = calculate_metered_cost(json.loads(tariff["rates"]), snapshot, tariff["multiplier"])
        except (UnknownTariffError, ValueError, TypeError, OverflowError):
            if kind == "settle":
                return self._finish_simulation("mark_uncertain", reservation_id, approval_id)
            raise ValueError("Trusted billing evidence required")
        if kind == "settle" and confirmed_cost != calculated:
            return self._finish_simulation("mark_uncertain", reservation_id, approval_id)
        return self._finish(
            kind, reservation_id, "simulation-" + kind + "-" + reservation_id,
            confirmed_cost, simulation_approval_id=approval_id,
            metering=(json.dumps(snapshot, sort_keys=True), calculated),
        )

    def recover_simulations(self, *, approval_scope=None):
        """Recover pending intents during exclusive executor startup. Never dispatch."""
        with closing(self._db.connect()) as conn:
            pending = conn.execute(
                """SELECT request_id, reservation_id, approval_id FROM provider_requests
                   WHERE status='pending' AND request_id='sim-' || approval_id
                      AND (? IS NULL OR approval_id=?)""",
                (approval_scope, approval_scope),
            ).fetchall()
        result = {"released": 0, "uncertain": 0}
        for row in pending:
            args = (row["reservation_id"], row["approval_id"])
            if self._finish_simulation("release", *args)["released"]:
                result["released"] += 1
            elif self._finish_simulation("mark_uncertain", *args)["uncertain"]:
                result["uncertain"] += 1
        return result

    def _finish(self, kind, rid, oid, cost=None, *, simulation_approval_id=None, metering=None):
        validate_identifier(rid, "reservation_id")
        validate_identifier(oid, "operation_id")
        parameters = {"reservation_id": rid, "actual_cost_kopecks": cost}
        if simulation_approval_id is not None:
            parameters["approval_id"] = simulation_approval_id
        if metering is not None:
            parameters["usage_sha256"] = hashlib.sha256(metering[0].encode()).hexdigest()
            parameters["calculated_kopecks"] = metering[1]
        fp = calculate_fingerprint(kind, parameters)
        if self._db is None:
            raise DatabaseError("DatabaseManager не настроен")
        try:
            with self._db.transaction() as c:
                budget, now = self._budget_snapshot(c)
                day, stamp = budget["financial_date_msk"], now.isoformat()
                r = c.execute("SELECT * FROM reservations WHERE reservation_id=?", (rid,)).fetchone()
                request = c.execute(
                    "SELECT request_id, status FROM provider_requests WHERE reservation_id=?", (rid,)
                ).fetchone()
                previous = c.execute("SELECT * FROM financial_operations WHERE operation_id=?", (oid,)).fetchone()
                linked = rid if r is not None else None
                task = r["task_id"] if r is not None else None
                def audit(code, reason):
                    c.execute("""INSERT INTO audit_events
                        (event_id,operation_id,actor,action,entity_type,entity_id,task_id,
                        reservation_id,amount_kopecks,operation_type,result,rejection_reason,
                        financial_date_msk,created_at_utc)
                        VALUES (?,?,'finance_controller',?,'financial_operation',?,?,?,?,?,?,?,?,?)""",
                        (uuid4().hex,oid,kind,oid,task,linked,cost,kind,code,reason,day,stamp))
                flag = {"settle":"settled","release":"released","mark_uncertain":"uncertain","reconcile":"reconciled"}[kind]
                if previous is not None:
                    if previous["operation_type"] == kind and previous["parameters_fingerprint"] == fp:
                        result = json.loads(previous["result_json"])
                        if not isinstance(result, dict) or type(result.get(flag)) is not bool:
                            raise DatabaseError("Invalid stored result")
                        return result
                    audit("rejected","operation_id_conflict")
                    return {flag:False,"reason":"operation_id_conflict"}
                dispatch_day = self._simulation_dispatch_day(c, request["request_id"]) if request else None
                reason = None
                if r is None:
                    reason = "reservation_not_found"
                elif (
                    r["approval_id"] != simulation_approval_id
                    or (
                        simulation_approval_id is not None
                        and r["operation_id"] != "approval-" + simulation_approval_id
                    )
                    or (request is not None and simulation_approval_id is None)
                    or (simulation_approval_id is not None and (
                        request is None or request["request_id"] != "sim-" + simulation_approval_id
                    ))
                ):
                    reason = "provider_request_not_supported"
                elif request is not None and (
                    request["status"] != ("uncertain" if kind == "reconcile" else "pending")
                    or (dispatch_day is not None) != (kind != "release")
                ):
                    reason = "simulation_phase_mismatch"
                elif r["status"] != ("uncertain" if kind == "reconcile" else "reserved"):
                    reason = "invalid_reservation_status"
                elif kind == "release" and budget["clock_rollback_detected"]:
                    reason = "clock_rollback"
                if reason is None and kind in {"settle", "reconcile"} and simulation_approval_id is not None:
                    exists = c.execute(
                        "SELECT 1 FROM approval_metering WHERE approval_id=?", (simulation_approval_id,),
                    ).fetchone()
                    if bool(exists) != (metering is not None):
                        return {flag: False, "reason": "metered_evidence_required"}
                amount = r["amount_kopecks"] if r is not None else 0
                success = reason is None
                overrun = success and cost is not None and cost > amount
                released = (amount if kind == "release" else max(0, amount-cost) if cost is not None else 0) if success else 0
                result = {flag:success,"reason":reason,"operation_id":oid,"reservation_id":rid,
                          "actual_cost_kopecks":cost,"released_kopecks":released,
                          "overrun":overrun,"financial_date_msk":day}
                if success and dispatch_day is not None and cost is not None:
                    result["charge_financial_date_msk"] = dispatch_day
                code = "uncertain" if success and kind == "mark_uncertain" else "success" if success else "rejected"
                # A recovery probe for a dispatched intent must not occupy the release id.
                if reason == "simulation_phase_mismatch":
                    return result
                if not budget["clock_rollback_detected"]:
                    c.execute("INSERT INTO daily_budget VALUES (?,?,?) ON CONFLICT(financial_date_msk) DO NOTHING",
                              (day,budget["limit_kopecks"],stamp))
                    c.execute("UPDATE max_recorded_financial_date SET max_financial_date_msk=?,max_recorded_utc=? WHERE id=1",(day,stamp))
                c.execute("""INSERT INTO financial_operations
                    (operation_id,operation_type,parameters_fingerprint,reservation_id,result_code,result_json,created_at_utc,financial_date_msk)
                    VALUES (?,?,?,?,?,?,?,?)""",(oid,kind,fp,linked,code,json.dumps(result,allow_nan=False),stamp,day))
                if success:
                    if metering is not None:
                        c.execute("INSERT INTO metered_settlements VALUES (?,?,?,?,?)",
                                  (oid, simulation_approval_id, metering[0], metering[1], cost))
                    def ledger(typ, value, ledger_day=day):
                        c.execute("""INSERT INTO financial_transactions
                            (transaction_id,operation_id,parameters_fingerprint,reservation_id,amount_kopecks,type,financial_date_msk,created_at_utc)
                            VALUES (?,?,?,?,?,?,?,?)""",(uuid4().hex,oid,fp,rid,value,typ,ledger_day,stamp))
                    if kind == "mark_uncertain":
                        c.execute("UPDATE reservations SET status='uncertain' WHERE reservation_id=?",(rid,))
                    elif kind == "release":
                        c.execute("UPDATE reservations SET status='released',released_at_utc=? WHERE reservation_id=?",(stamp,rid))
                    else:
                        c.execute("UPDATE reservations SET status='settled',settled_at_utc=? WHERE reservation_id=?",(stamp,rid))
                        ledger("charge", cost, dispatch_day or day)
                    if released:
                        ledger("release",-released)
                    if request is not None:
                        request_id = request["request_id"]
                        state = {"settle": "completed", "release": "failed",
                                 "mark_uncertain": "uncertain", "reconcile": "reconciled"}[kind]
                        c.execute(
                            """UPDATE provider_requests SET status=?, actual_cost_kopecks=?,
                               cost_is_known=?, finished_at_utc=? WHERE request_id=?""",
                            (state, cost, int(cost is not None), stamp if state != "uncertain" else None, request_id),
                        )
                        if kind == "mark_uncertain":
                            c.execute(
                                """INSERT INTO financial_lock
                                   (lock_id,reason,triggered_at_utc,financial_date_msk,operation_id,reservation_id,request_id)
                                   VALUES (?,'simulation_uncertain',?,?,?,?,?)""",
                                (uuid4().hex, stamp, day, oid, rid, request_id),
                            )
                        elif kind == "reconcile":
                            c.execute(
                                """UPDATE financial_lock SET is_active=0 WHERE request_id=?
                                   AND reason='simulation_uncertain'""", (request_id,),
                            )
                    if overrun or budget["clock_rollback_detected"]:
                        c.execute("""INSERT INTO financial_lock
                            (lock_id,reason,triggered_at_utc,financial_date_msk,operation_id,reservation_id,created_at_utc)
                            VALUES (?,?,?,?,?,?,?)""",(uuid4().hex,"reservation_overrun" if overrun else "clock_rollback",stamp,day,oid,rid,stamp))
                audit(code,reason)
                return result
        except sqlite3.Error as exc:
            raise DatabaseError("Ошибка финансовой транзакции") from exc

    def get_transaction_history(self, *, reservation_id=None, operation_id=None,
                                task_id=None, operation_type=None, financial_date_msk=None,
                                limit=100, offset=0):
        """Read-only operation history, with ledger and audit details per operation."""
        if type(limit) is not int or not 1 <= limit <= 500 or type(offset) is not int or not 0 <= offset <= 2**63-1:
            raise ValueError("Invalid pagination")
        filters, args = [], []
        for column, value in (("reservation_id", reservation_id), ("operation_id", operation_id)):
            if value is not None:
                validate_identifier(value, column)
                filters.append("o." + column + "=?")
                args.append(value)
        if task_id is not None:
            validate_identifier(task_id, "task_id")
            filters.append("(r.task_id=? OR EXISTS (SELECT 1 FROM audit_events a WHERE a.operation_id=o.operation_id AND a.task_id=?))")
            args.extend((task_id, task_id))
        if operation_type is not None:
            if operation_type not in _ALLOWED_OPERATION_TYPES:
                raise ValueError("Invalid operation type")
            filters.append("o.operation_type=?")
            args.append(operation_type)
        if financial_date_msk is not None:
            if date.fromisoformat(financial_date_msk).isoformat() != financial_date_msk:
                raise ValueError("Invalid financial date")
            filters.append("o.financial_date_msk=?")
            args.append(financial_date_msk)
        if self._db is None:
            raise DatabaseError("DatabaseManager не настроен")
        c = self._db.connect()
        try:
            c.execute("PRAGMA query_only=ON")
            c.execute("BEGIN")
            sql = """SELECT o.operation_id,o.operation_type,o.reservation_id,o.result_code,
                     o.created_at_utc,o.financial_date_msk,r.task_id
                     FROM financial_operations o LEFT JOIN reservations r ON r.reservation_id=o.reservation_id"""
            if filters:
                sql += " WHERE " + " AND ".join(filters)
            sql += " ORDER BY o.created_at_utc DESC,o.operation_id DESC LIMIT ? OFFSET ?"
            result = [dict(row) for row in c.execute(sql, (*args, limit, offset))]
            for item in result:
                oid = item["operation_id"]
                item["transactions"] = [dict(row) for row in c.execute(
                    "SELECT transaction_id,type,amount_kopecks,financial_date_msk,created_at_utc FROM financial_transactions WHERE operation_id=? ORDER BY rowid", (oid,))]
                item["audit_events"] = [dict(row) for row in c.execute(
                    "SELECT event_id,action,result,rejection_reason,amount_kopecks,created_at_utc FROM audit_events WHERE operation_id=? ORDER BY rowid LIMIT 500", (oid,))]
            return result
        except sqlite3.Error as exc:
            raise DatabaseError("Ошибка чтения истории") from exc
        finally:
            c.close()
