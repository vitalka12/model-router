"""Separate owner command channel. Only trusted bootstrap pins the controller."""

from contextlib import closing
from datetime import date
import inspect
import json
import os
from pathlib import Path
import re
import time
from uuid import uuid4

from panel.catalog_management import (
    CatalogConflictError, CatalogKeyBindingError, CatalogNotFoundError,
    CatalogStaleError, CatalogValidationError,
)
from src.agent_mailbox import MailboxError
from src.agent_permissions import PermissionDenied
from src.agent_runtime import (
    AgentBudgetError, AgentConflictError, AgentLimitError, AgentListError,
    AgentNotFoundError, AgentParentError, AgentRoleError, AgentTtlError,
    RuntimeError_,
)
from src.integration_gateway import GatewayError
from src.key_import import (
    KeyAlreadyPresent, KeyFormatError, KeyImportError, KeyProviderMissing,
    KeyStorageUnavailable,
)
from src.mcp_installer import InstallerError
from src.paid_policy import PaidPolicyConflict
from src.runner_service import (
    RunnerAlreadyRunning, RunnerLockHeld, RunnerRestartTimeout,
    RunnerServiceError, RunnerSpawnFailed,
)
from src.shutdown import StaleShutdownState


_LIMIT = 262144
_REQUEST_LIMIT = 16384
_READ = {
    "dashboard": {"get_snapshot", "get_section"},
    "catalog": {"get_providers", "get_models"},
    "catalog_management": {
        "get_provider_for_edit", "get_provider_for_transition", "get_provider_backup",
        "get_model_form", "get_model_state", "get_tariff_form",
    },
    "approvals": {"get_approval_status"},
    "shutdown": {"state"},
    "finance": {"get_budget", "operation_status", "paid_requests_state", "settings_view"},
    "keys": {"provider_key_status", "key_storage_status"},
    "queue": {"status"},
    "transfer": {"prepare"},
    "installer": {"status"},
    "mailbox": {"status"},
    "projects": {"status", "budget", "check"},
    "employees": {"status", "memory_list", "chat"},
    "runner": {"status"},
    "timeweb": {"status"},
    "guardian": {"check"},
}
_WRITE = {
    "catalog_management": {
        "create_provider", "update_provider", "transition_provider", "update_provider_backup",
        "save_model", "transition_model", "save_tariff",
    },
    "approvals": {"decide"},
    "shutdown": {"trigger", "resume"},
    "finance": {"set_daily_limit", "set_paid_requests"},
    "keys": {"import_key", "delete_key"},
    "queue": {"recover", "cancel", "set_priority"},
    "installer": {"apply", "remove"},
    "mailbox": {"assign", "cancel"},
    "projects": {"create", "rotate", "revoke", "set_active"},
    "employees": {"create", "update", "set_active", "cancel_job", "set_parallel",
                    "memory_save", "memory_update", "memory_delete",
                    "send_owner_message", "create_task_from_message", "dispatch_inbox",
                    "delegate"},
    "runner": {"start", "stop", "restart", "set_auto_recover"},
    "timeweb": {"check", "import_models", "set_tariff", "select"},
}
_ERRORS = {
    cls.__name__: cls for cls in (CatalogValidationError, CatalogNotFoundError, CatalogKeyBindingError,
                                  CatalogStaleError, CatalogConflictError, InstallerError,
                                  MailboxError, GatewayError, PaidPolicyConflict,
                                  StaleShutdownState, KeyImportError,
                                  KeyStorageUnavailable, KeyAlreadyPresent,
                                  KeyFormatError, KeyProviderMissing,
                                  RunnerServiceError, RunnerAlreadyRunning,
                                  RunnerLockHeld, RunnerSpawnFailed,
                                  RunnerRestartTimeout, KeyError,
                                  RuntimeError_, AgentRoleError, AgentListError,
                                  AgentBudgetError, AgentTtlError, AgentLimitError,
                                  AgentParentError, AgentConflictError,
                                  AgentNotFoundError, PermissionDenied,
                                  TypeError, ValueError)
}


class OwnerChannelUnavailable(RuntimeError):
    pass


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("Nonfinite value")


