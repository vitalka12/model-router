"""Durable control and heartbeat state for the background Agent Executor.

The state database is independent of the working router database. It stores
only control flags, a heartbeat and counters; no secrets or task text.
"""

from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import time

DB_NAME = "model-router-runner.sqlite3"

STATUSES = frozenset({"stopped", "starting", "running", "blocked",
                      "stopping", "error"})
DESIRED = frozenset({"run", "stop", "restart", "stopped"})


class RunnerStateError(ValueError):
    pass


class RunnerLock:
    """One OS-level exclusive lock per runner directory."""

    def __init__(self, path):
        self.path = Path(path)
        self.handle = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            handle.seek(0)
            if handle.read(1) == b"":
                handle.seek(0)
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self.handle = handle
        return True

    def release(self):
        if self.handle is None:
            return
        try:
            self.handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self.handle.close()
            self.handle = None

    def __enter__(self):
        if not self.acquire():
            raise RunnerStateError("executor already running")
        return self

    def __exit__(self, *_exc):
        self.release()


class RunnerState:
    def __init__(self, directory, *, clock=None):
        self.directory = Path(directory)
        self.path = self.directory / DB_NAME
        self.lock_path = self.directory / "executor.lock"
        self._clock = clock if callable(clock) else lambda: int(time.time())

    def initialize(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("""CREATE TABLE IF NOT EXISTS control(
                id INTEGER PRIMARY KEY CHECK(id=1), desired TEXT NOT NULL,
                project_id TEXT NOT NULL, auto_recover INTEGER NOT NULL,
                mode TEXT NOT NULL DEFAULT 'synthetic',
                updated_at INTEGER NOT NULL) STRICT""")
            control_columns = {row[1] for row in c.execute("PRAGMA table_info(control)")}
            if "mode" not in control_columns:
                c.execute("ALTER TABLE control ADD COLUMN mode TEXT NOT NULL DEFAULT 'synthetic'")
            c.execute("""CREATE TABLE IF NOT EXISTS status(
                id INTEGER PRIMARY KEY CHECK(id=1), pid INTEGER,
                status TEXT NOT NULL, started_at INTEGER, heartbeat_at INTEGER,
                last_error TEXT, backend TEXT, project_id TEXT,
                active_tasks INTEGER NOT NULL DEFAULT 0,
                queued_tasks INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL) STRICT""")
            c.execute("INSERT OR IGNORE INTO control(id,desired,project_id,auto_recover,updated_at) "
                      "VALUES(1,'stopped','cliner24',1,?)", (self._clock(),))
            c.execute("INSERT OR IGNORE INTO status(id,pid,status,updated_at) "
                      "VALUES(1,NULL,'stopped',?)", (self._clock(),))
        return self

    def _db(self):
        if not self.path.is_file():
            raise RunnerStateError("runner state not initialized")
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        return c

    def read(self):
        with closing(self._db()) as c:
            control = dict(c.execute("SELECT * FROM control WHERE id=1").fetchone())
            status = dict(c.execute("SELECT * FROM status WHERE id=1").fetchone())
        return {"control": control, "status": status}

    def control(self):
        return self.read()["control"]

    def request_run(self, project_id, auto_recover=None, mode="synthetic"):
        if mode not in {"synthetic", "real"}:
            raise RunnerStateError("invalid executor mode")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            current = c.execute("SELECT auto_recover FROM control WHERE id=1").fetchone()[0]
            value = current if auto_recover is None else int(bool(auto_recover))
            c.execute("UPDATE control SET desired='run',project_id=?,auto_recover=?,mode=?,"
                      "updated_at=? WHERE id=1",
                      (project_id, value, mode, self._clock()))
        return self.control()

    def request_stop(self, *, restart=False):
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("UPDATE control SET desired=?,updated_at=? WHERE id=1",
                      ("restart" if restart else "stop", self._clock()))
        return self.control()

    def set_auto_recover(self, enabled):
        if type(enabled) is not bool:
            raise RunnerStateError("invalid auto recovery flag")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("UPDATE control SET auto_recover=?,updated_at=? WHERE id=1",
                      (int(enabled), self._clock()))
        return self.control()

    def mark_starting(self, project_id):
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("""UPDATE status SET status='starting',pid=NULL,project_id=?,
                started_at=NULL,heartbeat_at=NULL,last_error=NULL,updated_at=? WHERE id=1""",
                      (project_id, self._clock()))

    def mark_error(self, message):
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            now = self._clock()
            c.execute("""UPDATE status SET status='error',last_error=?,heartbeat_at=?,
                updated_at=? WHERE id=1""", (str(message)[:1000], now, now))

    def daemon_started(self, pid, project_id, backend):
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            now = self._clock()
            c.execute("""UPDATE status SET pid=?,status='running',started_at=?,heartbeat_at=?,
                last_error=NULL,backend=?,project_id=?,active_tasks=0,queued_tasks=0,
                updated_at=? WHERE id=1""",
                      (pid, now, now, backend, project_id, now))

    def heartbeat(self, pid, *, status="running", active_tasks=0, queued_tasks=0,
                  last_error=None):
        if status not in STATUSES:
            raise RunnerStateError("invalid status")
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT pid FROM status WHERE id=1").fetchone()
            if row is None or row[0] != pid:
                raise RunnerStateError("heartbeat from a non-owner process")
            now = self._clock()
            if last_error is None:
                c.execute("""UPDATE status SET status=?,heartbeat_at=?,active_tasks=?,
                    queued_tasks=?,updated_at=? WHERE id=1""",
                          (status, now, active_tasks, queued_tasks, now))
            else:
                c.execute("""UPDATE status SET status=?,heartbeat_at=?,active_tasks=?,
                    queued_tasks=?,last_error=?,updated_at=? WHERE id=1""",
                          (status, now, active_tasks, queued_tasks,
                           str(last_error)[:1000], now))

    def stopped(self, pid, *, error=None):
        with closing(self._db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            now = self._clock()
            if error is None:
                c.execute("""UPDATE status SET status='stopped',heartbeat_at=?,updated_at=?,
                    active_tasks=0,queued_tasks=0 WHERE id=1 AND pid=?""",
                          (now, now, pid))
            else:
                c.execute("""UPDATE status SET status='error',heartbeat_at=?,updated_at=?,
                    last_error=?,active_tasks=0,queued_tasks=0 WHERE id=1 AND pid=?""",
                          (now, now, str(error)[:1000], pid))
