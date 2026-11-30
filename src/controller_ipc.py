"""Local Windows named-pipe transport for the synthetic controller."""

from src.approval import ApprovalGateway
from src.controller_service import ControllerService
from src.database import DatabaseManager
from src.executor_ipc import _caller_is_authorized, _serve_pipe, call_verified_executor
from src.finance import FinanceController
from src.ipc_protocol import ProtocolError, validate_identifier


def _controller_name(pipe_name):
    if not isinstance(pipe_name, str) or not pipe_name.startswith("model-router-controller-"):
        raise ValueError("Invalid controller pipe name")
    return pipe_name


def controller_transport(pipe_name, trusted_process_handle):
    """Use a process handle supplied by trusted launch code, never by a packet."""
    name = _controller_name(pipe_name)

    def exchange(packet):
        return call_verified_executor(name, packet, trusted_process_handle, wait_ms=1000)

    return exchange


def serve_controller(pipe_name, executor_sid, db_path, ready=None, *, approval_scope, max_connections=1, recover=False, timeout_ms=5000, financial_policy=None, free_scope=False):
    """Serve a bounded number of local exchanges. Never initialize a database."""
    name = _controller_name(pipe_name)
    if type(max_connections) is not int or not 1 <= max_connections <= 100:
        raise ValueError("Invalid connection limit")
    validate_identifier(approval_scope)
    db = DatabaseManager(str(db_path))
    finance = FinanceController(db, 110000, financial_policy=financial_policy)
    if type(free_scope) is not bool or (free_scope and financial_policy is None):
        raise ValueError("Free channel requires trusted financial policy")
    service = ControllerService(ApprovalGateway(db, finance), approval_scope=approval_scope, free_scope=free_scope)
    if recover:
        if free_scope:
            service.free.recover(approval_scope)
        else:
            finance.recover_simulations(approval_scope=approval_scope)

    def handle_packet(pipe, allowed, packet):
        if not _caller_is_authorized(pipe, allowed):
            return None
        try:
            return service.handle_packet(packet)
        except ProtocolError:
            return None

    _serve_pipe(name, executor_sid, handle_packet, ready, max_connections=max_connections, timeout_ms=timeout_ms)