def _decode(packet, limit):
    if type(packet) is not bytes or not 1 <= len(packet) <= limit:
        raise ValueError("Invalid owner frame")
    return json.loads(packet, object_pairs_hook=_unique, parse_constant=_reject_constant)


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _scalar(value):
    return value is None or type(value) is bool or (
        type(value) is int and -(2**63) <= value < 2**63
    ) or (type(value) is str and len(value) <= 4096)


def _arg(value):
    return _scalar(value) or (
        type(value) is list and len(value) <= 32 and all(_scalar(item) for item in value)
    )


class _Proxy:
    def __init__(self, client, group):
        self.client, self.group = client, group

    def __getattr__(self, name):
        if name not in _READ.get(self.group, set()) | _WRITE.get(self.group, set()):
            raise AttributeError(name)
        return lambda *args, **kwargs: self.client.call(self.group, name, args, kwargs)


class OwnerClient:
    def __init__(self, transport=None):
        self.transport = transport

    def group(self, name):
        return _Proxy(self, name)

    def call(self, group, method, args, kwargs):
        if self.transport is None:
            raise OwnerChannelUnavailable("Owner controller unavailable")
        nonce = uuid4().hex
        packet = _encode(dict(v=1, nonce=nonce, issued=int(time.time()), group=group,
                              method=method, args=args, kwargs=kwargs))
        try:
            response = _decode(self.transport(packet), _LIMIT)
            if (type(response) is not dict or set(response) != {"v", "nonce", "ok", "value"}
                    or type(response["v"]) is not int or response["v"] != 1 or response["nonce"] != nonce or type(response["ok"]) is not bool):
                raise ValueError("Uncorrelated owner response")
        except Exception:
            raise OwnerChannelUnavailable("Owner controller unavailable") from None
        if not response["ok"]:
            error = _ERRORS.get(response["value"]) if type(response["value"]) is str else None
            if error is None:
                raise OwnerChannelUnavailable("Owner command unavailable")
            raise error("Owner command refused")
        return response["value"]


