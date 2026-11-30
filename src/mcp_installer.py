"""Owner-initiated MCP installation for local AI agents.

The installer writes only documented per-tool MCP configuration files, makes a
backup before every change and never touches project source, the working
database, system settings, API keys or paid execution. Every write is an
explicit owner action from the local panel.
"""

from __future__ import annotations

from pathlib import Path
import json
import os
import shutil
import sys
import tempfile
import time
import tomllib
from uuid import uuid4

MCP_NAME = "model-router"
BEGIN_MARKER = "# >>> model-router MCP (managed by MODEL ROUTER panel) >>>"
END_MARKER = "# <<< model-router MCP (managed by MODEL ROUTER panel) <<<"
MAX_TARGETS = 16

TARGET_NAMES = {
    "claude-project": "Claude Code (этот проект)",
    "claude-user": "Claude Code (пользователь)",
    "cline": "Cline / VS Code",
    "codex": "Codex CLI",
}
TARGET_AGENT_IDS = {
    "claude-project": "claude-code",
    "claude-user": "claude-code",
    "cline": "cline-vscode",
    "codex": "codex",
}

CLINE_DIRECTORY = Path("globalStorage") / "saoudrizwan.claude-dev"
CLINE_EXTENSION = CLINE_DIRECTORY / "settings" / "cline_mcp_settings.json"
CLINE_PRODUCTS = ("Code", "Code - Insiders", "Cursor", "Windsurf", "VSCodium")


class InstallerError(ValueError):
    pass


def _toml_string(value):
    parts = ['"']
    for character in value:
        if character == "\\":
            parts.append("\\\\")
        elif character == '"':
            parts.append('\\"')
        elif character == "\n":
            parts.append("\\n")
        elif character == "\r":
            parts.append("\\r")
        elif character == "\t":
            parts.append("\\t")
        elif ord(character) < 0x20:
            parts.append("\\u%04x" % ord(character))
        else:
            parts.append(character)
    parts.append('"')
    return "".join(parts)


