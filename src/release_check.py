"""Local release verification. Never deploys, migrates or calls providers."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import re
import zipfile

REQUIRED = (
    "AGENTS.md", "PROJECT_CONTEXT.md", "README.md",
    "requirements.txt", "requirements.lock.txt",
    "config/config.synthetic.yaml",
    "docs/PROJECT_STATE.md", "docs/KNOWN_ISSUES.md", "docs/CHANGELOG.md",
    "docs/NEXT_DEVELOPMENT_STAGE.md", "docs/FINANCIAL_BOUNDARY.md",
    "src/database.py", "src/token_budget.py", "src/context_pack.py",
    "src/memory_lifecycle.py", "src/learning.py", "src/task_transfer.py",
    "src/task_queue.py", "src/analytics.py", "src/load_profile.py",
    "tests/test_token_budget.py", "tests/test_context_pack.py",
    "tests/test_memory_lifecycle.py", "tests/test_learning.py",
    "tests/test_task_transfer.py", "tests/test_task_queue.py",
    "tests/test_analytics.py", "tests/test_load_profile.py",
)
FORBIDDEN_NAMES = {".env", "credentials.json", "id_rsa", "id_ed25519"}
FORBIDDEN_SUFFIXES = (".pem", ".key", ".pfx", ".p12")
SKIP_DIRS = {".venv", ".venv_backup", "__pycache__", ".git"}
BLOCKED = (
    "independent Windows SIDs and effective ACL acceptance",
    "real provider network execution",
    "real billing reconciliation",
    "Cline integration",
    "working SQLite migration",
    "reproducible offline wheelhouse",
    "Timeweb/VPS acceptance",
)


class ReleaseCheckError(ValueError):
    pass


def _root(root):
    path = Path(root).resolve()
    if not path.is_dir():
        raise ReleaseCheckError("project root is not a directory")
    return path


def check_structure(root):
    root = _root(root)
    missing = [name for name in REQUIRED if not (root / name).is_file()]
    forbidden = []
    for path in root.rglob("*"):
        parts = path.relative_to(root).parts
        if any(part in SKIP_DIRS for part in parts) or not path.is_file():
            continue
        if path.name.lower() in FORBIDDEN_NAMES or path.suffix.lower() in FORBIDDEN_SUFFIXES:
            forbidden.append(path.relative_to(root).as_posix())
    return {"ok": not missing and not forbidden,
            "missing": sorted(missing), "forbidden": sorted(forbidden)}


def check_schema(root, *, expected=9):
    root = _root(root)
    path = root / "src" / "database.py"
    if not path.is_file():
        raise ReleaseCheckError("database module missing")
    match = re.search(r"^SCHEMA_VERSION\s*=\s*(\d+)\s*$", path.read_text(encoding="utf-8"), re.MULTILINE)
    if match is None:
        raise ReleaseCheckError("schema version not found")
    actual = int(match.group(1))
    return {"ok": actual == expected, "expected": expected, "actual": actual}


def _digest(path):
    value = sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def check_archive(path, *, expected_sha=None):
    path = Path(path)
    if not path.is_file() or not zipfile.is_zipfile(path):
        raise ReleaseCheckError("invalid release archive")
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        bad = archive.testzip()
    if bad is not None:
        raise ReleaseCheckError("archive CRC failure")
    if len(names) != len(set(names)):
        raise ReleaseCheckError("duplicate archive entries")
    digest = _digest(path)
    sidecar = path.with_name(path.name + ".sha256")
    sidecar_value = None
    if sidecar.is_file():
        sidecar_value = sidecar.read_text(encoding="ascii").split()[0]
    ok = bool(names) and (expected_sha is None or digest == expected_sha)
    if sidecar_value is not None and sidecar_value != digest:
        ok = False
    return {"ok": ok, "entries": len(names), "sha256": digest,
            "sidecar_match": sidecar_value is None or sidecar_value == digest}


def release_report(root, *, archive=None, expected_sha=None):
    structure = check_structure(root)
    schema = check_schema(root)
    checks = {"structure": structure, "schema": schema}
    if archive is not None:
        checks["archive"] = check_archive(archive, expected_sha=expected_sha)
    ok = all(check["ok"] for check in checks.values())
    return {"ok": ok, "checks": checks, "blocked": list(BLOCKED),
            "local_status": "READY" if ok else "INCOMPLETE",
            "acceptance_status": "PENDING"}