class OwnerService:
    """Runs with controller rights. No DPAPI directory or secret interface."""

    def __init__(self, db_path, *, default_limit=110000, ttl_seconds=600, financial_policy=None):
        from panel.catalog import CatalogService
        from panel.catalog_management import CatalogManagementService
        from panel.dashboard import DashboardService
        from src.approval import ApprovalGateway
        from src.mailbox_service import MailboxService
        from src.mcp_installer import McpInstaller
        from src.project_service import ProjectService
        from src.employee_service import EmployeeService
        from src.runner_service import RunnerService
        from src.queue_service import QueueService
        from src.shutdown import EmergencyShutdown
        from src.timeweb_gateway import TimewebService
        from src.transfer_service import TransferService

        dashboard = DashboardService(
            db_path, default_limit, financial_policy=financial_policy,
            memory_directory=os.environ.get("MODEL_ROUTER_MEMORY_DIR"),
            mcp_db_path=os.environ.get("MODEL_ROUTER_MCP_DB_PATH"),
            mcp_transport=os.environ.get("MODEL_ROUTER_MCP_TRANSPORT", "stdio"),
            agent_registry_directory=os.environ.get("MODEL_ROUTER_AGENT_REGISTRY_DIR"),
        )
        self.db, self.finance = dashboard.db, dashboard.finance
        self.services = {
            "dashboard": dashboard,
            "catalog": CatalogService(db_path),
            "catalog_management": CatalogManagementService(db_path),
            "approvals": ApprovalGateway(self.db, self.finance, ttl_seconds=ttl_seconds),
            "shutdown": EmergencyShutdown(self.db),
            "finance": self,
            "keys": self,
            "queue": QueueService(Path(db_path).parent),
            "transfer": TransferService(
                db_path, self.finance, os.environ.get("MODEL_ROUTER_MEMORY_DIR"),
            ),
            "installer": McpInstaller(
                os.environ.get("MODEL_ROUTER_INSTALL_PROJECT_ROOT")
                or Path(__file__).resolve().parents[1],
                home=os.environ.get("MODEL_ROUTER_INSTALL_HOME"),
                appdata=os.environ.get("MODEL_ROUTER_INSTALL_APPDATA"),
                python_executable=os.environ.get("MODEL_ROUTER_PYTHON_EXECUTABLE"),
                db_path=os.environ.get("MODEL_ROUTER_INSTALL_DB_PATH") or db_path,
                memory_directory=os.environ.get("MODEL_ROUTER_MEMORY_DIR"),
                registry_directory=os.environ.get("MODEL_ROUTER_AGENT_REGISTRY_DIR"),
            ),
            "mailbox": MailboxService(
                os.environ.get("MODEL_ROUTER_AGENT_REGISTRY_DIR")
                or Path(__file__).resolve().parents[1] / "data" / "agents"
            ),
            "projects": ProjectService(
                os.environ.get("MODEL_ROUTER_INTEGRATION_DIR")
                or Path(db_path).parent / "integration"
            ),
            "employees": EmployeeService(
                os.environ.get("MODEL_ROUTER_RUNTIME_DIR")
                or Path(db_path).parent / "agents-runtime"
            ),
            "runner": RunnerService(
                db_path,
                os.environ.get("MODEL_ROUTER_RUNTIME_DIR")
                or Path(db_path).parent / "agents-runtime",
                os.environ.get("MODEL_ROUTER_RUNNER_DIR")
                or Path(db_path).parent / "agents-runner",
            ),
            "timeweb": TimewebService(db_path),
            "guardian": self,
        }

    def check(self, project_id="cliner24"):
        from src.guardian import Guardian

        return Guardian(self.services["employees"].runtime,
                        self.finance).check(project_id)

    def get_budget(self):
        return self.finance.get_budget()

    def paid_requests_state(self):
        return self.finance.paid_requests_state()

    def settings_view(self):
        return {"budget": self.get_budget(), "paid": self.paid_requests_state()}

    def set_paid_requests(self, enabled, expected_revision):
        return self.finance.set_paid_requests(enabled, expected_revision)

    def operation_status(self, operation_id):
        from src.finance import validate_identifier
        validate_identifier(operation_id, "operation_id")
        rows = self.finance.get_transaction_history(operation_id=operation_id, limit=1)
        if not rows:
            raise KeyError("operation")
        row = rows[0]
        return {key: row[key] for key in ("operation_id", "operation_type", "result_code", "financial_date_msk")}

    def _key_vault(self):
        return (os.environ.get("MODEL_ROUTER_KEY_VAULT")
                or Path(self.db.db_path).parent / "key-vault")

    def import_key(self, provider_id, value, replace=False):
        """Owner-panel key import. Only metadata is returned."""
        from src.finance import validate_identifier
        from src.key_import import store_provider_key_value
        validate_identifier(provider_id, "provider_id")
        if type(replace) is not bool:
            raise ValueError("invalid replace flag")
        return store_provider_key_value(self.db.db_path, self._key_vault(),
                                        provider_id, value, replace=replace)

    def delete_key(self, provider_id):
        """Owner-panel key deletion. Only metadata is returned."""
        from src.finance import validate_identifier
        from src.key_import import delete_provider_key
        validate_identifier(provider_id, "provider_id")
        return delete_provider_key(self.db.db_path, self._key_vault(), provider_id)

    def key_storage_status(self):
        """DPAPI diagnostics only; no key or ciphertext is returned."""
        from src.secret_store import SecretStore
        vault = Path(self._key_vault())
        store = SecretStore(db=self.db, directory=vault)
        available = store.is_available()
        probed = False
        if available:
            try:
                probed = store.selftest()
            except Exception:
                probed = False
        check_path = vault if vault.exists() else vault.parent
        writable = False
        try:
            writable = os.access(check_path, os.W_OK)
        except OSError:
            writable = False
        return {"backend": store.backend,
                "dpapi_available": available, "dpapi_selftest": probed,
                "selftest": probed,
                "vault_exists": vault.is_dir(), "vault_writable": writable,
                "vault_path": str(vault)}

    def provider_key_status(self, provider_id):
        from src.finance import validate_identifier
        validate_identifier(provider_id, "provider_id")
        with closing(self.db.connect()) as conn:
            row = conn.execute(
                """SELECT p.provider_id, p.name, k.provider_id IS NOT NULL AS registered
                   FROM providers p LEFT JOIN provider_api_keys k USING (provider_id)
                   WHERE p.provider_id=?""", (provider_id,)
            ).fetchone()
        if row is None:
            raise KeyError("provider")
        return dict(row)

    def set_daily_limit(self, day, expected_limit, new_limit):
        if (type(day) is not str or date.fromisoformat(day).isoformat() != day
                or type(expected_limit) is not int or type(new_limit) is not int
                or not 0 <= new_limit <= 110000):
            raise ValueError("Invalid limit")
        with self.db.transaction() as conn:
            budget, now = self.finance._budget_snapshot(conn)
            if (budget["financial_date_msk"] != day or budget["limit_kopecks"] != expected_limit
                    or budget["financial_lock_active"] or budget["clock_rollback_detected"]
                    or new_limit < budget["spent_kopecks"] + budget["reserved_kopecks"]):
                raise CatalogConflictError("Limit unavailable")
            stamp = now.isoformat()
            conn.execute(
                """INSERT INTO daily_budget(financial_date_msk,limit_kopecks,updated_at_utc)
                   VALUES (?,?,?) ON CONFLICT(financial_date_msk) DO UPDATE SET
                   limit_kopecks=excluded.limit_kopecks,updated_at_utc=excluded.updated_at_utc""",
                (day, new_limit, stamp),
            )
            conn.execute(
                "UPDATE max_recorded_financial_date SET max_financial_date_msk=?, max_recorded_utc=? WHERE id=1",
                (day, stamp),
            )
            conn.execute(
                """INSERT INTO audit_events(event_id,actor,action,entity_type,entity_id,amount_kopecks,
                   result,financial_date_msk,created_at_utc)
                   VALUES (?,'owner','daily_limit_set','budget',?,?,'success',?,?)""",
                (uuid4().hex, day, new_limit, day, stamp),
            )
        return {"limit_kopecks": new_limit, "financial_date_msk": day}

    def _claim_nonce(self, nonce, method):
        # Commit before performing a mutation. Ambiguous failures are never retried with this nonce.
        with self.db.transaction() as conn:
            now = self.db._now_utc()
            inserted = conn.execute(
                """INSERT INTO audit_events(event_id,actor,action,entity_type,entity_id,
                   result,financial_date_msk,created_at_utc)
                   VALUES (?,'owner','owner_ipc_claim','owner_command',?,'success',?,?)
                   ON CONFLICT(event_id) DO NOTHING""",
                ("owner-ipc-" + nonce, method, self.db._moscow_date_from_utc(now), now.isoformat()),
            )
            return inserted.rowcount == 1

    def handle_packet(self, packet):
        try:
            request = _decode(packet, _REQUEST_LIMIT)
            if type(request) is not dict or set(request) != {"v", "nonce", "issued", "group", "method", "args", "kwargs"}:
                return None
            nonce, issued = request["nonce"], request["issued"]
            if (type(request["v"]) is not int or request["v"] != 1 or type(nonce) is not str
                    or not re.fullmatch(r"[0-9a-f]{32}", nonce) or type(issued) is not int
                    or abs(time.time() - issued) > 60):
                return None
            group, method, args, kwargs = (request[key] for key in ("group", "method", "args", "kwargs"))
            if type(group) is not str or type(method) is not str:
                return None
            writing = method in _WRITE.get(group, set())
            if not writing and method not in _READ.get(group, set()):
                raise ValueError("Invalid owner method")
            if (type(args) is not list or type(kwargs) is not dict or len(args) + len(kwargs) > 20
                    or not all(_arg(value) for value in [*args, *kwargs.values()])):
                raise ValueError("Invalid owner parameters")
            command = getattr(self.services[group], method)
            inspect.signature(command).bind(*args, **kwargs)
            if group == "shutdown" and writing and (
                len(args) + len(kwargs) != 1 or type((args or list(kwargs.values()))[0]) is not int
            ):
                raise ValueError("Emergency revision required")
            if writing and not self._claim_nonce(nonce, method):
                raise CatalogConflictError("Owner request was already claimed")
            response = _encode(dict(v=1, nonce=nonce, ok=True, value=command(*args, **kwargs)))
            if len(response) <= _LIMIT:
                return response
            raise OwnerChannelUnavailable("Response too large")
        except Exception as error:
            if not isinstance(locals().get("nonce"), str):
                return None
            code = type(error).__name__
            return _encode(dict(v=1, nonce=nonce, ok=False, value=code if code in _ERRORS else "unavailable"))


