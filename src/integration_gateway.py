"""Authenticated boundary for external projects, sites and agents.

Each project has its own DPAPI-protected service secret, scopes, tool list and
memory namespace. Requests are HMAC-signed, time-bounded and replay-protected.
The gateway never stores plaintext secrets and never executes models itself.
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

from src.secret_store import _dpapi, _file_open, _file_seal

DB_NAME = "model-router-integration.sqlite3"
_REF = re.compile(r"[0-9a-f]{32}")
_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_NONCE = re.compile(r"[0-9a-f]{32}")
_HASH = re.compile(r"[0-9a-f]{64}")
_IS_WINDOWS = os.name == "nt"
SCOPES = frozenset({
    "status.read", "catalog.read", "route.estimate", "task.create",
    "task.read", "task.claim", "task.result", "task.delegate",
    "employee.manage", "memory.read", "analytics.read", "tool.call",
    "tool.claim", "tool.result",
})


class GatewayError(ValueError):
    pass


class GatewayDenied(PermissionError):
    pass


def _identifier(value, name):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise GatewayError("invalid " + name)
    return value


def sign(secret, *, project_id, method, path, timestamp, nonce, body_sha256):
    message = "\n".join((project_id, method, path, str(timestamp), nonce, body_sha256))
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


class IntegrationGateway:
    def __init__(self, directory, clock=None):
        self.directory = Path(directory)
        self.path = self.directory / DB_NAME
        self.vault = self.directory / "integration-vault"
        self._clock = clock if callable(clock) else lambda: int(time.time())

    def initialize(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS projects (
                    project_id TEXT PRIMARY KEY NOT NULL,
                    name TEXT NOT NULL,
                    secret_reference TEXT NOT NULL,
                    active INTEGER NOT NULL CHECK(active IN (0,1)),
                    scopes TEXT NOT NULL CHECK(json_valid(scopes)),
                    budget_kopecks INTEGER NOT NULL CHECK(budget_kopecks >= 0),
                    memory_scope TEXT NOT NULL,
                    tools TEXT NOT NULL CHECK(json_valid(tools)),
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                ) STRICT"""
            )
            existing = {row[1] for row in connection.execute("PRAGMA table_info(projects)")}
            for column in ("models_json", "agents_json"):
                if column not in existing:
                    connection.execute(
                        f"ALTER TABLE projects ADD COLUMN {column} TEXT NOT NULL DEFAULT '[]'"
                    )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS project_usage (
                    project_id TEXT PRIMARY KEY NOT NULL,
                    spent_kopecks INTEGER NOT NULL CHECK(spent_kopecks >= 0)
                ) STRICT"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS nonces (
                    project_id TEXT NOT NULL,
                    nonce TEXT NOT NULL,
                    seen_at INTEGER NOT NULL,
                    PRIMARY KEY(project_id, nonce)
                ) STRICT"""
            )

    def _connect(self):
        if not self.path.is_file():
            raise GatewayError("integration gateway not initialized")
        return sqlite3.connect(self.path)

    def _secret_path(self, reference):
        if not isinstance(reference, str) or not _REF.fullmatch(reference):
            raise GatewayError("invalid secret reference")
        suffix = ".dpapi" if _IS_WINDOWS else ".vault"
        return self.vault / (reference + suffix)

    @staticmethod
    def _protect(data, entropy, directory):
        if _IS_WINDOWS:
            return _dpapi(data, entropy)
        return _file_seal(data, entropy, directory)

    @staticmethod
    def _unprotect(data, entropy, directory):
        if _IS_WINDOWS:
            return _dpapi(data, entropy, True)
        return _file_open(data, entropy, directory)

    def register(self, project_id, name, secret, *, scopes=(), budget_kopecks=0,
                 memory_scope="", tools=(), models=(), agents=()):
        project_id = _identifier(project_id, "project id")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 128:
            raise GatewayError("invalid project name")
        if not isinstance(secret, str) or not 32 <= len(secret) <= 512 or any(
            ord(character) < 33 or ord(character) == 127 for character in secret
        ):
            raise GatewayError("invalid service secret")
        if isinstance(scopes, (str, bytes)) or not isinstance(scopes, (tuple, list)):
            raise GatewayError("invalid scopes")
        scopes = tuple(sorted(set(scopes)))
        if any(scope not in SCOPES for scope in scopes):
            raise GatewayError("unsupported scope")
        if type(budget_kopecks) is not int or not 0 <= budget_kopecks <= 2**63 - 1:
            raise GatewayError("invalid budget")
        if not isinstance(memory_scope, str) or len(memory_scope) > 128 or any(
            character not in "abcdefghijklmnopqrstuvwxyz0123456789-_:" for character in memory_scope
        ):
            raise GatewayError("invalid memory scope")
        if isinstance(tools, (str, bytes)) or not isinstance(tools, (tuple, list)) or len(tools) > 128:
            raise GatewayError("invalid tools")
        tools = tuple(sorted(set(tools)))
        if any(not isinstance(tool, str) or not _ID.fullmatch(tool) for tool in tools):
            raise GatewayError("invalid tool id")
        for values, label in ((models, "model"), (agents, "agent")):
            if isinstance(values, (str, bytes)) or not isinstance(values, (tuple, list)) or len(values) > 128:
                raise GatewayError("invalid " + label + " list")
            if any(not isinstance(value, str) or not _ID.fullmatch(value) for value in values):
                raise GatewayError("invalid " + label + " id")
        models, agents = tuple(sorted(set(models))), tuple(sorted(set(agents)))

        reference = uuid4().hex
        self.vault.mkdir(parents=True, exist_ok=True)
        entropy = ("MODEL-ROUTER/integration/v1/" + project_id + "/" + reference).encode()
        encrypted = self._protect(secret.encode("utf-8"), entropy, self.vault)
        path = self._secret_path(reference)
        with path.open("xb") as stream:
            stream.write(encrypted)
            stream.flush()
        if os.name != "nt":
            os.chmod(path, 0o600)
        now = self._clock()
        self.initialize()
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            old = connection.execute(
                "SELECT secret_reference FROM projects WHERE project_id=?", (project_id,)
            ).fetchone()
            connection.execute(
                """INSERT INTO projects(project_id,name,secret_reference,active,scopes,
                       budget_kopecks,memory_scope,tools,models_json,agents_json,created_at,updated_at)
                   VALUES (?,?,?,1,?,?,?,?,?,?,?,?)
                   ON CONFLICT(project_id) DO UPDATE SET
                     name=excluded.name, secret_reference=excluded.secret_reference,
                     active=1, scopes=excluded.scopes, budget_kopecks=excluded.budget_kopecks,
                     memory_scope=excluded.memory_scope, tools=excluded.tools,
                     models_json=excluded.models_json, agents_json=excluded.agents_json,
                     updated_at=excluded.updated_at""",
                (project_id, name.strip(), reference, json.dumps(list(scopes)),
                 budget_kopecks, memory_scope, json.dumps(list(tools)),
                 json.dumps(list(models)), json.dumps(list(agents)), now, now),
            )
        if old and old[0] != reference:
            try:
                self._secret_path(old[0]).unlink(missing_ok=True)
            except OSError:
                pass
        return {"project_id": project_id, "registered": True, "secret_reference": reference}

    def _project(self, connection, project_id):
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT * FROM projects WHERE project_id=?", (project_id,)
        ).fetchone()
        if row is None:
            raise GatewayDenied("project not found")
        if not row["active"]:
            raise GatewayDenied("project revoked")
        return row

    def _secret(self, row):
        path = self._secret_path(row["secret_reference"])
        if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 65536:
            raise GatewayDenied("service secret unavailable")
        entropy = ("MODEL-ROUTER/integration/v1/" + row["project_id"] + "/" + row["secret_reference"]).encode()
        try:
            return self._unprotect(path.read_bytes(), entropy,
                                   self.vault).decode("utf-8")
        except Exception:
            raise GatewayDenied("service secret unavailable") from None

    def authorize(self, project_id, *, method, path, timestamp, nonce, body_sha256,
                  signature, required_scope=None, max_requests=None,
                  window_seconds=60):
        project_id = _identifier(project_id, "project id")
        if method not in {"GET", "POST"} or not isinstance(path, str) or not re.fullmatch(
            r"/v1/[A-Za-z0-9_./-]{1,200}", path
        ):
            raise GatewayError("invalid request target")
        if type(timestamp) is not int or not _NONCE.fullmatch(nonce or ""):
            raise GatewayError("invalid timestamp or nonce")
        if not _HASH.fullmatch(body_sha256 or "") or not _HASH.fullmatch(signature or ""):
            raise GatewayError("invalid digest or signature")
        now = self._clock()
        if abs(now - timestamp) > 60:
            raise GatewayDenied("timestamp outside window")
        if max_requests is not None and (
            type(max_requests) is not int or not 1 <= max_requests <= 100000
            or type(window_seconds) is not int or not 1 <= window_seconds <= 3600
        ):
            raise GatewayError("invalid rate limit")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._project(connection, project_id)
            secret = self._secret(row)
            expected = sign(secret, project_id=project_id, method=method, path=path,
                            timestamp=timestamp, nonce=nonce, body_sha256=body_sha256)
            if not hmac.compare_digest(expected, signature):
                raise GatewayDenied("invalid signature")
            if max_requests is not None:
                recent = connection.execute(
                    "SELECT count(*) FROM nonces WHERE project_id=? AND seen_at>=?",
                    (project_id, now - window_seconds),
                ).fetchone()[0]
                if recent >= max_requests:
                    raise GatewayDenied("rate limited")
            connection.execute("DELETE FROM nonces WHERE seen_at < ?", (now - 300,))
            try:
                connection.execute(
                    "INSERT INTO nonces(project_id,nonce,seen_at) VALUES (?,?,?)",
                    (project_id, nonce, now),
                )
            except sqlite3.IntegrityError:
                raise GatewayDenied("replay") from None
            scopes = tuple(json.loads(row["scopes"]))
            if required_scope is not None and required_scope not in scopes:
                raise GatewayDenied("scope not granted")
            return {
                "allowed": True,
                "project_id": project_id,
                "scopes": scopes,
                "budget_kopecks": row["budget_kopecks"],
                "memory_scope": row["memory_scope"],
                "tools": tuple(json.loads(row["tools"])),
                "models": tuple(json.loads(row["models_json"])),
                "agents": tuple(json.loads(row["agents_json"])),
            }

    def reserve_budget(self, project_id, amount_kopecks):
        project_id = _identifier(project_id, "project id")
        if type(amount_kopecks) is not int or not 0 <= amount_kopecks <= 2**63 - 1:
            raise GatewayError("invalid amount")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._project(connection, project_id)
            used = connection.execute(
                "SELECT spent_kopecks FROM project_usage WHERE project_id=?", (project_id,)
            ).fetchone()
            spent = used[0] if used else 0
            if spent + amount_kopecks > row["budget_kopecks"]:
                raise GatewayDenied("project budget exceeded")
            connection.execute(
                "INSERT INTO project_usage(project_id,spent_kopecks) VALUES (?,?) "
                "ON CONFLICT(project_id) DO UPDATE SET spent_kopecks=?",
                (project_id, spent + amount_kopecks, spent + amount_kopecks),
            )
            return {"project_id": project_id, "reserved": amount_kopecks,
                    "remaining_kopecks": row["budget_kopecks"] - spent - amount_kopecks}

    def release_budget(self, project_id, amount_kopecks):
        project_id = _identifier(project_id, "project id")
        if type(amount_kopecks) is not int or not 0 <= amount_kopecks <= 2**63 - 1:
            raise GatewayError("invalid amount")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            used = connection.execute(
                "SELECT spent_kopecks FROM project_usage WHERE project_id=?", (project_id,)
            ).fetchone()
            spent = used[0] if used else 0
            value = max(0, spent - amount_kopecks)
            connection.execute(
                "INSERT INTO project_usage(project_id,spent_kopecks) VALUES (?,?) "
                "ON CONFLICT(project_id) DO UPDATE SET spent_kopecks=?",
                (project_id, value, value),
            )
            return {"project_id": project_id, "remaining_kopecks": value}

    def budget_status(self, project_id):
        project_id = _identifier(project_id, "project id")
        with closing(self._connect()) as connection:
            connection.row_factory = sqlite3.Row
            row = self._project(connection, project_id)
            used = connection.execute(
                "SELECT spent_kopecks FROM project_usage WHERE project_id=?", (project_id,)
            ).fetchone()
        spent = used[0] if used else 0
        return {"project_id": project_id, "budget_kopecks": row["budget_kopecks"],
                "spent_kopecks": spent, "remaining_kopecks": row["budget_kopecks"] - spent}

    def set_active(self, project_id, active):
        project_id = _identifier(project_id, "project id")
        if type(active) is not bool:
            raise GatewayError("invalid active flag")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                "UPDATE projects SET active=?, updated_at=? WHERE project_id=?",
                (int(active), self._clock(), project_id),
            ).rowcount
            if changed != 1:
                raise GatewayDenied("project not found")
        return {"project_id": project_id, "active": active}

    def check_connection(self, project_id):
        project_id = _identifier(project_id, "project id")
        with closing(self._connect()) as connection:
            connection.row_factory = sqlite3.Row
            row = self._project(connection, project_id)
            self._secret(row)
        return {"project_id": project_id, "connected": True,
                "active": True, "memory_scope": row["memory_scope"]}

    def list_projects(self):
        self.initialize()
        with closing(self._connect()) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT project_id,name,active,scopes,budget_kopecks,memory_scope,tools,"
                "models_json,agents_json FROM projects ORDER BY project_id"
            ).fetchall()
        return [dict(row) for row in rows]

    def revoke(self, project_id):
        project_id = _identifier(project_id, "project id")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT secret_reference FROM projects WHERE project_id=?", (project_id,)
            ).fetchone()
            if row is None:
                raise GatewayDenied("project not found")
            connection.execute(
                "UPDATE projects SET active=0, updated_at=? WHERE project_id=?",
                (self._clock(), project_id),
            )
        try:
            self._secret_path(row[0]).unlink(missing_ok=True)
        except OSError:
            pass
        return {"project_id": project_id, "revoked": True}
