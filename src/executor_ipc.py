"""Windows-only one-request IPC prototype. The executor only simulates work."""

import base64
import binascii
import json
import re
from hashlib import sha256
from pathlib import Path

from src.approval import ApprovalGateway
from src.database import DatabaseManager
from src.finance import FinanceController
from src.secret_store import SecretStore

_MAX_PACKET = 1500000
_PIPE_CLIENT_ACCESS = 0x00100083  # SYNCHRONIZE | READ_ATTRIBUTES | READ_DATA | WRITE_DATA
_FIELDS = {
    "approval_id", "task_id", "attempt_id", "provider_id", "model_id",
    "request_base64", "amount_kopecks",
}


def _unique_object(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValueError("Duplicate field")
        values[key] = value
    return values


def _mock_result(request_bytes):
    return 0


def _caller_is_authorized(pipe, expected_sid):
    if pipe is None or expected_sid is None:
        return False
    import win32api
    import win32con
    import win32security

    try:
        win32security.ImpersonateNamedPipeClient(pipe)
        try:
            token = win32security.OpenThreadToken(win32api.GetCurrentThread(), win32con.TOKEN_QUERY, True)
            try:
                return win32security.GetTokenInformation(token, win32security.TokenUser)[0] == expected_sid
            finally:
                token.Close()
        finally:
            win32security.RevertToSelf()
    except Exception:
        return False


def _simulate(packet, gateway, vault, *, pipe=None, expected_sid=None, recover=False, mock_result=_mock_result):
    if not _caller_is_authorized(pipe, expected_sid):
        return {"status": "refused", "reason": "caller_not_authorized"}
    request = json.loads(packet, object_pairs_hook=_unique_object)
    if type(request) is not dict or request.keys() != _FIELDS:
        raise ValueError("Invalid executor request")
    if any(type(request[key]) is not str for key in _FIELDS - {"amount_kopecks"}):
        raise ValueError("Invalid executor field")
    request["request_bytes"] = base64.b64decode(request.pop("request_base64"), validate=True)
    try:
        if recover:
            gateway.finance.recover_simulations()
        reservation = gateway.reserve_simulation(**request)
    except Exception:
        return {"status": "refused", "reason": "controller_unavailable"}
    if not reservation["reserved"]:
        return {"status": "refused", "reason": reservation["reason"]}

    reservation_id = reservation["reservation_id"]
    try:
        # Validate access to the explicit test vault. No provider client is constructed.
        vault.get_secret(request["provider_id"])
    except Exception:
        gateway.finance._finish_simulation("release", reservation_id, request["approval_id"])
        return {"status": "refused", "reason": "test_key_unavailable"}

    finance = gateway.finance
    args = (reservation_id, request["approval_id"])
    try:
        claimed = finance._claim_simulation(reservation["request_id"], request["request_bytes"])
    except Exception:
        # Leave the intent for recovery if the claim's commit outcome is unknown.
        return {"status": "refused", "reason": "controller_unavailable"}
    if not claimed:
        finance._finish_simulation("release", *args)
        return {"status": "refused", "reason": "dispatch_unavailable"}
    try:
        cost = mock_result(request['request_bytes'])
        if type(cost) is not int or not 0 <= cost <= 2**63 - 1:
            raise ValueError("Unknown simulated cost")
    except Exception:
        finance._finish_simulation("mark_uncertain", *args)
        return {"status": "uncertain", "execution_allowed": False}
    result = finance._finish_simulation("settle", *args, cost=cost)
    if not result["settled"]:
        return {"status": "refused", "reason": "settlement_unavailable"}
    return {"status": "simulated", "execution_allowed": False}


def _pipe_path(pipe_name):
    if not re.fullmatch(r"model-router-(?:sim|controller|owner)-[a-f0-9]{32}", pipe_name):
        raise ValueError("Invalid pipe name")
    return "\\\\.\\pipe\\" + pipe_name


def _pipe_io(handle, payload, timeout_ms, *, reading):
    import pywintypes
    import win32event
    import win32file

    operation = pywintypes.OVERLAPPED()
    event = win32event.CreateEvent(None, True, False, None)
    operation.hEvent = event
    try:
        if reading:
            buffer = win32file.AllocateReadBuffer(payload)
            status, _ = win32file.ReadFile(handle, buffer, operation)
        else:
            status, _ = win32file.WriteFile(handle, payload, operation)
        if status == 997:  # ERROR_IO_PENDING
            if win32event.WaitForSingleObject(event, timeout_ms) != win32event.WAIT_OBJECT_0:
                win32file.CancelIo(handle)
                try:
                    win32file.GetOverlappedResult(handle, operation, True)
                except pywintypes.error:
                    pass
                raise TimeoutError("Local IPC deadline expired")
        elif status:
            raise pywintypes.error(status, "named pipe", "Local IPC operation failed")
        count = win32file.GetOverlappedResult(handle, operation, False)
        return bytes(buffer[:count]) if reading else count
    finally:
        event.Close()


def call_verified_executor(pipe_name, packet, trusted_process_handle, *, wait_ms=0, timeout_ms=5000, response_limit=4096):
    """Send only to the executor process pinned by the trusted launcher."""
    import pywintypes
    import win32event
    import win32file
    import win32pipe
    import win32process

    path = _pipe_path(pipe_name)
    if not isinstance(packet, bytes) or not 1 <= len(packet) <= _MAX_PACKET:
        raise ValueError("Invalid executor packet")
    expected_pid = win32process.GetProcessId(trusted_process_handle)
    if win32event.WaitForSingleObject(trusted_process_handle, 0) != win32event.WAIT_TIMEOUT:
        raise PermissionError("Executor identity unavailable")
    try:
        client = win32file.CreateFile(path, _PIPE_CLIENT_ACCESS, 0, None, 3, 0x40110000, None)
    except pywintypes.error as error:
        if not wait_ms or error.winerror != 231:  # ERROR_PIPE_BUSY
            raise
        # Retry opening the pipe only. A request is never resent after writing.
        win32pipe.WaitNamedPipe(path, wait_ms)
        client = win32file.CreateFile(path, _PIPE_CLIENT_ACCESS, 0, None, 3, 0x40110000, None)
    try:
        if (win32pipe.GetNamedPipeServerProcessId(client) != expected_pid
                or win32event.WaitForSingleObject(trusted_process_handle, 0) != win32event.WAIT_TIMEOUT):
            raise PermissionError("Executor identity mismatch")
        _pipe_io(client, packet, timeout_ms, reading=False)
        return _pipe_io(client, response_limit, timeout_ms, reading=True)
    finally:
        client.Close()


def _serve_pipe(pipe_name, caller_sid, handler, ready, *, max_connections=1, timeout_ms=5000):
    import pywintypes
    import win32file
    import win32pipe
    import win32security

    path = _pipe_path(pipe_name)
    allowed = win32security.ConvertStringSidToSid(caller_sid)
    descriptor = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"D:P(A;;0x{_PIPE_CLIENT_ACCESS:08x};;;{win32security.ConvertSidToStringSid(allowed)})",
        win32security.SDDL_REVISION_1,
    )
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = descriptor
    handle = win32pipe.CreateNamedPipe(
        path,
        win32pipe.PIPE_ACCESS_DUPLEX | 0x40080000,  # FILE_FLAG_FIRST_PIPE_INSTANCE
        win32pipe.PIPE_TYPE_MESSAGE | win32pipe.PIPE_READMODE_MESSAGE |
        win32pipe.PIPE_WAIT | win32pipe.PIPE_REJECT_REMOTE_CLIENTS,
        1, 4096, _MAX_PACKET, 1000, attributes,
    )
    try:
        if ready is not None:
            ready.set()
        for _ in range(max_connections):
            import win32event

            connection = pywintypes.OVERLAPPED()
            event = win32event.CreateEvent(None, True, False, None)
            connection.hEvent = event
            try:
                try:
                    status = win32pipe.ConnectNamedPipe(handle, connection)
                except pywintypes.error as error:
                    if error.winerror != 535:  # ERROR_PIPE_CONNECTED
                        raise
                else:
                    if status == 997:
                        win32file.GetOverlappedResult(handle, connection, True)
            finally:
                event.Close()

            try:
                packet = _pipe_io(handle, _MAX_PACKET, timeout_ms, reading=True)
                response = handler(handle, allowed, packet)
                if response is not None:
                    _pipe_io(handle, response, timeout_ms, reading=False)
                    # Wait briefly for the client to consume the response and close.
                    _pipe_io(handle, 1, timeout_ms, reading=True)
            except TimeoutError:
                pass
            except pywintypes.error as error:
                if error.winerror not in {109, 232, 233, 234}:
                    raise
            finally:
                try:
                    win32pipe.DisconnectNamedPipe(handle)
                except pywintypes.error as error:
                    if error.winerror != 233:
                        raise
    finally:
        handle.Close()