def _owner_name(name):
    if type(name) is not str or not re.fullmatch(r"model-router-owner-[0-9a-f]{32}", name):
        raise ValueError("Invalid owner channel")
    return name


def owner_transport(name, trusted_process_handle):
    from src.executor_ipc import call_verified_executor
    name = _owner_name(name)
    return lambda packet: call_verified_executor(name, packet, trusted_process_handle,
                                                  wait_ms=1000, response_limit=_LIMIT)


def serve_owner(name, owner_sid, db_path, ready=None, *, max_connections=100, financial_policy=None):
    from src.executor_ipc import _caller_is_authorized, _serve_pipe
    name = _owner_name(name)
    if type(max_connections) is not int or not 1 <= max_connections <= 10000:
        raise ValueError("Invalid owner connection limit")
    service = OwnerService(db_path, financial_policy=financial_policy)

    def handle(pipe, allowed, packet):
        return service.handle_packet(packet) if _caller_is_authorized(pipe, allowed) else None

    _serve_pipe(name, owner_sid, handle, ready, max_connections=max_connections)


def _owner_socket_path(path):
    from pathlib import Path
    value = Path(path)
    if not value.is_absolute() or any(ord(c) < 33 for c in str(value)):
        raise ValueError("Invalid owner socket path")
    if len(str(value).encode("utf-8")) > 100:
        raise ValueError("Owner socket path is too long")
    return value


