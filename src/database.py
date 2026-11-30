"""Менеджер базы данных SQLite для MODEL ROUTER.

Обеспечивает:
- явную первичную инициализацию базы данных;
- открытие существующей базы в режиме mode=rw (без автоматического создания файла);
- версионирование схемы через таблицу schema_migrations;
- атомарные миграции с откатом при ошибке;
- проверку целостности (integrity_check + foreign_key_check);
- управление соединениями с foreign_keys, WAL, busy_timeout;
- транзакционный контекст с rollback при исключении;
- строгую проверку денежных типов.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

try:
    from zoneinfo import ZoneInfo

    MOSCOW_TZ = ZoneInfo("Europe/Moscow")
except Exception as exc:  # pragma: no cover - зависит от данных ОС
    MOSCOW_TZ = None
    _ZONEINFO_ERROR = exc
else:
    _ZONEINFO_ERROR = None


_INITIALIZATION_LOCK = threading.RLock()

SCHEMA_VERSION = 9

_REQUIRED_TABLES = frozenset({
    "schema_migrations",
    "max_recorded_financial_date",
    "financial_lock",
    "providers",
    "model_registry",
    "provider_api_keys",
    "tasks",
    "task_attempts",
    "task_errors",
    "approvals",
    "reservations",
    "provider_requests",
    "financial_operations",
    "financial_transactions",
    "daily_budget",
    "audit_events",
})


class DatabaseError(Exception):
    """Базовая ошибка базы данных."""


class DatabaseNotFoundError(DatabaseError):
    """База данных не найдена (файл отсутствует)."""


class DatabaseInaccessibleError(DatabaseError):
    """База данных недоступна (права, блокировка, иное OperationalError)."""


class DatabaseCorruptError(DatabaseError):
    """База данных повреждена."""


class SchemaVersionError(DatabaseError):
    """Неподдерживаемая или некорректная версия схемы."""


class SQLiteStrictUnsupportedError(DatabaseError):
    """Версия SQLite не поддерживает STRICT-таблицы."""


class TimeSource:
    """Источник времени. По умолчанию использует системные часы."""

    def now_utc(self) -> datetime:
        return datetime.now(timezone.utc)


class SystemTimeSource(TimeSource):
    pass


def validate_money(
    value: Any,
    allow_zero: bool = False,
    allow_negative: bool = False,
) -> int:
    """Валидация денежного значения в копейках.

    Отклоняет bool, float, строки и прочие нецелые типы.
    Проверяет обе границы диапазона SQLite INTEGER:
    -(2**63) <= value <= 2**63 - 1.
    """
    if isinstance(value, bool):
        raise TypeError("bool не является допустимым денежным типом")
    if not isinstance(value, int):
        raise TypeError(
            f"денежное значение должно быть int, получен {type(value).__name__}"
        )
    min_int = -(2**63)
    max_int = 2**63 - 1
    if value < min_int or value > max_int:
        raise OverflowError(
            f"денежное значение выходит за пределы SQLite INTEGER: {value}"
        )
    if value < 0 and not allow_negative:
        raise ValueError("денежное значение не может быть отрицательным")
    if value == 0 and not allow_zero:
        raise ValueError("денежное значение должно быть строго больше нуля")
    return value


def _validate_utc_datetime(value: Any, field_name: str) -> str:
    """Валидировать, что значение — datetime с часовым поясом, и вернуть ISO UTC."""
    if not isinstance(value, datetime):
        raise TypeError(
            f"{field_name} должен быть datetime, получен {type(value).__name__}"
        )
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} должен содержать часовой пояс")
    return value.astimezone(timezone.utc).isoformat()


def validate_result_json(value: Any) -> str:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, (dict, list)):
        raise TypeError("Expected JSON object or array")
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False
    )


class DatabaseManager:
    def __init__(
        self, db_path: str, time_source: Optional[TimeSource] = None
    ) -> None:
        self.db_path = str(Path(db_path).resolve())
        self._resolved_uri = Path(self.db_path).resolve().as_uri()
        self._time_source = time_source or SystemTimeSource()

    def _now_utc(self) -> datetime:
        return self._time_source.now_utc()

    def _moscow_date_from_utc(self, dt_utc: datetime) -> str:
        if MOSCOW_TZ is None:
            raise RuntimeError(
                "Данные часового пояса Europe/Moscow недоступны на этой системе. "
                "Убедитесь, что установлены tzdata или системные данные часовых поясов."
            )
        return dt_utc.astimezone(MOSCOW_TZ).date().isoformat()

    def _configure_connection(self, conn: sqlite3.Connection) -> None:
        """Применить PRAGMA-настройки и проверить их фактическое применение.

        Закрывает соединение при ошибке настройки.
        """
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 30000")

            fk_row = conn.execute("PRAGMA foreign_keys").fetchone()
            if not fk_row or int(fk_row[0]) != 1:
                conn.close()
                raise DatabaseError("Не удалось применить PRAGMA foreign_keys = ON")

            journal_row = conn.execute("PRAGMA journal_mode").fetchone()
            if not journal_row or str(journal_row[0]).lower() != "wal":
                conn.close()
                raise DatabaseError("Не удалось применить PRAGMA journal_mode = WAL")

            bt_row = conn.execute("PRAGMA busy_timeout").fetchone()
            if not bt_row or int(bt_row[0]) != 30000:
                conn.close()
                raise DatabaseError("Не удалось применить PRAGMA busy_timeout = 30000")
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise

    def _check_sqlite_version(self) -> None:
        """Проверить минимальную версию SQLite для поддержки STRICT."""
        if sqlite3.sqlite_version_info < (3, 37, 0):
            raise SQLiteStrictUnsupportedError(
                f"Требуется SQLite >= 3.37.0 для поддержки STRICT-таблиц, "
                f"установлена версия {sqlite3.sqlite_version}"
            )

    def _validate_schema(self, conn: sqlite3.Connection, version: int = SCHEMA_VERSION) -> None:
        """Единая проверка схемы для connect и initialize.

        Проверяет:
        - точную историю миграций [1];
        - наличие всех 16 таблиц;
        - STRICT для каждой обязательной таблицы через PRAGMA table_list;
        - наличие контрольной записи с id = 1;
        - наличие записи daily_budget для максимальной зафиксированной финансовой даты.
        """
        row = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        if row is None:
            raise SchemaVersionError(
                "База данных не содержит таблицы schema_migrations"
            )

        rows = conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
        versions = [int(r[0]) for r in rows]
        if versions != list(range(1, version + 1)):
            raise SchemaVersionError(
                f"Неподдерживаемая история миграций: {versions}. "
                f"Ожидается {list(range(1, version + 1))}."
            )

        existing = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        required = _REQUIRED_TABLES | ({"model_tariffs", "catalog_revision"} if version >= 2 else set())
        if version >= 3:
            required |= {"approval_bindings"}
        if version >= 4:
            required |= {"approval_agents"}
        if version >= 5:
            required |= {"metered_tariffs", "approval_metering", "metered_settlements", "free_quota_models", "free_quota_operations"}
        if version >= 6:
            required |= {"free_permits"}
        if version >= 7:
            required |= {"provider_cooldowns"}
        if version >= 8:
            required |= {"routing_decisions", "routing_decision_links"}
        if version >= 9:
            required |= {"model_quality_observations"}
        missing = required - existing
        if missing:
            raise SchemaVersionError(
                f"Отсутствуют обязательные таблицы: {sorted(missing)}"
            )

        for table_name in sorted(required):
            row = conn.execute(
                "SELECT strict FROM pragma_table_list WHERE name = ?",
                (table_name,),
            ).fetchone()
            if row is None or int(row[0]) != 1:
                raise SchemaVersionError(
                    f"Таблица {table_name} не является STRICT"
                )

        row = conn.execute(
            "SELECT id FROM max_recorded_financial_date WHERE id = 1"
        ).fetchone()
        if row is None:
            raise SchemaVersionError(
                "База данных не содержит контрольной записи id = 1 "
                "в max_recorded_financial_date"
            )

        row = conn.execute(
            "SELECT max_financial_date_msk FROM max_recorded_financial_date WHERE id = 1"
        ).fetchone()
        if row is None:
            raise SchemaVersionError(
                "Не удалось получить максимальную финансовую дату"
            )
        max_date = row[0]
        row = conn.execute(
            "SELECT 1 FROM daily_budget WHERE financial_date_msk = ?",
            (max_date,),
        ).fetchone()
        if row is None:
            raise SchemaVersionError(
                f"Отсутствует запись daily_budget для даты {max_date}"
            )

    def _open_existing(self) -> sqlite3.Connection:
        try:
            Path(self.db_path).stat()
        except FileNotFoundError as exc:
            raise DatabaseNotFoundError(self.db_path) from exc
        except OSError as exc:
            raise DatabaseInaccessibleError(str(exc)) from exc

        conn = None
        try:
            conn = sqlite3.connect(
                self._resolved_uri + "?mode=rw",
                uri=True,
                timeout=30.0
            )
            self._configure_connection(conn)
            return conn
        except sqlite3.Error as exc:
            if conn is not None:
                conn.close()
            raise self._map_sqlite_error(exc) from exc
        except BaseException:
            if conn is not None:
                conn.close()
            raise

    @staticmethod
    def _map_sqlite_error(exc):
        code = (getattr(exc, "sqlite_errorcode", 0) or 0) & 255
        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            return DatabaseCorruptError(str(exc))
        return DatabaseInaccessibleError(str(exc))

    def connect(self) -> sqlite3.Connection:
        self._check_sqlite_version()
        conn = self._open_existing()
        try:
            self._validate_schema(conn)
            return conn
        except sqlite3.Error as exc:
            conn.close()
            raise self._map_sqlite_error(exc) from exc
        except BaseException:
            conn.close()
            raise

    def initialize(self, daily_limit_kopecks: int) -> None:
        # Serialize initialization in this process, including WAL setup.
        # Other processes may fail closed while the first migration is running.
        with _INITIALIZATION_LOCK:
            self._initialize_locked(daily_limit_kopecks)

    def _initialize_locked(self, daily_limit_kopecks: int) -> None:
        """Явная первичная инициализация базы данных.

        daily_limit_kopecks — обязательный параметр из доверенной конфигурации владельца.
        Нулевой лимит допустим и означает запрет расходов.

        Создаёт файл базы только если он не существует (атомарно, O_CREAT | O_EXCL).
        Существующий файл не перезаписывается. При конкурентной инициализации
        второй экземпляр получает ошибку с понятной диагностикой.
        """
        validate_money(daily_limit_kopecks, allow_zero=True, allow_negative=False)

        self._check_sqlite_version()

        if MOSCOW_TZ is None:
            raise RuntimeError(
                "Данные часового пояса Europe/Moscow недоступны на этой системе. "
                "Убедитесь, что установлены tzdata или системные данные часовых поясов."
            )

        try:
            fd = os.open(self.db_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
        except FileExistsError:
            self.upgrade()
            return
        except OSError as exc:
            raise DatabaseInaccessibleError(
                f"Не удалось создать базу данных: {self.db_path}: {exc}"
            ) from exc

        conn = self._open_existing()
        try:

            conn.execute("BEGIN EXCLUSIVE")
            try:
                now_utc = self._now_utc()
                now_utc_iso = _validate_utc_datetime(now_utc, "now_utc")
                moscow_date = self._moscow_date_from_utc(now_utc)

                row = conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name='schema_migrations'"
                ).fetchone()
                if row is not None:
                    rows = conn.execute(
                        "SELECT version FROM schema_migrations ORDER BY version"
                    ).fetchall()
                    versions = [int(r[0]) for r in rows]
                    if versions != [1]:
                        raise SchemaVersionError(
                            f"Некорректная история миграций: {versions}. "
                            f"Ожидается [1]."
                        )
                    self._validate_schema(conn)
                    conn.commit()
                    return

                conn.execute(
                    """
                    CREATE TABLE schema_migrations (
                        version INTEGER PRIMARY KEY NOT NULL,
                        applied_at_utc TEXT NOT NULL DEFAULT (datetime('now'))
                    ) STRICT
                    """
                )

                self._migration_001(
                    conn, daily_limit_kopecks, now_utc_iso, moscow_date
                )
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at_utc) VALUES (?, ?)",
                    (1, now_utc_iso),
                )

                self._migration_002(conn, now_utc_iso)
                self._migration_003(conn, now_utc_iso)
                self._migration_004(conn, now_utc_iso)
                self._migration_005(conn, now_utc_iso)
                self._migration_006(conn, now_utc_iso)
                self._migration_007(conn, now_utc_iso)
                self._migration_008(conn, now_utc_iso)
                self._migration_009(conn, now_utc_iso)
                self._validate_schema(conn)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        except sqlite3.Error as exc:
            raise self._map_sqlite_error(exc) from exc
        finally:
            conn.close()

    def upgrade(self) -> None:
        """Explicit upgrade of an existing database; never creates a missing file."""
        conn = self._open_existing()
        try:
            conn.execute("BEGIN EXCLUSIVE")
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone():
                raise SchemaVersionError("Missing migration history")
            versions = [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
            if versions == [1]:
                self._validate_schema(conn, 1)
                if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or conn.execute("PRAGMA foreign_key_check").fetchone():
                    raise DatabaseCorruptError("Integrity check failed")
                self._migration_002(conn, _validate_utc_datetime(self._now_utc(), "now_utc"))
            if versions in ([1], [1, 2]):
                self._validate_schema(conn, 2)
                if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or conn.execute("PRAGMA foreign_key_check").fetchone():
                    raise DatabaseCorruptError("Integrity check failed")
                self._migration_003(conn, _validate_utc_datetime(self._now_utc(), "now_utc"))
            if versions in ([1], [1, 2], [1, 2, 3]):
                self._validate_schema(conn, 3)
                if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or conn.execute("PRAGMA foreign_key_check").fetchone():
                    raise DatabaseCorruptError("Integrity check failed")
                self._migration_004(conn, _validate_utc_datetime(self._now_utc(), "now_utc"))
            if versions in ([1], [1, 2], [1, 2, 3], [1, 2, 3, 4]):
                self._validate_schema(conn, 4)
                if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or conn.execute("PRAGMA foreign_key_check").fetchone():
                    raise DatabaseCorruptError("Integrity check failed")
                self._migration_005(conn, _validate_utc_datetime(self._now_utc(), "now_utc"))
            if versions == list(range(1, len(versions) + 1)) and 1 <= len(versions) <= 5:
                self._validate_schema(conn, 5)
                if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or conn.execute("PRAGMA foreign_key_check").fetchone():
                    raise DatabaseCorruptError("Integrity check failed")
                self._migration_006(conn, _validate_utc_datetime(self._now_utc(), "now_utc"))
            if versions == list(range(1, len(versions) + 1)) and 1 <= len(versions) <= 6:
                self._validate_schema(conn, 6)
                if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or conn.execute("PRAGMA foreign_key_check").fetchone():
                    raise DatabaseCorruptError("Integrity check failed")
                self._migration_007(conn, _validate_utc_datetime(self._now_utc(), "now_utc"))
            if versions == list(range(1, len(versions) + 1)) and 1 <= len(versions) <= 7:
                self._validate_schema(conn, 7)
                if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or conn.execute("PRAGMA foreign_key_check").fetchone():
                    raise DatabaseCorruptError("Integrity check failed")
                self._migration_008(conn, _validate_utc_datetime(self._now_utc(), "now_utc"))
            if versions == list(range(1, len(versions) + 1)) and 1 <= len(versions) <= 8:
                self._validate_schema(conn, 8)
                if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or conn.execute("PRAGMA foreign_key_check").fetchone():
                    raise DatabaseCorruptError("Integrity check failed")
                self._migration_009(conn, _validate_utc_datetime(self._now_utc(), "now_utc"))
            self._validate_schema(conn)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _migration_002(self, conn, now):
        for sql in (
            "ALTER TABLE providers ADD COLUMN is_archived INTEGER NOT NULL DEFAULT 0 CHECK(is_archived IN (0,1))",
            "ALTER TABLE providers ADD COLUMN timeout_seconds INTEGER NOT NULL DEFAULT 30 CHECK(timeout_seconds BETWEEN 1 AND 600)",
            "ALTER TABLE model_registry ADD COLUMN api_model_id TEXT",
            "ALTER TABLE model_registry ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1))",
            "ALTER TABLE model_registry ADD COLUMN is_archived INTEGER NOT NULL DEFAULT 0 CHECK(is_archived IN (0,1))",
            "ALTER TABLE model_registry ADD COLUMN priority INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE model_registry ADD COLUMN max_output_tokens INTEGER NOT NULL DEFAULT 0 CHECK(max_output_tokens >= 0)",
            "ALTER TABLE model_registry ADD COLUMN capabilities_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(capabilities_json) AND json_type(capabilities_json)='array')",
            "CREATE TABLE catalog_revision (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL CHECK(revision>=0)) STRICT",
            "INSERT INTO catalog_revision VALUES (1,0)",
            "CREATE TABLE model_tariffs (tariff_id TEXT PRIMARY KEY NOT NULL, model_id TEXT NOT NULL REFERENCES model_registry(model_id) ON DELETE RESTRICT, effective_at_utc TEXT NOT NULL, input_rate INTEGER CHECK(input_rate>=0), output_rate INTEGER CHECK(output_rate>=0), cache_read_rate INTEGER CHECK(cache_read_rate>=0), cache_write_rate INTEGER CHECK(cache_write_rate>=0), reasoning_rate INTEGER CHECK(reasoning_rate>=0), multiplier TEXT NOT NULL, UNIQUE(model_id,effective_at_utc)) STRICT",
        ):
            conn.execute(sql)
        conn.execute("INSERT INTO schema_migrations(version,applied_at_utc) VALUES(2,?)", (now,))

    def _migration_003(self, conn, now):
        conn.execute("""
            CREATE TABLE approval_bindings (
                approval_id TEXT PRIMARY KEY REFERENCES approvals(approval_id) ON DELETE RESTRICT,
                task_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                catalog_revision INTEGER NOT NULL CHECK(catalog_revision >= 0),
                financial_date_msk TEXT NOT NULL,
                submitted_at_utc TEXT,
                invalidated_at_utc TEXT,
                FOREIGN KEY (approval_id, task_id) REFERENCES approvals(approval_id, task_id),
                FOREIGN KEY (attempt_id, task_id) REFERENCES task_attempts(attempt_id, task_id)
            ) STRICT
        """)
        conn.execute("INSERT INTO schema_migrations(version,applied_at_utc) VALUES(3,?)", (now,))

    def _migration_004(self, conn, now):
        conn.execute("""
            CREATE TABLE approval_agents (
                approval_id TEXT PRIMARY KEY REFERENCES approval_bindings(approval_id) ON DELETE RESTRICT,
                agent_id TEXT NOT NULL,
                policy_hash TEXT NOT NULL
            ) STRICT
        """)
        conn.execute("CREATE INDEX approval_agents_by_agent ON approval_agents(agent_id)")
        conn.execute("INSERT INTO schema_migrations(version,applied_at_utc) VALUES(4,?)", (now,))

    def _migration_005(self, conn, now):
        conn.execute("""CREATE TABLE metered_tariffs (
            version INTEGER PRIMARY KEY, model_id TEXT NOT NULL REFERENCES model_registry(model_id),
            rates TEXT NOT NULL CHECK(json_valid(rates)), multiplier TEXT NOT NULL
        ) STRICT""")
        conn.execute("CREATE INDEX metered_tariff_model ON metered_tariffs(model_id, version)")
        conn.execute("""CREATE TABLE approval_metering (
            approval_id TEXT PRIMARY KEY REFERENCES approvals(approval_id),
            tariff_version INTEGER NOT NULL REFERENCES metered_tariffs(version),
            estimated_usage TEXT NOT NULL CHECK(json_valid(estimated_usage))
        ) STRICT""")
        conn.execute("""CREATE TABLE metered_settlements (
            operation_id TEXT PRIMARY KEY REFERENCES financial_operations(operation_id),
            approval_id TEXT NOT NULL UNIQUE REFERENCES approval_metering(approval_id),
            actual_usage TEXT NOT NULL CHECK(json_valid(actual_usage)),
            calculated_kopecks INTEGER NOT NULL CHECK(calculated_kopecks >= 0),
            confirmed_kopecks INTEGER NOT NULL CHECK(confirmed_kopecks >= 0)
        ) STRICT""")
        for table in ("metered_tariffs", "approval_metering", "metered_settlements"):
            for action in ("UPDATE", "DELETE"):
                conn.execute(f"""CREATE TRIGGER {table}_no_{action.lower()}
                    BEFORE {action} ON {table}
                    BEGIN SELECT RAISE(ABORT, 'immutable metering record'); END""")
        conn.execute("""CREATE TABLE free_quota_models (
            model_id TEXT PRIMARY KEY REFERENCES model_registry(model_id),
            pool_id TEXT NOT NULL, pool_rules TEXT NOT NULL CHECK(json_valid(pool_rules)),
            model_rules TEXT NOT NULL CHECK(json_valid(model_rules))
        ) STRICT""")
        conn.execute("""CREATE TABLE free_quota_operations (
            operation_id TEXT PRIMARY KEY, model_id TEXT NOT NULL REFERENCES free_quota_models(model_id),
            reserved_tokens INTEGER NOT NULL CHECK(reserved_tokens >= 0),
            actual_tokens INTEGER CHECK(actual_tokens >= 0),
            created_at INTEGER NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('held','dispatched','uncertain','used','released'))
        ) STRICT""")
        conn.execute("CREATE INDEX free_quota_operations_model ON free_quota_operations(model_id, created_at)")
        conn.execute("INSERT INTO schema_migrations(version,applied_at_utc) VALUES(5,?)", (now,))

    def _migration_006(self, conn, now):
        conn.execute("""CREATE TABLE free_permits (
            permit_id TEXT PRIMARY KEY,
            operation_id TEXT NOT NULL UNIQUE REFERENCES free_quota_operations(operation_id),
            task_id TEXT NOT NULL REFERENCES tasks(task_id),
            agent_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL UNIQUE,
            model_id TEXT NOT NULL,
            provider_id TEXT NOT NULL,
            policy_hash TEXT NOT NULL,
            tariff_version TEXT NOT NULL,
            catalog_revision INTEGER NOT NULL,
            request_hash TEXT NOT NULL,
            expires INTEGER NOT NULL,
            prepared INTEGER NOT NULL DEFAULT 0 CHECK(prepared IN (0,1)),
            FOREIGN KEY (attempt_id,task_id) REFERENCES task_attempts(attempt_id,task_id),
            FOREIGN KEY (model_id,provider_id) REFERENCES model_registry(model_id,provider_id)
        ) STRICT""")
        conn.execute("INSERT INTO schema_migrations(version,applied_at_utc) VALUES(6,?)", (now,))

    def _migration_007(self, conn, now):
        # Preserve provider foreign keys while extending its original protocol constraint.
        conn.execute("""ALTER TABLE providers ADD COLUMN api_protocol TEXT CHECK(
            api_protocol IS NULL OR (api_protocol='openai_responses' AND protocol='openai_compatible')
        )""")
        conn.execute("""CREATE TABLE provider_cooldowns (
            provider_id TEXT PRIMARY KEY REFERENCES providers(provider_id),
            until_utc TEXT NOT NULL
        ) STRICT""")
        conn.execute("INSERT INTO schema_migrations(version,applied_at_utc) VALUES(7,?)", (now,))

    def _migration_008(self, conn, now):
        conn.execute("""CREATE TABLE routing_decisions (
            decision_id TEXT PRIMARY KEY, created_at_utc TEXT NOT NULL,
            task_id TEXT NOT NULL REFERENCES tasks(task_id), agent_id TEXT NOT NULL,
            details TEXT NOT NULL CHECK(json_valid(details) AND length(CAST(details AS BLOB))<=65536)
        ) STRICT""")
        conn.execute("CREATE INDEX routing_decisions_retention ON routing_decisions(created_at_utc, decision_id)")
        conn.execute("""CREATE TABLE routing_decision_links (
            decision_id TEXT PRIMARY KEY REFERENCES routing_decisions(decision_id) ON DELETE CASCADE,
            approval_id TEXT UNIQUE REFERENCES approvals(approval_id),
            operation_id TEXT UNIQUE,
            CHECK(approval_id IS NOT NULL OR operation_id IS NOT NULL)
        ) STRICT""")
        conn.execute("""CREATE TRIGGER routing_decisions_immutable BEFORE UPDATE ON routing_decisions
            BEGIN SELECT RAISE(ABORT, 'immutable routing decision'); END""")
        conn.execute("INSERT INTO schema_migrations(version,applied_at_utc) VALUES(8,?)", (now,))

    def _migration_009(self, conn, now):
        conn.execute("""CREATE TABLE model_quality_observations (
            attempt_id TEXT NOT NULL REFERENCES task_attempts(attempt_id),
            source TEXT NOT NULL CHECK(source IN ('synthetic','automatic','expert','user','owner')),
            model_id TEXT NOT NULL REFERENCES model_registry(model_id),
            model_version TEXT NOT NULL, category TEXT NOT NULL,
            metrics TEXT NOT NULL CHECK(json_valid(metrics)),
            created_at_utc TEXT NOT NULL,
            PRIMARY KEY(attempt_id,source)
        ) STRICT""")
        conn.execute("""CREATE INDEX model_quality_lookup ON model_quality_observations(
            model_id, model_version, category, source)""")
        conn.execute("""CREATE TRIGGER model_quality_immutable BEFORE UPDATE ON model_quality_observations
            BEGIN SELECT RAISE(ABORT,'immutable quality observation'); END""")
        conn.execute("INSERT INTO schema_migrations(version,applied_at_utc) VALUES(9,?)", (now,))

    def _migration_001(
        self,
        conn: sqlite3.Connection,
        daily_limit_kopecks: int,
        now_utc_iso: str,
        moscow_date: str,
    ) -> None:
        """Создать все 16 таблиц и индексы (миграция 1)."""
        statements = [
            """
            CREATE TABLE max_recorded_financial_date (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                max_financial_date_msk TEXT NOT NULL,
                max_recorded_utc TEXT NOT NULL
            ) STRICT
            """,
            """
            CREATE TABLE providers (
                provider_id TEXT PRIMARY KEY NOT NULL,
                name TEXT NOT NULL,
                protocol TEXT NOT NULL
                    CHECK (protocol IN (
                        'builtin', 'openai_compatible',
                        'anthropic_messages', 'google_gemini', 'ollama'
                    )),
                base_url TEXT,
                is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                priority INTEGER NOT NULL DEFAULT 0,
                daily_limit_kopecks INTEGER NOT NULL DEFAULT 0
                    CHECK (daily_limit_kopecks >= 0),
                individual_limit_kopecks INTEGER NOT NULL DEFAULT 0
                    CHECK (individual_limit_kopecks >= 0),
                backup_provider_id TEXT,
                verified INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0, 1)),
                created_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (backup_provider_id)
                    REFERENCES providers(provider_id) ON DELETE RESTRICT
            ) STRICT
            """,
            """
            CREATE TABLE model_registry (
                model_id TEXT PRIMARY KEY NOT NULL,
                provider_id TEXT NOT NULL,
                name TEXT NOT NULL,
                complexity_level TEXT NOT NULL
                    CHECK (complexity_level IN ('L1', 'L2', 'L3', 'L4', 'L5')),
                cost_per_unit_kopecks INTEGER,
                cost_is_known INTEGER NOT NULL DEFAULT 0
                    CHECK (cost_is_known IN (0, 1)),
                context_window_tokens INTEGER NOT NULL DEFAULT 0
                    CHECK (context_window_tokens >= 0),
                verified INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0, 1)),
                created_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (provider_id)
                    REFERENCES providers(provider_id) ON DELETE RESTRICT,
                UNIQUE (model_id, provider_id),
                CHECK (
                    (cost_is_known = 1 AND cost_per_unit_kopecks IS NOT NULL
                        AND cost_per_unit_kopecks >= 0)
                    OR (cost_is_known = 0 AND cost_per_unit_kopecks IS NULL)
                )
            ) STRICT
            """,
            """
            CREATE TABLE provider_api_keys (
                provider_id TEXT PRIMARY KEY NOT NULL,
                encrypted_key_reference TEXT NOT NULL,
                created_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (provider_id)
                    REFERENCES providers(provider_id) ON DELETE RESTRICT
            ) STRICT
            """,
            """
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY NOT NULL,
                user_query_hash TEXT NOT NULL,
                user_query_masked TEXT,
                complexity_level TEXT
                    CHECK (complexity_level IN ('L1', 'L2', 'L3', 'L4', 'L5')),
                recommended_model_id TEXT,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN (
                        'pending', 'in_progress', 'completed',
                        'blocked', 'escalated'
                    )),
                created_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                financial_date_msk TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (recommended_model_id)
                    REFERENCES model_registry(model_id) ON DELETE RESTRICT
            ) STRICT
            """,
            """
            CREATE TABLE task_attempts (
                attempt_id TEXT PRIMARY KEY NOT NULL,
                task_id TEXT NOT NULL,
                model_id TEXT,
                provider_id TEXT,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'success', 'failed', 'blocked')),
                started_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                finished_at_utc TEXT,
                FOREIGN KEY (task_id)
                    REFERENCES tasks(task_id) ON DELETE RESTRICT,
                FOREIGN KEY (model_id)
                    REFERENCES model_registry(model_id) ON DELETE RESTRICT,
                FOREIGN KEY (provider_id)
                    REFERENCES providers(provider_id) ON DELETE RESTRICT,
                FOREIGN KEY (model_id, provider_id)
                    REFERENCES model_registry(model_id, provider_id) ON DELETE RESTRICT,
                UNIQUE (attempt_id, task_id),
                CHECK (
                    (model_id IS NULL AND provider_id IS NULL)
                    OR (model_id IS NOT NULL AND provider_id IS NOT NULL)
                )
            ) STRICT
            """,
            """
            CREATE TABLE task_errors (
                error_id TEXT PRIMARY KEY NOT NULL,
                task_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                error_type TEXT NOT NULL CHECK (error_type IN (
                    'tool_error', 'mcp_argument_error',
                    'terminal_command_error', 'context_exceeded',
                    'no_progress', 'duplicate_call', 'repeated_error',
                    'response_loop'
                )),
                message_hash TEXT NOT NULL,
                created_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (task_id)
                    REFERENCES tasks(task_id) ON DELETE RESTRICT,
                FOREIGN KEY (attempt_id, task_id)
                    REFERENCES task_attempts(attempt_id, task_id) ON DELETE RESTRICT
            ) STRICT
            """,
            """
            CREATE TABLE approvals (
                approval_id TEXT PRIMARY KEY NOT NULL,
                task_id TEXT NOT NULL,
                request_content_hash TEXT NOT NULL,
                provider_id TEXT NOT NULL,
                model_id TEXT NOT NULL,
                max_cost_kopecks INTEGER NOT NULL
                    CHECK (max_cost_kopecks > 0),
                expires_at_utc TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN (
                        'pending', 'approved', 'rejected',
                        'expired', 'used'
                    )),
                created_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                used_at_utc TEXT,
                FOREIGN KEY (task_id)
                    REFERENCES tasks(task_id) ON DELETE RESTRICT,
                FOREIGN KEY (provider_id)
                    REFERENCES providers(provider_id) ON DELETE RESTRICT,
                FOREIGN KEY (model_id)
                    REFERENCES model_registry(model_id) ON DELETE RESTRICT,
                FOREIGN KEY (model_id, provider_id)
                    REFERENCES model_registry(model_id, provider_id) ON DELETE RESTRICT,
                UNIQUE (approval_id, task_id),
                UNIQUE (approval_id, task_id, max_cost_kopecks),
                UNIQUE (approval_id, task_id, provider_id, model_id, max_cost_kopecks, request_content_hash)
            ) STRICT
            """,
            """
            CREATE TABLE financial_operations (
                operation_id TEXT PRIMARY KEY NOT NULL,
                operation_type TEXT NOT NULL CHECK (operation_type IN (
                    'reserve', 'settle', 'release',
                    'mark_uncertain', 'reconcile', 'refund'
                )),
                parameters_fingerprint TEXT NOT NULL,
                reservation_id TEXT,
                request_id TEXT,
                result_code TEXT NOT NULL CHECK (result_code IN (
                    'success', 'rejected', 'error', 'uncertain'
                )),
                result_json TEXT NOT NULL CHECK (
                    json_valid(result_json)
                    AND json_type(result_json) IN ('object', 'array')
                ),
                created_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                financial_date_msk TEXT NOT NULL,
                FOREIGN KEY (reservation_id)
                    REFERENCES reservations(reservation_id) ON DELETE RESTRICT,
                FOREIGN KEY (request_id)
                    REFERENCES provider_requests(request_id) ON DELETE RESTRICT
            ) STRICT
            """,
            """
            CREATE TABLE reservations (
                reservation_id TEXT PRIMARY KEY NOT NULL,
                task_id TEXT NOT NULL,
                approval_id TEXT,
                operation_id TEXT NOT NULL UNIQUE,
                parameters_fingerprint TEXT NOT NULL,
                amount_kopecks INTEGER NOT NULL
                    CHECK (amount_kopecks > 0),
                status TEXT NOT NULL DEFAULT 'reserved'
                    CHECK (status IN ('reserved', 'settled', 'released', 'uncertain')),
                financial_date_msk TEXT NOT NULL,
                created_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                settled_at_utc TEXT,
                released_at_utc TEXT,
                FOREIGN KEY (task_id)
                    REFERENCES tasks(task_id) ON DELETE RESTRICT,
                FOREIGN KEY (approval_id)
                    REFERENCES approvals(approval_id) ON DELETE RESTRICT,
                FOREIGN KEY (approval_id, task_id, amount_kopecks)
                    REFERENCES approvals(approval_id, task_id, max_cost_kopecks) ON DELETE RESTRICT,
                FOREIGN KEY (operation_id)
                    REFERENCES financial_operations(operation_id) ON DELETE RESTRICT,
                UNIQUE (approval_id),
                UNIQUE (reservation_id, task_id),
                UNIQUE (reservation_id, task_id, approval_id, amount_kopecks)
            ) STRICT
            """,
            """
            CREATE TABLE provider_requests (
                request_id TEXT PRIMARY KEY NOT NULL,
                task_id TEXT NOT NULL,
                reservation_id TEXT NOT NULL UNIQUE,
                approval_id TEXT NOT NULL UNIQUE,
                request_content_hash TEXT NOT NULL,
                provider_id TEXT NOT NULL,
                model_id TEXT NOT NULL,
                max_cost_kopecks INTEGER NOT NULL
                    CHECK (max_cost_kopecks > 0),
                actual_cost_kopecks INTEGER CHECK (actual_cost_kopecks >= 0),
                cost_is_known INTEGER NOT NULL DEFAULT 0
                    CHECK (cost_is_known IN (0, 1)),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN (
                        'pending', 'completed', 'failed',
                        'uncertain', 'reconciled'
                    )),
                created_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                finished_at_utc TEXT,
                FOREIGN KEY (task_id)
                    REFERENCES tasks(task_id) ON DELETE RESTRICT,
                FOREIGN KEY (reservation_id, task_id, approval_id, max_cost_kopecks)
                    REFERENCES reservations(
                        reservation_id, task_id, approval_id, amount_kopecks
                    ) ON DELETE RESTRICT,
                FOREIGN KEY (approval_id, task_id, provider_id, model_id, max_cost_kopecks, request_content_hash)
                    REFERENCES approvals(
                        approval_id, task_id, provider_id, model_id, max_cost_kopecks, request_content_hash
                    ) ON DELETE RESTRICT,
                FOREIGN KEY (model_id, provider_id)
                    REFERENCES model_registry(model_id, provider_id) ON DELETE RESTRICT,
                CHECK (
                    (cost_is_known = 1 AND actual_cost_kopecks IS NOT NULL
                        AND actual_cost_kopecks >= 0)
                    OR (cost_is_known = 0 AND actual_cost_kopecks IS NULL)
                )
            ) STRICT
            """,
            """
            CREATE TABLE financial_transactions (
                transaction_id TEXT PRIMARY KEY NOT NULL,
                operation_id TEXT NOT NULL,
                parameters_fingerprint TEXT NOT NULL,
                request_id TEXT,
                reservation_id TEXT,
                amount_kopecks INTEGER NOT NULL,
                type TEXT NOT NULL CHECK (type IN (
                    'reservation', 'charge', 'release', 'refund'
                )),
                financial_date_msk TEXT NOT NULL,
                created_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (operation_id)
                    REFERENCES financial_operations(operation_id) ON DELETE RESTRICT,
                FOREIGN KEY (request_id)
                    REFERENCES provider_requests(request_id) ON DELETE RESTRICT,
                FOREIGN KEY (reservation_id)
                    REFERENCES reservations(reservation_id) ON DELETE RESTRICT,
                CHECK (
                    (type = 'reservation' AND amount_kopecks > 0)
                    OR (type = 'charge' AND amount_kopecks >= 0)
                    OR (type = 'release' AND amount_kopecks < 0)
                    OR (type = 'refund' AND amount_kopecks < 0)
                )
            ) STRICT
            """,
            """
            CREATE TABLE daily_budget (
                financial_date_msk TEXT PRIMARY KEY NOT NULL,
                limit_kopecks INTEGER NOT NULL CHECK (limit_kopecks >= 0),
                updated_at_utc TEXT NOT NULL DEFAULT (datetime('now'))
            ) STRICT
            """,
            """
            CREATE TABLE audit_events (
                event_id TEXT PRIMARY KEY NOT NULL,
                operation_id TEXT,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                task_id TEXT,
                request_id TEXT,
                reservation_id TEXT,
                amount_kopecks INTEGER,
                operation_type TEXT,
                result TEXT NOT NULL CHECK (result IN (
                    'success', 'rejected', 'error', 'uncertain'
                )),
                rejection_reason TEXT,
                financial_date_msk TEXT NOT NULL,
                created_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (operation_id)
                    REFERENCES financial_operations(operation_id) ON DELETE RESTRICT,
                FOREIGN KEY (task_id)
                    REFERENCES tasks(task_id) ON DELETE RESTRICT,
                FOREIGN KEY (request_id)
                    REFERENCES provider_requests(request_id) ON DELETE RESTRICT,
                FOREIGN KEY (reservation_id)
                    REFERENCES reservations(reservation_id) ON DELETE RESTRICT
            ) STRICT
            """,
            """
            CREATE TABLE financial_lock (
                lock_id TEXT PRIMARY KEY NOT NULL,
                reason TEXT NOT NULL,
                triggered_at_utc TEXT NOT NULL,
                financial_date_msk TEXT NOT NULL,
                operation_id TEXT,
                reservation_id TEXT,
                request_id TEXT,
                is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                created_at_utc TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (operation_id)
                    REFERENCES financial_operations(operation_id) ON DELETE RESTRICT,
                FOREIGN KEY (reservation_id)
                    REFERENCES reservations(reservation_id) ON DELETE RESTRICT,
                FOREIGN KEY (request_id)
                    REFERENCES provider_requests(request_id) ON DELETE RESTRICT
            ) STRICT
            """,
        ]

        for stmt in statements:
            conn.execute(stmt)

        index_statements = [
            "CREATE INDEX IF NOT EXISTS idx_reservations_task ON reservations(task_id)",
            "CREATE INDEX IF NOT EXISTS idx_reservations_status ON reservations(status)",
            "CREATE INDEX IF NOT EXISTS idx_reservations_financial_date "
            "ON reservations(financial_date_msk)",
            "CREATE INDEX IF NOT EXISTS idx_provider_requests_task "
            "ON provider_requests(task_id)",
            "CREATE INDEX IF NOT EXISTS idx_financial_transactions_operation "
            "ON financial_transactions(operation_id)",
            "CREATE INDEX IF NOT EXISTS idx_financial_transactions_request "
            "ON financial_transactions(request_id)",
            "CREATE INDEX IF NOT EXISTS idx_financial_transactions_reservation "
            "ON financial_transactions(reservation_id)",
            "CREATE INDEX IF NOT EXISTS idx_financial_transactions_date "
            "ON financial_transactions(financial_date_msk)",
            "CREATE INDEX IF NOT EXISTS idx_financial_operations_fingerprint "
            "ON financial_operations(parameters_fingerprint)",
            "CREATE INDEX IF NOT EXISTS idx_audit_events_entity "
            "ON audit_events(entity_type, entity_id)",
            "CREATE INDEX IF NOT EXISTS idx_audit_events_date "
            "ON audit_events(financial_date_msk)",
            "CREATE INDEX IF NOT EXISTS idx_task_errors_task "
            "ON task_errors(task_id)",
            "CREATE INDEX IF NOT EXISTS idx_task_attempts_task "
            "ON task_attempts(task_id)",
        ]
        for stmt in index_statements:
            conn.execute(stmt)

        conn.execute(
            """
            INSERT INTO daily_budget (financial_date_msk, limit_kopecks)
            VALUES (?, ?)
            """,
            (moscow_date, daily_limit_kopecks),
        )

        conn.execute(
            """
            INSERT INTO max_recorded_financial_date
                (id, max_financial_date_msk, max_recorded_utc)
            VALUES (1, ?, ?)
            """,
            (moscow_date, now_utc_iso),
        )

    def get_schema_version(self) -> int:
        """Вернуть текущую версию схемы.

        Использует отдельное соединение, не рекурсивно.
        """
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT MAX(version) FROM schema_migrations"
            ).fetchone()
            return int(row[0]) if row and row[0] is not None else 0
        finally:
            conn.close()

    def check_integrity(self) -> bool:
        """Проверить целостность базы данных.

        Выполняет PRAGMA integrity_check и PRAGMA foreign_key_check.
        Возвращает False при любом нарушении, включая ошибки подключения.
        """
        try:
            conn = self.connect()
        except DatabaseError:
            return False
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            if row is None or row[0] != "ok":
                return False

            fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_violations:
                return False

            return True
        except sqlite3.DatabaseError:
            return False
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Транзакционный контекст с rollback при исключении."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