class McpInstaller:
    """Plan, apply and remove the model-router MCP entry for local agents."""

    def __init__(self, project_root, *, home=None, appdata=None,
                 python_executable=None, db_path=None, memory_directory=None,
                 registry_directory=None, backup_directory=None, clock=None):
        self.project_root = Path(project_root).resolve()
        self.home = Path(home if home is not None else Path.home()).resolve()
        if appdata is not None:
            self.appdata = Path(appdata).resolve()
        elif os.environ.get("APPDATA"):
            self.appdata = Path(os.environ["APPDATA"]).resolve()
        else:
            self.appdata = self.home / "AppData" / "Roaming"
        self.python_executable = Path(
            python_executable if python_executable is not None else sys.executable
        ).resolve()
        self.db_path = Path(
            db_path if db_path is not None else self.project_root / "data" / "router.sqlite3"
        ).resolve()
        self.memory_directory = Path(memory_directory).resolve() if memory_directory else None
        self.registry_directory = Path(
            registry_directory if registry_directory is not None
            else self.project_root / "data" / "agents"
        ).resolve()
        self.backup_root = Path(
            backup_directory if backup_directory is not None
            else self.project_root / "data" / "mcp-installer-backups"
        ).resolve()
        self._clock = clock if callable(clock) else time.time

    # ------------------------------------------------------------------ entry

    def server_entry(self, agent_id=None):
        environment = {
            "PYTHONPATH": str(self.project_root),
            "MODEL_ROUTER_DB_PATH": str(self.db_path),
            "MODEL_ROUTER_AGENT_REGISTRY_DIR": str(self.registry_directory),
        }
        if agent_id:
            environment["MODEL_ROUTER_AGENT_ID"] = agent_id
        if self.memory_directory is not None:
            environment["MODEL_ROUTER_MEMORY_DIR"] = str(self.memory_directory)
        return {
            "command": str(self.python_executable),
            "args": ["-m", "router_mcp.server"],
            "env": environment,
        }

    # ----------------------------------------------------------------- targets

    def _catalog(self):
        project_config = self.project_root / ".mcp.json"
        user_config = self.home / ".claude.json"
        catalogs = [
            {
                "id": "claude-project", "name": TARGET_NAMES["claude-project"],
                "path": project_config, "format": "json", "detected": True,
                "default": True,
                "note": "Проектный файл .mcp.json; действует в этом проекте.",
            },
            {
                "id": "claude-user", "name": TARGET_NAMES["claude-user"],
                "path": user_config, "format": "json",
                "detected": user_config.is_file() or (self.home / ".claude").is_dir(),
                "default": False,
                "note": "Пользовательский конфиг; необязателен, если проект уже настроен.",
            },
            self._cline_target(),
            {
                "id": "codex", "name": TARGET_NAMES["codex"],
                "path": self.home / ".codex" / "config.toml", "format": "toml",
                "detected": (self.home / ".codex").is_dir(),
                "default": True,
                "note": "Секция [mcp_servers.model-router] в config.toml.",
            },
        ]
        for target in catalogs:
            target["valid"], target["error"] = self._validate(target)
            target["installed"] = self._installed(target)
            target["managed"] = (
                True if target["format"] == "json"
                else BEGIN_MARKER in self._read_toml_text(target["path"])
            )
        return catalogs

    def _cline_target(self):
        for product in CLINE_PRODUCTS:
            storage = self.appdata / product / "User" / CLINE_DIRECTORY
            if storage.is_dir():
                return {
                    "id": "cline", "name": TARGET_NAMES["cline"],
                    "path": self.appdata / product / "User" / CLINE_EXTENSION,
                    "format": "json", "detected": True, "default": True,
                    "note": "Глобальные настройки расширения Cline для " + product + ".",
                }
        return {
            "id": "cline", "name": TARGET_NAMES["cline"],
            "path": self.appdata / "Code" / "User" / CLINE_EXTENSION,
            "format": "json", "detected": False, "default": True,
            "note": "Расширение Cline не найдено в известных профилях VS Code.",
        }

    @staticmethod
    def _public_target(target):
        return {
            "id": target["id"], "name": target["name"], "path": str(target["path"]),
            "format": target["format"], "detected": target["detected"],
            "default": target["default"], "installed": target["installed"],
            "managed": target["managed"],
            "valid": target["valid"], "note": target["note"],
            "error": target["error"],
        }

    def status(self):
        targets = [self._public_target(target) for target in self._catalog()]
        detected = [target for target in targets if target["detected"]]
        return {
            "server": self.server_entry(),
            "mcp_name": MCP_NAME,
            "targets": targets,
            "detected": len(detected),
            "installed": sum(1 for target in detected if target["installed"]),
            "needs_restart": True,
            "backup_directory": str(self.backup_root),
            "execution_allowed": False,
            "paid_requests_allowed": False,
        }

    # -------------------------------------------------------------- validation

    def _read_json(self, path):
        if not path.is_file():
            return {}
        try:
            text = path.read_text(encoding="utf-8-sig")
        except OSError:
            raise InstallerError("config is not readable") from None
        if not text.strip():
            return {}
        try:
            value = json.loads(text)
        except ValueError:
            raise InstallerError("config contains invalid JSON") from None
        if not isinstance(value, dict):
            raise InstallerError("config root must be an object")
        return value

    def _read_toml_text(self, path):
        if not path.is_file():
            return ""
        try:
            return path.read_text(encoding="utf-8-sig")
        except OSError:
            raise InstallerError("config is not readable") from None

    def _validate(self, target):
        try:
            if target["format"] == "json":
                value = self._read_json(target["path"])
                servers = value.get("mcpServers")
                if servers is not None and not isinstance(servers, dict):
                    return False, "поле mcpServers должно быть объектом"
            else:
                text = self._read_toml_text(target["path"])
                if BEGIN_MARKER in text and END_MARKER not in text.split(BEGIN_MARKER, 1)[1]:
                    return False, "повреждён управляемый блок"
                if END_MARKER in text and BEGIN_MARKER not in text:
                    return False, "повреждён управляемый блок"
                if text.strip():
                    try:
                        value = tomllib.loads(text)
                    except ValueError:
                        return False, "конфигурация TOML повреждена"
                    servers = value.get("mcp_servers")
                    if servers is not None and not isinstance(servers, dict):
                        return False, "поле mcp_servers должно быть таблицей"
        except InstallerError as error:
            return False, str(error)
        return True, ""

    def _installed(self, target):
        try:
            if target["format"] == "json":
                servers = self._read_json(target["path"]).get("mcpServers") or {}
                return isinstance(servers, dict) and isinstance(servers.get(MCP_NAME), dict)
            text = self._read_toml_text(target["path"])
            if BEGIN_MARKER in text:
                return True
            if not text.strip():
                return False
            try:
                value = tomllib.loads(text)
            except ValueError:
                return False
            servers = value.get("mcp_servers")
            return isinstance(servers, dict) and MCP_NAME in servers
        except InstallerError:
            return False

    # ----------------------------------------------------------------- writing

    def _backup(self, target_id, path):
        if not path.is_file():
            return None
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self._clock()))
        directory = self.backup_root / (stamp + "-" + uuid4().hex[:8])
        directory.mkdir(parents=True, exist_ok=True)
        destination = directory / (target_id + "-" + path.name)
        shutil.copy2(path, destination)
        return str(destination)

    @staticmethod
    def _atomic_write(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def _json_entry(self, target):
        entry = self.server_entry(TARGET_AGENT_IDS.get(target["id"]))
        if target["id"].startswith("claude"):
            entry = {"type": "stdio", **entry}
        if target["id"] == "cline":
            entry = {**entry, "disabled": False, "autoApprove": [], "timeout": 60}
        return entry

    def _write_json_target(self, target, install):
        value = self._read_json(target["path"])
        servers = value.get("mcpServers")
        if servers is None:
            servers = {}
        if not isinstance(servers, dict):
            raise InstallerError("invalid mcpServers")
        if install:
            servers[MCP_NAME] = self._json_entry(target)
        else:
            servers.pop(MCP_NAME, None)
        value["mcpServers"] = servers
        self._atomic_write(
            target["path"],
            json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        )

    def _toml_block(self):
        entry = self.server_entry(TARGET_AGENT_IDS.get("codex"))
        arguments = ", ".join(_toml_string(item) for item in entry["args"])
        environment = ", ".join(
            key + " = " + _toml_string(value)
            for key, value in entry["env"].items()
        )
        return "\n".join((
            BEGIN_MARKER,
            "[mcp_servers." + MCP_NAME + "]",
            "command = " + _toml_string(entry["command"]),
            "args = [" + arguments + "]",
            "env = { " + environment + " }",
            END_MARKER,
        ))

    def _write_toml_target(self, target, install):
        text = self._read_toml_text(target["path"])
        if BEGIN_MARKER in text:
            start = text.index(BEGIN_MARKER)
            remainder = text[start + len(BEGIN_MARKER):]
            if END_MARKER not in remainder:
                raise InstallerError("damaged managed block")
            end = start + len(BEGIN_MARKER) + remainder.index(END_MARKER) + len(END_MARKER)
            if install:
                text = text[:start] + self._toml_block() + text[end:]
            else:
                before = text[:start].rstrip("\n")
                after = text[end:].lstrip("\n")
                text = (before + ("\n" if before and after else "") + after)
        elif install:
            if text and not text.endswith("\n"):
                text += "\n"
            if text:
                text += "\n"
            text += self._toml_block() + "\n"
        self._atomic_write(target["path"], text)

    def _write_target(self, target, install):
        if target["format"] == "json":
            self._write_json_target(target, install)
        else:
            self._write_toml_target(target, install)

    # ------------------------------------------------------------- operations

    def _catalog_map(self):
        return {target["id"]: target for target in self._catalog()}

    def _selection(self, targets):
        catalog = self._catalog_map()
        if targets is None:
            return [
                target["id"] for target in catalog.values()
                if target["detected"] and target["default"]
            ]
        if isinstance(targets, (str, bytes)) or not isinstance(targets, (list, tuple)):
            raise InstallerError("invalid targets")
        if len(targets) > MAX_TARGETS:
            raise InstallerError("too many targets")
        selected = []
        for value in targets:
            if not isinstance(value, str) or value not in catalog:
                raise InstallerError("unknown target")
            if value not in selected:
                selected.append(value)
        return selected

    def _change(self, targets, install, confirmed):
        if confirmed is not True:
            raise InstallerError("owner confirmation required")
        catalog = self._catalog_map()
        results = []
        for target_id in self._selection(targets):
            target = catalog[target_id]
            result = {
                "id": target_id, "name": target["name"],
                "path": str(target["path"]), "backup": None,
            }
            if not target["detected"]:
                results.append({**result, "status": "not_detected"})
                continue
            if not target["valid"]:
                results.append({**result, "status": "error", "error": target["error"]})
                continue
            if (target["format"] == "toml" and target["installed"]
                    and not target["managed"]):
                results.append({
                    **result,
                    "status": "already_configured" if install else "unmanaged_entry",
                    "error": "" if install else "запись создана вручную",
                })
                continue
            try:
                result["backup"] = self._backup(target_id, target["path"])
                self._write_target(target, install)
                results.append({
                    **result,
                    "status": "installed" if install else "removed",
                })
            except (InstallerError, OSError) as error:
                results.append({
                    **result, "status": "error",
                    "error": str(error) or type(error).__name__,
                })
        return {
            "results": results,
            "installed": sum(1 for item in results if item["status"] == "installed"),
            "already": sum(1 for item in results if item["status"] == "already_configured"),
            "removed": sum(1 for item in results if item["status"] == "removed"),
            "errors": sum(1 for item in results if item["status"] == "error"),
            "execution_allowed": False,
        }

    def apply(self, targets=None, *, confirmed=False):
        return self._change(targets, True, confirmed)

    def remove(self, targets=None, *, confirmed=False):
        return self._change(targets, False, confirmed)
