"""Тесты для FinanceController.get_budget() (подэтап 04.2.2, ROUTER-03)."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path

from src.database import DatabaseManager, DatabaseError, TimeSource
from src.finance import FinanceController

MOSCOW_DATE = '2026-01-15'
RECORDED_UTC = '2026-01-15T10:00:00+00:00'
NOW_UTC = datetime(2026, 1, 15, 10, 0, 0, tzinfo=timezone.utc)


class FixedTimeSource(TimeSource):
    """Управляемый источник времени с фиксированным now_utc()."""

    def __init__(self, now_utc: datetime) -> None:
        self._now_utc = now_utc

    def now_utc(self) -> datetime:
        return self._now_utc


class TestFinanceBudget(unittest.TestCase):
    """30 тестов для FinanceController.get_budget()."""

    def _create_db(self, daily_limit: int = 110000,
                   now_utc: datetime | None = None):
        if now_utc is None:
            now_utc = NOW_UTC

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / 'budget.sqlite'

        ts = FixedTimeSource(now_utc)
        db = DatabaseManager(str(db_path), time_source=ts)
        db.initialize(daily_limit)

        conn = db.connect()
        self.addCleanup(conn.close)
        return db, conn

    def _set_max_recorded(self, conn, max_date: str, recorded_utc: str) -> None:
        conn.execute(
            "UPDATE max_recorded_financial_date "
            "SET max_financial_date_msk = ?, max_recorded_utc = ? WHERE id = 1",
            (max_date, recorded_utc),
        )
        conn.commit()

    def _insert_providers(self, conn) -> None:
        conn.execute(
            "INSERT INTO providers "
            "(provider_id, name, protocol, created_at_utc, updated_at_utc) "
            "VALUES (?, ?, ?, ?, ?)",
            ('p1', 'Provider 1', 'builtin', RECORDED_UTC, RECORDED_UTC),
        )

    def _insert_model_registry(self, conn) -> None:
        conn.execute(
            "INSERT INTO model_registry "
            "(model_id, provider_id, name, complexity_level, cost_per_unit_kopecks, "
            "cost_is_known, created_at_utc, updated_at_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ('m1', 'p1', 'Model 1', 'L1', 0, 1, RECORDED_UTC, RECORDED_UTC),
        )

    def _insert_task(self, conn, task_id='t1', date: str = MOSCOW_DATE) -> None:
        conn.execute(
            "INSERT INTO tasks "
            "(task_id, user_query_hash, financial_date_msk, created_at_utc, updated_at_utc) "
            "VALUES (?, ?, ?, ?, ?)",
            (task_id, 'hash', date, RECORDED_UTC, RECORDED_UTC),
        )

    def _insert_approval(self, conn, approval_id='a1', task_id='t1',
                         amount: int = 30000) -> None:
        conn.execute(
            "INSERT INTO approvals "
            "(approval_id, task_id, request_content_hash, provider_id, model_id, "
            "max_cost_kopecks, expires_at_utc, status, created_at_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (approval_id, task_id, 'hash', 'p1', 'm1', amount,
             '2026-01-16T00:00:00+00:00', 'approved', RECORDED_UTC),
        )

    def _insert_financial_operation(self, conn, operation_id='o1',
                                    operation_type: str = 'reserve',
                                    date: str = MOSCOW_DATE) -> None:
        conn.execute(
            "INSERT INTO financial_operations "
            "(operation_id, operation_type, parameters_fingerprint, result_code, "
            "result_json, financial_date_msk, created_at_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (operation_id, operation_type, 'fp', 'success', '{}', date, RECORDED_UTC),
        )

    def _insert_reservation(self, conn, reservation_id='r1', task_id='t1',
                            approval_id='a1', operation_id='o1',
                            amount: int = 30000, status: str = 'reserved',
                            date: str = MOSCOW_DATE) -> None:
        self._insert_providers(conn)
        self._insert_model_registry(conn)
        self._insert_task(conn, task_id, date)
        self._insert_approval(conn, approval_id, task_id, amount)
        self._insert_financial_operation(conn, operation_id, 'reserve', date)
        conn.execute(
            "INSERT INTO reservations "
            "(reservation_id, task_id, approval_id, operation_id, parameters_fingerprint, "
            "amount_kopecks, status, financial_date_msk, created_at_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (reservation_id, task_id, approval_id, operation_id, 'fp', amount,
             status, date, RECORDED_UTC),
        )

    def _insert_transaction(self, conn, transaction_id='tx1', operation_id='op1',
                            amount: int = 0, type_: str = 'charge',
                            date: str = MOSCOW_DATE) -> None:
        op_type_map = {
            'reservation': 'reserve',
            'charge': 'settle',
            'release': 'release',
            'refund': 'refund',
        }
        operation_type = op_type_map.get(type_, 'settle')
        self._insert_financial_operation(conn, operation_id, operation_type, date)
        conn.execute(
            "INSERT INTO financial_transactions "
            "(transaction_id, operation_id, parameters_fingerprint, request_id, "
            "reservation_id, amount_kopecks, type, financial_date_msk, created_at_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (transaction_id, operation_id, 'fp', None, None, amount, type_,
             date, RECORDED_UTC),
        )

    def _insert_financial_lock(self, conn, lock_id='l1', is_active: int = 1,
                               date: str = MOSCOW_DATE) -> None:
        conn.execute(
            "INSERT INTO financial_lock "
            "(lock_id, reason, triggered_at_utc, financial_date_msk, is_active, created_at_utc) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (lock_id, 'test lock', RECORDED_UTC, date, is_active, RECORDED_UTC),
        )

    def _make_controller(self, db, time_source=None,
                         daily_limit: int = 110000) -> FinanceController:
        return FinanceController(
            db, daily_limit_kopecks=daily_limit, time_source=time_source
        )

    def _snapshot(self, conn) -> dict:
        tables = [
            'providers', 'model_registry', 'tasks', 'approvals',
            'provider_requests', 'financial_operations', 'reservations',
            'financial_transactions', 'audit_events',
            'daily_budget', 'max_recorded_financial_date', 'financial_lock',
        ]
        snapshot = {}
        for table in tables:
            rows = conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            snapshot[table] = [tuple(row) for row in rows]
        return snapshot

    # --- Обязательные тесты ---

    def test_01_initial_budget(self):
        """1. Начальный бюджет — 110000 копеек."""
        db, conn = self._create_db()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC)
        )
        result = controller.get_budget()
        self.assertEqual(result['limit_kopecks'], 110000)
        self.assertEqual(result['spent_kopecks'], 0)
        self.assertEqual(result['reserved_kopecks'], 0)
        self.assertEqual(result['available_kopecks'], 110000)
        self.assertEqual(result['financial_date_msk'], MOSCOW_DATE)
        self.assertEqual(result['budget_source'], 'database')
        self.assertTrue(result['can_reserve'])
        self.assertFalse(result['financial_lock_active'])
        self.assertFalse(result['clock_rollback_detected'])

    def test_02_active_reserve(self):
        """2. Активный резерв 30000 — доступно 80000."""
        db, conn = self._create_db()
        self._insert_reservation(conn, amount=30000, status='reserved')
        conn.commit()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC)
        )
        result = controller.get_budget()
        self.assertEqual(result['limit_kopecks'], 110000)
        self.assertEqual(result['spent_kopecks'], 0)
        self.assertEqual(result['reserved_kopecks'], 30000)
        self.assertEqual(result['available_kopecks'], 80000)
        self.assertTrue(result['can_reserve'])

    def test_03_settled_reserve_and_charge(self):
        """3. Завершённый резерв 30000 и списание 22000 — доступно 88000."""
        db, conn = self._create_db()
        self._insert_reservation(conn, amount=30000, status='settled')
        self._insert_transaction(conn, amount=22000, type_='charge')
        conn.commit()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC)
        )
        result = controller.get_budget()
        self.assertEqual(result['limit_kopecks'], 110000)
        self.assertEqual(result['spent_kopecks'], 22000)
        self.assertEqual(result['reserved_kopecks'], 0)
        self.assertEqual(result['available_kopecks'], 88000)

    def test_04_previous_day_reserve_counts(self):
        """4. Активный резерв предыдущего дня учитывается."""
        db, conn = self._create_db()
        self._insert_reservation(conn, amount=30000, status='reserved',
                                 date='2026-01-14')
        conn.commit()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC)
        )
        result = controller.get_budget()
        self.assertEqual(result['reserved_kopecks'], 30000)
        self.assertEqual(result['available_kopecks'], 80000)

    def test_05_uncertain_reserve_counts(self):
        """5. Резерв со статусом uncertain учитывается."""
        db, conn = self._create_db()
        self._insert_reservation(conn, amount=30000, status='uncertain')
        conn.commit()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC)
        )
        result = controller.get_budget()
        self.assertEqual(result['reserved_kopecks'], 30000)
        self.assertEqual(result['available_kopecks'], 80000)

    def test_06_released_reserve_not_counted(self):
        """6. Резерв со статусом released не учитывается."""
        db, conn = self._create_db()
        self._insert_reservation(conn, amount=30000, status='released')
        conn.commit()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC)
        )
        result = controller.get_budget()
        self.assertEqual(result['reserved_kopecks'], 0)
        self.assertEqual(result['available_kopecks'], 110000)

    def test_07_settled_reserve_not_counted(self):
        """7. Резерв со статусом settled не учитывается повторно."""
        db, conn = self._create_db()
        self._insert_reservation(conn, amount=30000, status='settled')
        conn.commit()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC)
        )
        result = controller.get_budget()
        self.assertEqual(result['reserved_kopecks'], 0)
        self.assertEqual(result['available_kopecks'], 110000)

    def test_08_non_charge_transactions_not_expenses(self):
        """8. Транзакции reservation, release и refund не считаются расходами."""
        db, conn = self._create_db()
        self._insert_transaction(conn, transaction_id='tx_res', operation_id='op_res',
                                 amount=5000, type_='reservation')
        self._insert_transaction(conn, transaction_id='tx_rel', operation_id='op_rel',
                                 amount=-5000, type_='release')
        self._insert_transaction(conn, transaction_id='tx_ref', operation_id='op_ref',
                                 amount=-5000, type_='refund')
        conn.commit()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC)
        )
        result = controller.get_budget()
        self.assertEqual(result['spent_kopecks'], 0)
        self.assertEqual(result['available_kopecks'], 110000)

    def test_09_previous_day_charge_not_counted(self):
        """9. Списания предыдущего дня не учитываются в текущих расходах."""
        db, conn = self._create_db()
        self._insert_transaction(conn, amount=50000, type_='charge', date='2026-01-14')
        conn.commit()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC)
        )
        result = controller.get_budget()
        self.assertEqual(result['spent_kopecks'], 0)
        self.assertEqual(result['available_kopecks'], 110000)

    def test_10_moscow_day_rollover(self):
        """10. Переход суток по московскому времени."""
        db, conn = self._create_db()
        rollover_utc = datetime(2026, 1, 15, 21, 0, 0, tzinfo=timezone.utc)
        controller = self._make_controller(
            db, time_source=FixedTimeSource(rollover_utc)
        )
        result = controller.get_budget()
        self.assertEqual(result['financial_date_msk'], '2026-01-16')
        self.assertEqual(result['budget_source'], 'config')
        self.assertEqual(result['limit_kopecks'], 110000)

    def test_11_new_day_uses_config_limit(self):
        """11. Новый день без записи бюджета использует доверенный лимит конфигурации."""
        db, conn = self._create_db()
        next_day_utc = datetime(2026, 1, 16, 5, 0, 0, tzinfo=timezone.utc)
        controller = self._make_controller(
            db, time_source=FixedTimeSource(next_day_utc), daily_limit=90000
        )
        result = controller.get_budget()
        self.assertEqual(result['financial_date_msk'], '2026-01-16')
        self.assertEqual(result['limit_kopecks'], 90000)
        self.assertEqual(result['budget_source'], 'config')

    def test_12_db_limit_priority_over_config(self):
        """12. Лимит из БД имеет приоритет над конфигурацией."""
        db, conn = self._create_db(daily_limit=110000)
        conn.execute(
            "UPDATE daily_budget SET limit_kopecks = 50000 "
            "WHERE financial_date_msk = ?",
            (MOSCOW_DATE,),
        )
        conn.commit()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC), daily_limit=110000
        )
        result = controller.get_budget()
        self.assertEqual(result['limit_kopecks'], 50000)
        self.assertEqual(result['budget_source'], 'database')
        self.assertEqual(result['available_kopecks'], 50000)

    def test_13_zero_limit_forbids_reserve(self):
        """13. Нулевой лимит запрещает резервирование."""
        db, conn = self._create_db(daily_limit=0)
        conn.execute(
            "UPDATE daily_budget SET limit_kopecks = 0 "
            "WHERE financial_date_msk = ?",
            (MOSCOW_DATE,),
        )
        conn.commit()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC), daily_limit=0
        )
        result = controller.get_budget()
        self.assertEqual(result['limit_kopecks'], 0)
        self.assertEqual(result['available_kopecks'], 0)
        self.assertFalse(result['can_reserve'])

    def test_14_active_financial_lock(self):
        """14. Активная финансовая блокировка."""
        db, conn = self._create_db()
        self._insert_financial_lock(conn, is_active=1)
        conn.commit()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC)
        )
        result = controller.get_budget()
        self.assertTrue(result['financial_lock_active'])
        self.assertFalse(result['can_reserve'])

    def test_15_inactive_financial_lock(self):
        """15. Неактивная финансовая блокировка."""
        db, conn = self._create_db()
        self._insert_financial_lock(conn, is_active=0)
        conn.commit()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC)
        )
        result = controller.get_budget()
        self.assertFalse(result['financial_lock_active'])
        self.assertTrue(result['can_reserve'])

    def test_16_overdraft(self):
        """16. Перерасход: списание 120000 при лимите 110000 даёт -10000."""
        db, conn = self._create_db()
        self._insert_transaction(conn, amount=120000, type_='charge')
        conn.commit()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC)
        )
        result = controller.get_budget()
        self.assertEqual(result['spent_kopecks'], 120000)
        self.assertEqual(result['available_kopecks'], -10000)
        self.assertFalse(result['can_reserve'])

    def test_17_clock_rollback_same_day(self):
        """17. Откат времени в пределах одних суток."""
        db, conn = self._create_db(
            now_utc=datetime(2026, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
        )
        rollback_utc = datetime(2026, 1, 15, 9, 0, 0, tzinfo=timezone.utc)
        controller = self._make_controller(
            db, time_source=FixedTimeSource(rollback_utc)
        )
        result = controller.get_budget()
        self.assertEqual(result['financial_date_msk'], MOSCOW_DATE)
        self.assertTrue(result['clock_rollback_detected'])
        self.assertFalse(result['can_reserve'])

    def test_18_clock_rollback_previous_day(self):
        """18. Откат времени на предыдущие сутки."""
        db, conn = self._create_db(
            now_utc=datetime(2026, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
        )
        rollback_utc = datetime(2026, 1, 14, 20, 0, 0, tzinfo=timezone.utc)
        controller = self._make_controller(
            db, time_source=FixedTimeSource(rollback_utc)
        )
        result = controller.get_budget()
        self.assertEqual(result['financial_date_msk'], MOSCOW_DATE)
        self.assertTrue(result['clock_rollback_detected'])
        self.assertFalse(result['can_reserve'])

    def test_19_equivalent_time_different_tz(self):
        """19. Эквивалентное время с разными часовыми поясами."""
        db, conn = self._create_db()
        tz_utc_minus_3 = timezone(timedelta(hours=-3))
        now_utc_1 = datetime(2026, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
        now_utc_2 = datetime(2026, 1, 15, 7, 0, 0, tzinfo=tz_utc_minus_3)
        controller_1 = self._make_controller(
            db, time_source=FixedTimeSource(now_utc_1)
        )
        controller_2 = self._make_controller(
            db, time_source=FixedTimeSource(now_utc_2)
        )
        result_1 = controller_1.get_budget()
        result_2 = controller_2.get_budget()
        self.assertEqual(result_1, result_2)
        self.assertEqual(result_1['financial_date_msk'], MOSCOW_DATE)

    def test_20_naive_time_rejected(self):
        """20. Время без часового пояса отклоняется."""
        db, conn = self._create_db()
        naive_time = datetime(2026, 1, 15, 10, 0, 0)
        controller = self._make_controller(
            db, time_source=FixedTimeSource(naive_time)
        )
        with self.assertRaises(DatabaseError) as cm:
            controller.get_budget()
        self.assertIn('часовой пояс', str(cm.exception))

    def test_21_invalid_time_type_rejected(self):
        """21. Некорректный тип времени отклоняется."""
        db, conn = self._create_db()
        controller = self._make_controller(
            db, time_source=FixedTimeSource('not a datetime')
        )
        with self.assertRaises(DatabaseError) as cm:
            controller.get_budget()
        self.assertIn('тип времени', str(cm.exception))

    def test_22_missing_control_record(self):
        """22. Отсутствие контрольной финансовой записи."""
        db, conn = self._create_db()
        conn.execute("DELETE FROM max_recorded_financial_date WHERE id = 1")
        conn.commit()
        conn.close()
        controller = self._make_controller(db)
        with self.assertRaises(DatabaseError):
            controller.get_budget()

    def test_23_invalid_financial_date_format(self):
        """23. Некорректный формат финансовой даты."""
        db, conn = self._create_db()
        self._set_max_recorded(conn, 'bad-date', RECORDED_UTC)
        controller = self._make_controller(db)
        with self.assertRaises(DatabaseError):
            controller.get_budget()

    def test_24_financial_date_utc_mismatch(self):
        """24. Несогласованность финансовой даты и UTC."""
        db, conn = self._create_db()
        self._set_max_recorded(conn, MOSCOW_DATE, '2026-01-16T10:00:00+00:00')
        controller = self._make_controller(db)
        with self.assertRaises(DatabaseError):
            controller.get_budget()

    def test_25_missing_database(self):
        """25. Отсутствующая база данных."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        missing_path = Path(tmp.name) / 'missing.sqlite'
        db = DatabaseManager(str(missing_path))
        controller = self._make_controller(db)
        with self.assertRaises(DatabaseError):
            controller.get_budget()

    def test_26_corrupt_database(self):
        """26. Повреждённая база данных."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        corrupt_path = Path(tmp.name) / 'corrupt.sqlite'
        corrupt_path.write_bytes(b'not a sqlite database' * 100)
        db = DatabaseManager(str(corrupt_path))
        controller = self._make_controller(db)
        with self.assertRaises(DatabaseError):
            controller.get_budget()

    def test_27_sqlite_sum_overflow(self):
        """27. Переполнение SQLite SUM."""
        db, conn = self._create_db()
        big = 2 ** 62
        self._insert_transaction(conn, transaction_id='tx1', operation_id='op1',
                                 amount=big, type_='charge')
        self._insert_transaction(conn, transaction_id='tx2', operation_id='op2',
                                 amount=big, type_='charge')
        conn.commit()
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC)
        )
        with self.assertRaises(DatabaseError):
            controller.get_budget()

    def test_28_no_data_changes_after_get_budget(self):
        """28. Отсутствие изменений данных после вызова get_budget."""
        db, conn = self._create_db()
        self._insert_reservation(conn, amount=30000, status='reserved')
        self._insert_transaction(conn, amount=5000, type_='charge')
        conn.commit()
        before = self._snapshot(conn)
        controller = self._make_controller(
            db, time_source=FixedTimeSource(NOW_UTC)
        )
        result_1 = controller.get_budget()
        result_2 = controller.get_budget()
        self.assertEqual(result_1, result_2)
        after = self._snapshot(conn)
        self.assertEqual(before, after)

    def test_29_no_db_manager(self):
        """29. Вызов без DatabaseManager отклоняется."""
        controller = FinanceController(None)
        with self.assertRaises(DatabaseError) as cm:
            controller.get_budget()
        self.assertIn('DatabaseManager не настроен', str(cm.exception))

    def test_30_invalid_limit_types_and_values(self):
        """30. Некорректные типы и значения лимита отклоняются."""
        with self.assertRaises(TypeError):
            FinanceController(daily_limit_kopecks=True)
        with self.assertRaises(TypeError):
            FinanceController(daily_limit_kopecks=1.5)
        with self.assertRaises(TypeError):
            FinanceController(daily_limit_kopecks='110000')
        with self.assertRaises(ValueError):
            FinanceController(daily_limit_kopecks=-1)
        with self.assertRaises(OverflowError):
            FinanceController(daily_limit_kopecks=2 ** 63)


if __name__ == '__main__':
    unittest.main()
