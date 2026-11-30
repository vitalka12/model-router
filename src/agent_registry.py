"""Local agent presence registry.

Agents register themselves; the panel reads the registry. No network scanning,
no secrets and no execution authority. Stale heartbeats become offline.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import json
import re
import sqlite3
import time

REGISTRY_DB = "model-router-agents.sqlite3"
ROLES = frozenset({
    "router", "owner", "controller", "executor", "model",
    "cline", "claude", "codex", "agent", "panel",
})
KINDS = frozenset({"mcp", "ide", "cli", "panel", "provider", "agent"})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_CAP = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
MAX_CAPABILITIES = 32
MAX_TTL = 86400


class RegistryError(ValueError):
    pass


def _identifier(value, name):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise RegistryError("invalid " + name)
    return value


def _capabilities(values):
    if isinstance(values, (str, bytes)) or not isinstance(values, (tuple, list)):
        raise RegistryError("invalid capabilities")
    values = tuple(sorted(set(values)))
    if len(values) > MAX_CAPABILITIES or any(
        not isinstance(value, str) or not _CAP.fullmatch(value) for value in values
    ):
        raise RegistryError("invalid capabilities")
    return values


class AgentRegistry:
    def __init__(self, directory, clock=None):
        self.directory = Path(directory)
        self.path = self.directory / REGISTRY_DB
        self._clock = clock if callable(clock) else lambda: int(time.time())

    def initialize(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS agents (
                    agent_id TEXT PRIMARY KEY NOT NULL,
                    role TEXT NOT NULL CHECK(role IN
                        ('router','owner','controller','executor','model',
                         'cline','claude','codex','agent','panel')),
                    kind TEXT NOT NULL CHECK(kind IN
                        ('mcp','ide','cli','panel','provider','agent')),
                    pid INTEGER CHECK(pid IS NULL OR pid > 0),
                    transport TEXT NOT NULL,
                    db_path TEXT,
                    capabilities TEXT NOT NULL CHECK(json_valid(capabilities)),
                    registered_at INTEGER NOT NULL CHECK(registered_at >= 0),
                    heartbeat_at INTEGER NOT NULL CHECK(heartbeat_at >= 0),
                    ttl_seconds INTEGER NOT NULL CHECK(ttl_seconds BETWEEN 5 AND 86400)
                ) STRICT"""
            )

    def _connect(self):
        if not self.path.is_file():
            raise RegistryError("agent registry not initialized")
        return sqlite3.connect(self.path)

    def register(self, agent_id, role, kind, *, capabilities=(), pid=None,
                 transport="stdio", db_path=None, ttl_seconds=300):
        agent_id = _identifier(agent_id, "agent id")
        if role not in ROLES or kind not in KINDS:
            raise RegistryError("invalid agent role or kind")
        capabilities = _capabilities(capabilities)
        if pid is not None and (type(pid) is not int or pid <= 0):
            raise RegistryError("invalid pid")
        if not isinstance(transport, str) or not transport or len(transport) > 32:
            raise RegistryError("invalid transport")
        if db_path is not None and (not isinstance(db_path, str) or len(db_path) > 1024):
            raise RegistryError("invalid db path")
        if type(ttl_seconds) is not int or not 5 <= ttl_seconds <= MAX_TTL:
            raise RegistryError("invalid ttl")
        now = self._clock()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """INSERT INTO agents(agent_id, role, kind, pid, transport, db_path,
                       capabilities, registered_at, heartbeat_at, ttl_seconds)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(agent_id) DO UPDATE SET
                     role=excluded.role, kind=excluded.kind, pid=excluded.pid,
                     transport=excluded.transport, db_path=excluded.db_path,
                     capabilities=excluded.capabilities,
                     heartbeat_at=excluded.heartbeat_at, ttl_seconds=excluded.ttl_seconds""",
                (agent_id, role, kind, pid, transport, db_path,
                 json.dumps(list(capabilities)), now, now, ttl_seconds),
            )
        return self.get(agent_id)

    def heartbeat(self, agent_id, *, ttl_seconds=None):
        agent_id = _identifier(agent_id, "agent id")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if ttl_seconds is None:
                updated = connection.execute(
                    "UPDATE agents SET heartbeat_at=? WHERE agent_id=?",
                    (self._clock(), agent_id),
                ).rowcount
            else:
                if type(ttl_seconds) is not int or not 5 <= ttl_seconds <= MAX_TTL:
                    raise RegistryError("invalid ttl")
                updated = connection.execute(
                    "UPDATE agents SET heartbeat_at=?, ttl_seconds=? WHERE agent_id=?",
                    (self._clock(), ttl_seconds, agent_id),
                ).rowcount
            if updated != 1:
                raise RegistryError("agent not found")
        return self.get(agent_id)

    def unregister(self, agent_id):
        agent_id = _identifier(agent_id, "agent id")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            return bool(connection.execute(
                "DELETE FROM agents WHERE agent_id=?", (agent_id,),
            ).rowcount)

    def _row(self, row, now):
        capabilities = tuple(json.loads(row["capabilities"]))
        online = row["heartbeat_at"] + row["ttl_seconds"] >= now
        return {
            "agent_id": row["agent_id"], "role": row["role"], "kind": row["kind"],
            "pid": row["pid"], "transport": row["transport"], "db_path": row["db_path"],
            "capabilities": capabilities, "online": online,
            "age_seconds": max(0, now - row["heartbeat_at"]),
            "ttl_seconds": row["ttl_seconds"],
        }

    def get(self, agent_id):
        agent_id = _identifier(agent_id, "agent id")
        now = self._clock()
        with closing(self._connect()) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT * FROM agents WHERE agent_id=?", (agent_id,),
            ).fetchone()
        if row is None:
            raise RegistryError("agent not found")
        return self._row(row, now)

    def list_agents(self):
        now = self._clock()
        with closing(self._connect()) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute("SELECT * FROM agents ORDER BY agent_id").fetchall()
        agents = [self._row(row, now) for row in rows]
        return sorted(agents, key=lambda agent: (not agent["online"], agent["agent_id"]))

    def summary(self):
        agents = self.list_agents()
        online = sum(1 for agent in agents if agent["online"])
        return {"total": len(agents), "online": online, "offline": len(agents) - online}
