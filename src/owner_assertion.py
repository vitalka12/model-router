"""Short-lived, action-bound owner assertions.

Only the trusted local owner process can issue a token. An external project
cannot mint one: the HMAC key lives in the router vault and is never exposed
over the integration gateway. Verification is single-use and checks project,
action, exact parameters, expiry and nonce replay.
"""

from __future__ import annotations

from contextlib import closing
import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

from src.secret_store import _dpapi

DB_NAME = "owner-assertions.sqlite3"
KEY_NAME = "owner-assertion.key"
_ENTROPY = b"MODEL-ROUTER/owner-assertion/v1"
_NONCE = re.compile(r"[0-9a-f]{32}")
_ACTIONS = frozenset({
    "assign_model", "set_budget", "set_permissions", "stop_employee",
    "emergency_stop",
})


class OwnerAssertionError(ValueError):
    pass


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(value):
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except Exception:
        raise OwnerAssertionError("invalid assertion") from None


def _canonical(params):
    try:
        return json.dumps(params, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        raise OwnerAssertionError("invalid assertion parameters") from None


class OwnerAuthority:
    def __init__(self, directory, *, clock=None, ttl_seconds=300):
        self.directory = Path(directory)
        self.path = self.directory / DB_NAME
        self.key_path = self.directory / KEY_NAME
        if type(ttl_seconds) is not int or not 30 <= ttl_seconds <= 900:
            raise OwnerAssertionError("invalid assertion ttl")
        self.ttl_seconds = ttl_seconds
        self._clock = clock if callable(clock) else lambda: int(time.time())

    def initialize(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(self.directory, 0o700)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS used(
                    nonce TEXT PRIMARY KEY NOT NULL,
                    project_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    used_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL) STRICT""")

    def _key(self, create=False):
        if self.key_path.is_symlink():
            raise OwnerAssertionError("invalid assertion key")
        if self.key_path.is_file():
            blob = self.key_path.read_bytes()
            try:
                raw = _dpapi(blob, _ENTROPY, True) if os.name == "nt" else blob
            except Exception:
                raise OwnerAssertionError("assertion key unavailable") from None
            if len(raw) != 32:
                raise OwnerAssertionError("assertion key unavailable")
            return raw
        if not create:
            raise OwnerAssertionError("assertion key unavailable")
        raw = os.urandom(32)
        blob = _dpapi(raw, _ENTROPY) if os.name == "nt" else raw
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            descriptor = os.open(self.key_path, flags, 0o600)
            try:
                os.write(descriptor, blob)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except FileExistsError:
            return self._key(False)
        except OSError:
            raise OwnerAssertionError("assertion key write failed") from None
        if os.name != "nt":
            os.chmod(self.key_path, 0o600)
        return raw

    def issue(self, project_id, action, params=None, *, ttl_seconds=None):
        if action not in _ACTIONS:
            raise OwnerAssertionError("unsupported assertion action")
        if not isinstance(project_id, str) or not project_id:
            raise OwnerAssertionError("invalid project")
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        if type(ttl) is not int or not 30 <= ttl <= 900:
            raise OwnerAssertionError("invalid assertion ttl")
        self.initialize()
        payload = {
            "v": 1, "project": project_id, "action": action,
            "params_sha256": hashlib.sha256(_canonical(params or {})).hexdigest(),
            "issued": self._clock(), "expires": self._clock() + ttl,
            "nonce": uuid4().hex,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False).encode("utf-8")
        signature = hmac.new(self._key(True), b"owner-assertion\n" + encoded,
                             hashlib.sha256).hexdigest()
        return _b64(encoded) + "." + signature

    def verify(self, token, project_id, action, params=None):
        if not isinstance(token, str) or not 20 <= len(token) <= 4096 \
                or "." not in token:
            raise OwnerAssertionError("invalid assertion")
        encoded_part, signature = token.rsplit(".", 1)
        if not re.fullmatch(r"[0-9a-f]{64}", signature):
            raise OwnerAssertionError("invalid assertion")
        encoded = _unb64(encoded_part)
        expected = hmac.new(self._key(False), b"owner-assertion\n" + encoded,
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise OwnerAssertionError("invalid assertion")
        try:
            payload = json.loads(encoded.decode("utf-8"))
        except (UnicodeError, ValueError):
            raise OwnerAssertionError("invalid assertion") from None
        if not isinstance(payload, dict) or payload.get("v") != 1:
            raise OwnerAssertionError("invalid assertion")
        if payload.get("project") != project_id or payload.get("action") != action:
            raise OwnerAssertionError("assertion scope mismatch")
        if payload.get("params_sha256") != hashlib.sha256(
                _canonical(params or {})).hexdigest():
            raise OwnerAssertionError("assertion parameters mismatch")
        now = self._clock()
        expires = payload.get("expires")
        if type(expires) is not int or expires < now:
            raise OwnerAssertionError("assertion expired")
        nonce = payload.get("nonce")
        if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
            raise OwnerAssertionError("invalid assertion")
        self.initialize()
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM used WHERE expires_at < ?", (now - 300,))
            try:
                connection.execute(
                    "INSERT INTO used(nonce,project_id,action,used_at,expires_at) "
                    "VALUES(?,?,?,?,?)",
                    (nonce, project_id, action, now, expires))
            except sqlite3.IntegrityError:
                raise OwnerAssertionError("assertion replay") from None
        return True
