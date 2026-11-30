"""Trusted retention planning for project memory.

Only controller and owner roles may plan or delete. Artifact bodies are never
read here; plans contain references, versions and SHA-256 digests only.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import re
import sqlite3

from src.memory_adapter import MemoryAdapter

_TRUSTED_ROLES = {"controller", "owner"}
_REF = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
_TIME = "%Y-%m-%dT%H:%M:%SZ"
_ENTRY_KEYS = {"task_ref", "attempt_ref", "name", "version", "sha256"}

MAX_AGE_DAYS = 3650
MAX_KEEP_VERSIONS = 10000
DEFAULT_PROTECTED_NAMES = frozenset({"goal", "constraints", "decisions", "architecture"})


class MemoryLifecycleError(ValueError):
    pass


def _policy(policy):
    if policy is None:
        policy = {}
    if not isinstance(policy, dict) or not set(policy) <= {
        "max_age_days", "max_versions_per_scope", "protected_names",
    }:
        raise MemoryLifecycleError("invalid retention policy")
    age = policy.get("max_age_days", 90)
    keep = policy.get("max_versions_per_scope", 10)
    protected = policy.get("protected_names", DEFAULT_PROTECTED_NAMES)
    if type(age) is not int or not 0 <= age <= MAX_AGE_DAYS:
        raise MemoryLifecycleError("invalid retention age")
    if type(keep) is not int or not 1 <= keep <= MAX_KEEP_VERSIONS:
        raise MemoryLifecycleError("invalid retention count")
    if isinstance(protected, (str, bytes)) or not isinstance(protected, (tuple, list, set, frozenset)):
        raise MemoryLifecycleError("invalid protected names")
    protected = tuple(sorted(set(protected)))
    if any(not isinstance(name, str) or not _NAME.fullmatch(name) for name in protected):
        raise MemoryLifecycleError("invalid protected name")
    return {"max_age_days": age, "max_versions_per_scope": keep,
            "protected_names": protected}


def _require_trusted(memory):
    if not isinstance(memory, MemoryAdapter) or memory.role not in _TRUSTED_ROLES:
        raise PermissionError("Trusted memory role required")


def _parse_time(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.strptime(value, _TIME).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _now(value):
    if value is None:
        return datetime.now(timezone.utc).replace(microsecond=0)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise MemoryLifecycleError("timezone required")
        return value.astimezone(timezone.utc).replace(microsecond=0)
    if isinstance(value, str):
        parsed = _parse_time(value)
        if parsed is None:
            raise MemoryLifecycleError("invalid time")
        return parsed
    raise MemoryLifecycleError("invalid time")


def plan(memory, *, policy=None, now_utc=None):
    """Return a deterministic deletion plan without reading artifact bodies."""
    _require_trusted(memory)
    rules = _policy(policy)
    now = _now(now_utc)
    cutoff = now - timedelta(days=rules["max_age_days"]) if rules["max_age_days"] else None
    with closing(sqlite3.connect(memory.path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        rows = connection.execute(
            """SELECT task_ref, attempt_ref, name, version, digest, created_at_utc
               FROM text_artifacts ORDER BY task_ref, attempt_ref, name, version DESC"""
        ).fetchall()
    scopes = {}
    for task_ref, attempt_ref, name, version, digest, created in rows:
        scopes.setdefault((task_ref, attempt_ref, name), []).append((version, digest, created))
    delete = []
    protected = set(rules["protected_names"])
    for (task_ref, attempt_ref, name), versions in sorted(scopes.items()):
        if name in protected:
            continue
        for index, (version, digest, created) in enumerate(versions):
            if index == 0:
                continue
            created_at = _parse_time(created)
            beyond_keep = index >= rules["max_versions_per_scope"]
            too_old = cutoff is not None and created_at is not None and created_at < cutoff
            if beyond_keep or too_old:
                delete.append({
                    "task_ref": task_ref, "attempt_ref": attempt_ref, "name": name,
                    "version": version, "sha256": digest,
                })
    return {
        "policy": rules,
        "cutoff_utc": cutoff.strftime(_TIME) if cutoff else None,
        "delete": delete,
        "count": len(delete),
        "scopes": len(scopes),
    }


def _validate_entry(entry):
    if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS:
        raise MemoryLifecycleError("invalid retention entry")
    for key in ("task_ref", "attempt_ref"):
        if not isinstance(entry[key], str) or not _REF.fullmatch(entry[key]):
            raise MemoryLifecycleError("invalid retention reference")
    if not isinstance(entry["name"], str) or not _NAME.fullmatch(entry["name"]):
        raise MemoryLifecycleError("invalid retention name")
    if type(entry["version"]) is not int or entry["version"] < 1:
        raise MemoryLifecycleError("invalid retention version")
    if not isinstance(entry["sha256"], str) or not _REF.fullmatch(entry["sha256"]):
        raise MemoryLifecycleError("invalid retention digest")


def apply(memory, plan_value, *, dry_run=False):
    """Delete planned versions atomically; a stale plan aborts the transaction."""
    _require_trusted(memory)
    if type(dry_run) is not bool:
        raise MemoryLifecycleError("invalid dry-run flag")
    if not isinstance(plan_value, dict) or not isinstance(plan_value.get("delete"), list):
        raise MemoryLifecycleError("invalid retention plan")
    entries = plan_value["delete"]
    if len(entries) > MAX_KEEP_VERSIONS * 100:
        raise MemoryLifecycleError("retention plan too large")
    for entry in entries:
        _validate_entry(entry)
    if dry_run:
        return {"deleted": len(entries), "contents_deleted": 0, "dry_run": True}
    if not entries:
        return {"deleted": 0, "contents_deleted": 0, "dry_run": False}
    with closing(sqlite3.connect(memory.path.resolve().as_uri() + "?mode=rw", uri=True)) as connection, connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        for entry in entries:
            row = connection.execute(
                """SELECT digest FROM text_artifacts
                   WHERE task_ref=? AND attempt_ref=? AND name=? AND version=?""",
                (entry["task_ref"], entry["attempt_ref"], entry["name"], entry["version"]),
            ).fetchone()
            if row is None or row[0] != entry["sha256"]:
                raise MemoryLifecycleError("stale retention plan")
            connection.execute(
                """DELETE FROM text_artifacts
                   WHERE task_ref=? AND attempt_ref=? AND name=? AND version=?""",
                (entry["task_ref"], entry["attempt_ref"], entry["name"], entry["version"]),
            )
        before = connection.execute("SELECT count(*) FROM artifact_contents").fetchone()[0]
        connection.execute(
            """DELETE FROM artifact_contents
               WHERE NOT EXISTS (SELECT 1 FROM text_artifacts a
                                 WHERE a.digest=artifact_contents.digest)"""
        )
        after = connection.execute("SELECT count(*) FROM artifact_contents").fetchone()[0]
    return {"deleted": len(entries), "contents_deleted": before - after, "dry_run": False}