def owner_transport_unix(path, *, timeout=2.0):
    """Owner channel over a Unix domain socket (Linux/macOS)."""
    import socket
    if not hasattr(socket, "AF_UNIX"):
        raise OwnerChannelUnavailable("Unix sockets are unavailable")
    target = _owner_socket_path(path)
    if type(timeout) not in (int, float) or not 0 < timeout <= 30:
        raise ValueError("Invalid owner socket timeout")

    def call(packet):
        if not isinstance(packet, (bytes, bytearray)) or not packet or len(packet) > _LIMIT:
            raise OwnerChannelUnavailable("Invalid owner packet")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(str(target))
            sock.sendall(bytes(packet) + b"\n")
            data = bytearray()
            while b"\n" not in data:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > _LIMIT:
                    raise OwnerChannelUnavailable("Owner response too large")
        except (OSError, ValueError) as error:
            raise OwnerChannelUnavailable("Owner controller unavailable") from error
        finally:
            sock.close()
        line, _, _rest = bytes(data).partition(b"\n")
        if not line:
            raise OwnerChannelUnavailable("Empty owner response")
        return line

    return call


def serve_owner_unix(path, db_path, ready=None, *, max_connections=100,
                     financial_policy=None):
    """Serve the owner channel over a private Unix socket.

    The socket lives in an existing directory with mode 0700 and is created
    with mode 0600. On Linux, SO_PEERCRED additionally requires the caller UID
    to match the service UID.
    """
    import socket
    import socketserver
    import struct
    if not hasattr(socket, "AF_UNIX"):
        raise ValueError("Unix sockets are unavailable")
    target = _owner_socket_path(path)
    if type(max_connections) is not int or not 1 <= max_connections <= 10000:
        raise ValueError("Invalid owner connection limit")
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(target.parent, 0o700)
    service = OwnerService(db_path, financial_policy=financial_policy)

    def peer_allowed(sock):
        if (hasattr(socket, "SO_PEERCRED")
                and hasattr(socket, "SOL_SOCKET")):
            try:
                size = struct.calcsize("3i")
                _pid, uid, _gid = struct.unpack(
                    "3i", sock.getsockopt(socket.SOL_SOCKET,
                                          socket.SO_PEERCRED, size))
                return uid == os.getuid()
            except (OSError, struct.error):
                return False
        return True

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            if not peer_allowed(self.request):
                return
            line = self.rfile.readline(_LIMIT + 1)
            if not line or len(line) > _LIMIT:
                return
            response = service.handle_packet(line.rstrip(b"\n"))
            if response:
                self.wfile.write(response + b"\n")

    class Server(socketserver.ThreadingUnixStreamServer):
        allow_reuse_address = True
        daemon_threads = True

    server = Server(str(target), Handler)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    if ready is not None:
        ready.set()
    try:
        server.serve_forever()
    finally:
        server.server_close()
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
