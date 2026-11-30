"""РўРµСЃС‚С‹ РґР»СЏ FinanceController.settle() (РїРѕРґСЌС‚Р°Рї 04.2.4, ROUTER-03)."""

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from src.database import DatabaseManager, DatabaseError, TimeSource
from src.finance import FinanceController

MOSCOW_DATE = '2026-01-15'
NOW_UTC = datetime(2026, 1, 15, 10, 0, 0, tzinfo=timezone.utc)


class FixedTimeSource(TimeSource):
    """РЈРїСЂР°РІР»СЏРµРјС‹Р№ РёСЃС‚РѕС‡РЅРёРє РІСЂРµРјРµРЅРё СЃ С„РёРєСЃРёСЂРѕРІР°РЅРЅС‹Рј now_utc()."""

    def __init__(self, now_utc: datetime) -> None:
        self._now_utc = now_utc

    def now_utc(self) -> datetime:
        return self._now_utc


class TestSettle(unittest.TestCase):
    """6 С‚РµСЃС‚РѕРІ РґР»СЏ FinanceController.settle()."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = FixedTimeSource(NOW_UTC)
        self.db_path = str(Path(tmp.name) / 'settle.sqlite')
        self.db = DatabaseManager(self.db_path, self.clock)
        self.db.initialize(110000)
        self.f = FinanceController(self.db)
        with self.db.transaction() as c:
            c.execute(
                "INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) "
                "VALUES ('t','hash','2026-01-15')"
            )

    def reserve(self, amount: int = 30000, operation_id: str = 'op',
                task_id: str = 't'):
        return self.f.reserve(
            amount, task_id=task_id, operation_id=operation_id
        )

    def settle(self, actual_cost_kopecks: int, reservation_id: str,
               operation_id: str = 'settle-op'):
        return self.f.settle(
            actual_cost_kopecks,
            reservation_id=reservation_id,
            operation_id=operation_id,
        )

    def count(self, table: str) -> int:
        with self.db.transaction() as c:
            return c.execute(
                f'SELECT COUNT(*) FROM {table}'
            ).fetchone()[0]

    def new_controller(self) -> FinanceController:
        """РќРѕРІС‹Р№ РєРѕРЅС‚СЂРѕР»Р»РµСЂ РїРѕРІРµСЂС… С‚РѕР№ Р¶Рµ Р±Р°Р·С‹ РґР°РЅРЅС‹С…."""
        db = DatabaseManager(self.db_path, self.clock)
        return FinanceController(db)

    def test_01_reserve_and_settle(self):
        """1. Р РµР·РµСЂРІ 30000, СЃРїРёСЃР°РЅРёРµ 22000, РґРѕСЃС‚СѓРїРЅС‹Р№ Р±СЋРґР¶РµС‚ 88000."""
        r = self.reserve(30000, 'op1')
        self.assertTrue(r['reserved'])
        self.assertIsNotNone(r['reservation_id'])

        s = self.settle(22000, r['reservation_id'], 'settle1')
        self.assertTrue(s['settled'])
        self.assertIsNone(s['reason'])
        self.assertEqual(s['actual_cost_kopecks'], 22000)
        self.assertEqual(s['released_kopecks'], 8000)
        self.assertFalse(s['overrun'])
        self.assertEqual(s['operation_id'], 'settle1')
        self.assertEqual(s['reservation_id'], r['reservation_id'])

        budget = self.f.get_budget()
        self.assertEqual(budget['available_kopecks'], 88000)
        self.assertEqual(budget['spent_kopecks'], 22000)
        self.assertEqual(budget['reserved_kopecks'], 0)

    def test_02_settle_equals_reserve(self):
        """2. РЎРїРёСЃР°РЅРёРµ СЂР°РІРЅРѕ СЂРµР·РµСЂРІСѓ."""
        r = self.reserve(30000, 'op2')
        s = self.settle(30000, r['reservation_id'], 'settle2')
        self.assertTrue(s['settled'])
        self.assertIsNone(s['reason'])
        self.assertEqual(s['actual_cost_kopecks'], 30000)
        self.assertEqual(s['released_kopecks'], 0)
        self.assertFalse(s['overrun'])

    def test_03_zero_actual_cost(self):
        """3. РќСѓР»РµРІР°СЏ С„Р°РєС‚РёС‡РµСЃРєР°СЏ СЃС‚РѕРёРјРѕСЃС‚СЊ."""
        r = self.reserve(30000, 'op3')
        s = self.settle(0, r['reservation_id'], 'settle3')
        self.assertTrue(s['settled'])
        self.assertIsNone(s['reason'])
        self.assertEqual(s['actual_cost_kopecks'], 0)
        self.assertEqual(s['released_kopecks'], 30000)
        self.assertFalse(s['overrun'])

    def test_04_overrun_exceeds_reserve(self):
        """4. РџСЂРµРІС‹С€РµРЅРёРµ СЂРµР·РµСЂРІР° СЃ СѓС‡С‘С‚РѕРј РїРѕР»РЅРѕР№ СЃС‚РѕРёРјРѕСЃС‚Рё."""
        r = self.reserve(30000, 'op4')
        s = self.settle(35000, r['reservation_id'], 'settle4')
        self.assertTrue(s['settled'])
        self.assertIsNone(s['reason'])
        self.assertEqual(s['actual_cost_kopecks'], 35000)
        self.assertEqual(s['released_kopecks'], 0)
        self.assertTrue(s['overrun'])

        budget = self.f.get_budget()
        self.assertEqual(budget['spent_kopecks'], 35000)
        self.assertEqual(budget['available_kopecks'], 75000)
        self.assertEqual(budget['reserved_kopecks'], 0)

        with self.db.transaction() as c:
            row = c.execute(
                "SELECT amount_kopecks, type FROM financial_transactions "
                "WHERE type = 'charge'"
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row['amount_kopecks'], 35000)
        self.assertEqual(row['type'], 'charge')

    def test_05_daily_budget_exceeded(self):
        """5. РџСЂРµРІС‹С€РµРЅРёРµ СЃСѓС‚РѕС‡РЅРѕРіРѕ Р±СЋРґР¶РµС‚Р°."""
        r = self.reserve(30000, 'op5')
        self.assertTrue(r['reserved'])

        s = self.settle(120000, r['reservation_id'], 'settle5')
        self.assertTrue(s['settled'])
        self.assertIsNone(s['reason'])
        self.assertEqual(s['actual_cost_kopecks'], 120000)
        self.assertEqual(s['released_kopecks'], 0)
        self.assertTrue(s['overrun'])

        budget = self.f.get_budget()
        self.assertEqual(budget['spent_kopecks'], 120000)
        self.assertEqual(budget['available_kopecks'], -10000)
        self.assertEqual(budget['reserved_kopecks'], 0)
        self.assertTrue(budget['financial_lock_active'])
        self.assertFalse(budget['can_reserve'])

        r2 = self.reserve(1000, 'op6')
        self.assertFalse(r2['reserved'])
        self.assertEqual(r2['reason'], 'financial_lock')

    def test_06_financial_lock_blocks_reserve(self):
        """6. РђРєС‚РёРІР°С†РёСЏ С„РёРЅР°РЅСЃРѕРІРѕР№ Р±Р»РѕРєРёСЂРѕРІРєРё Рё Р·Р°РїСЂРµС‚ РЅРѕРІРѕРіРѕ СЂРµР·РµСЂРІРёСЂРѕРІР°РЅРёСЏ."""
        r = self.reserve(30000, 'op7')
        s = self.settle(35000, r['reservation_id'], 'settle6')
        self.assertTrue(s['settled'])
        self.assertTrue(s['overrun'])

        budget = self.f.get_budget()
        self.assertTrue(budget['financial_lock_active'])
        self.assertFalse(budget['can_reserve'])

        with self.db.transaction() as c:
            lock = c.execute(
                "SELECT reason, is_active FROM financial_lock "
                "WHERE reservation_id = ?",
                (r['reservation_id'],),
            ).fetchone()
        self.assertIsNotNone(lock)
        self.assertEqual(lock['reason'], 'reservation_overrun')
        self.assertEqual(lock['is_active'], 1)

        # РќРѕРІС‹Р№ РєРѕРЅС‚СЂРѕР»Р»РµСЂ РїРѕРІРµСЂС… С‚РѕР№ Р¶Рµ Р±Р°Р·С‹ вЂ” Р±Р»РѕРєРёСЂРѕРІРєР° СЃРѕС…СЂР°РЅСЏРµС‚СЃСЏ.
        f2 = self.new_controller()
        budget2 = f2.get_budget()
        self.assertTrue(budget2['financial_lock_active'])
        self.assertFalse(budget2['can_reserve'])

        r2 = f2.reserve(1000, task_id='t', operation_id='op8')
        self.assertFalse(r2['reserved'])
        self.assertEqual(r2['reason'], 'financial_lock')


if __name__ == '__main__':
    unittest.main()
