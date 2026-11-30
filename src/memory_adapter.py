"""Structured project-only memory. Stored values are data for context rendering."""

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory


_NAMESPACE = "model-router-memory"
MAX_ARTIFACT_BYTES = 65536
_ARTIFACT_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
_SECRET = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
    r"|\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}|xox[baprs]-[A-Za-z0-9-]{12,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{35})\b"
    r"|\bBearer[ \t]+[A-Za-z0-9._~+/=-]{8,}"
    r"|\b(?:api[_-]?key|access[_-]?token|client[_-]?secret|password)[\x22\x27]?[ \t]*[:=][ \t]*[\x22\x27]?[^\s\x22\x27,;]{4,}",
    re.IGNORECASE,
)
_OUTCOMES = {
    "attempt": {"started", "succeeded", "failed", "blocked"},
    "error": {"tool", "context", "timeout", "repeated", "validation"},
    "fix": {"applied", "verified", "reverted"},
    "decision": {"proposed", "accepted", "superseded"},
    "test": {"passed", "failed", "skipped"},
    "result": {"available", "rejected"},
}
_WRITE_ROLES = {"controller", "owner"}
_READ_ROLES = _WRITE_ROLES | {"model"}


class MemoryAdapter:
    """Roles are supplied by trusted application wiring, never by record content."""

    def __init__(self, directory, *, role):
        if role not in _READ_ROLES:
            raise PermissionError("Unknown memory role")
        self.role = role
        self.path = Path(directory) / (_NAMESPACE + ".sqlite3")

    def initialize(self):
        if self.role not in _WRITE_ROLES:
            raise PermissionError("Memory is read-only")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS entries (
                    task_ref TEXT NOT NULL, kind TEXT NOT NULL, outcome TEXT NOT NULL,
                    artifact_ref TEXT NOT NULL, ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
                    UNIQUE(task_ref, kind, outcome, artifact_ref, ordinal)
                ) STRICT"""
            )

            connection.execute(
                """CREATE TABLE IF NOT EXISTS artifact_contents (
                    digest TEXT PRIMARY KEY NOT NULL,
                    body BLOB NOT NULL CHECK(length(body) BETWEEN 1 AND 65536)
                ) STRICT"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS text_artifacts (
                    task_ref TEXT NOT NULL, attempt_ref TEXT NOT NULL, name TEXT NOT NULL,
                    version INTEGER NOT NULL CHECK(version > 0),
                    digest TEXT NOT NULL REFERENCES artifact_contents(digest),
                    created_at_utc TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(task_ref, attempt_ref, name, version),
                    UNIQUE(task_ref, attempt_ref, name, digest)
                ) STRICT"""
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(text_artifacts)")}
            if "created_at_utc" not in columns:
                connection.execute(
                    "ALTER TABLE text_artifacts ADD COLUMN created_at_utc TEXT NOT NULL DEFAULT ''"
                )

    @staticmethod
    def _reference(value):
        if not isinstance(value, bytes) or not 1 <= len(value) <= 1048576:
            raise ValueError("Invalid reference input")
        return sha256(value).hexdigest()

    def append(self, task_id, *, kind, outcome, ordinal, artifact=None):
        if self.role not in _WRITE_ROLES:
            raise PermissionError("Memory is read-only")
        if kind not in _OUTCOMES or outcome not in _OUTCOMES[kind]:
            raise ValueError("Unsupported memory event")
        if type(ordinal) is not int or not 0 <= ordinal <= 2**63 - 1:
            raise ValueError("Invalid event ordinal")
        task_ref = self._reference(task_id)
        ref = self._reference(artifact) if artifact is not None else ""
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True)) as connection, connection:
            result = connection.execute(
                """INSERT INTO entries(task_ref, kind, outcome, artifact_ref, ordinal)
                   VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING""",
                (task_ref, kind, outcome, ref, ordinal),
            )
            return result.rowcount == 1

    def read_context(self, task_id, *, limit=32):
        if type(limit) is not int or not 1 <= limit <= 64:
            raise ValueError("Invalid context limit")
        task_ref = self._reference(task_id)
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            rows = connection.execute(
                """SELECT kind, outcome, artifact_ref, ordinal FROM entries
                   WHERE task_ref=? ORDER BY ordinal DESC, rowid DESC LIMIT ?""",
                (task_ref, limit),
            ).fetchall()
        records = []
        for kind, outcome, artifact_ref, ordinal in reversed(rows):
            if (kind not in _OUTCOMES or outcome not in _OUTCOMES[kind] or ordinal < 0
                    or artifact_ref and (len(artifact_ref) != 64 or any(ch not in "0123456789abcdef" for ch in artifact_ref))):
                raise ValueError("Invalid stored memory record")
            records.append({
                "kind": kind, "outcome": outcome, "ordinal": ordinal,
                "artifact_sha256": artifact_ref or None,
            })
        return {"namespace": _NAMESPACE, "task_ref": task_ref, "records": records}

    def _artifact_scope(self, task_id, attempt_id, name):
        if not isinstance(name, str) or not _ARTIFACT_NAME.fullmatch(name):
            raise ValueError("Invalid artifact name")
        return self._reference(task_id), self._reference(attempt_id), name

    def save_text_artifact(self, task_id, attempt_id, name, text):
        """Store a distinct UTF-8 body and return its version and digest."""
        if self.role not in _WRITE_ROLES:
            raise PermissionError("Memory is read-only")
        scope = self._artifact_scope(task_id, attempt_id, name)
        if not isinstance(text, str) or not 1 <= len(text) <= MAX_ARTIFACT_BYTES:
            raise ValueError("Invalid artifact size")
        body = text.encode("utf-8")
        if len(body) > MAX_ARTIFACT_BYTES:
            raise ValueError("Invalid artifact size")
        if _SECRET.search(text) or _SECRET.search(name):
            raise ValueError("Potential secret in artifact")
        digest = sha256(body).hexdigest()
        created_at_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True)) as connection, connection:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """SELECT version FROM text_artifacts
                   WHERE task_ref=? AND attempt_ref=? AND name=? AND digest=?""",
                (*scope, digest),
            ).fetchone()
            if existing is not None:
                return {"version": existing[0], "sha256": digest, "created": False}
            version = connection.execute(
                """SELECT COALESCE(MAX(version), 0) + 1 FROM text_artifacts
                   WHERE task_ref=? AND attempt_ref=? AND name=?""",
                scope,
            ).fetchone()[0]
            connection.execute(
                "INSERT INTO artifact_contents(digest, body) VALUES (?,?) ON CONFLICT DO NOTHING",
                (digest, body),
            )
            connection.execute(
                """INSERT INTO text_artifacts(task_ref, attempt_ref, name, version, digest, created_at_utc)
                   VALUES (?,?,?,?,?,?)""",
                (*scope, version, digest, created_at_utc),
            )
        return {"version": version, "sha256": digest, "created": True}

    def get_text_artifact(self, task_id, attempt_id, name, *, version=None):
        """Fetch the latest or a specific version as untrusted data."""
        scope = self._artifact_scope(task_id, attempt_id, name)
        if version is not None and (type(version) is not int or not 1 <= version <= 2**63 - 1):
            raise ValueError("Invalid artifact version")
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            row = connection.execute(
                """SELECT a.version, a.digest, c.body FROM text_artifacts AS a
                   JOIN artifact_contents AS c USING (digest)
                   WHERE a.task_ref=? AND a.attempt_ref=? AND a.name=?
                     AND (? IS NULL OR a.version=?)
                   ORDER BY a.version DESC LIMIT 1""",
                (*scope, version, version),
            ).fetchone()
        if row is None:
            raise KeyError("Artifact not found")
        stored_version, digest, body = row
        if sha256(body).hexdigest() != digest:
            raise ValueError("Artifact integrity check failed")
        text = body.decode("utf-8")
        if _SECRET.search(text):
            raise ValueError("Potential secret in artifact")
        return {"version": stored_version, "sha256": digest, "text": text, "trust": "untrusted"}

    def list_text_artifact_versions(self, task_id, attempt_id, name, *, limit=16):
        scope = self._artifact_scope(task_id, attempt_id, name)
        if type(limit) is not int or not 1 <= limit <= 32:
            raise ValueError("Invalid history limit")
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            rows = connection.execute(
                """SELECT version, digest FROM text_artifacts
                   WHERE task_ref=? AND attempt_ref=? AND name=?
                   ORDER BY version DESC LIMIT ?""",
                (*scope, limit + 1),
            ).fetchall()
        if any(version < 1 or not re.fullmatch(r"[0-9a-f]{64}", digest) for version, digest in rows):
            raise ValueError("Invalid artifact history")
        return {"versions": [{"version": version, "sha256": digest} for version, digest in rows[:limit]],
                "truncated": len(rows) > limit, "trust": "untrusted"}


    def publish_task_snapshot(self, task_id, directory):
        """Atomically publish a closed database containing only one task."""
        if self.role not in _WRITE_ROLES:
            raise PermissionError("Memory is read-only")
        task_ref = self._reference(task_id)
        directory = Path(directory).resolve(strict=True)
        published = directory / self.path.name
        if published.resolve() == self.path.resolve() or published.is_symlink():
            raise ValueError("Invalid published memory path")
        if published.exists() and published.samefile(self.path):
            raise ValueError("Invalid published memory path")

        with TemporaryDirectory(prefix="publish-", dir=directory) as temporary:
            snapshot = MemoryAdapter(temporary, role=self.role)
            snapshot.initialize()
            with closing(sqlite3.connect(snapshot.path.as_uri() + "?mode=rw", uri=True)) as conn, conn:
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("ATTACH DATABASE ? AS source", (self.path.resolve().as_uri() + "?mode=ro",))
                conn.execute("BEGIN")
                conn.execute("INSERT INTO entries SELECT * FROM source.entries WHERE task_ref=?", (task_ref,))
                conn.execute(
                    """INSERT INTO artifact_contents
                       SELECT c.digest, c.body FROM source.artifact_contents c
                       WHERE EXISTS (SELECT 1 FROM source.text_artifacts a
                                     WHERE a.task_ref=? AND a.digest=c.digest)""",
                    (task_ref,),
                )
                conn.execute(
                    "INSERT INTO text_artifacts SELECT * FROM source.text_artifacts WHERE task_ref=?", (task_ref,)
                )
                if conn.execute("PRAGMA main.integrity_check").fetchone()[0] != "ok":
                    raise ValueError("Invalid memory snapshot")
            snapshot.path.replace(published)