def serve_once(pipe_name, caller_sid, db_path, vault_directory, ready=None):
    """Serve one authenticated local simulation request and exit."""
    import win32event

    if not pipe_name.startswith("model-router-sim-"):
        raise ValueError("Invalid executor pipe name")

    def handle_packet(handle, allowed, packet):
        try:
            db = DatabaseManager(str(db_path))
            finance = FinanceController(db, 110000)
            gateway = ApprovalGateway(db, finance)
            # Serialize recovery and dispatch among prototype workers for this DB.
            db_identity = sha256(str(Path(db_path).resolve()).casefold().encode()).hexdigest()
            mutex = win32event.CreateMutex(None, False, "Local\\MODEL-ROUTER-simulation-" + db_identity)
            try:
                acquired = win32event.WaitForSingleObject(mutex, 1000)
                if acquired not in {0, 128}:  # WAIT_OBJECT_0, WAIT_ABANDONED
                    response = {"status": "refused", "reason": "executor_busy"}
                else:
                    try:
                        response = _simulate(
                            packet, gateway, SecretStore(db=db, directory=vault_directory),
                            pipe=handle, expected_sid=allowed, recover=True,
                        )
                    finally:
                        win32event.ReleaseMutex(mutex)
            finally:
                mutex.Close()
        except (ValueError, TypeError, KeyError, binascii.Error):
            response = {"status": "refused", "reason": "invalid_request"}
        except Exception:
            response = {"status": "refused", "reason": "controller_unavailable"}
        return json.dumps(response).encode("ascii")

    _serve_pipe(pipe_name, caller_sid, handle_packet, ready)
