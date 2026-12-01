"""Versioned transport layer for the integration gateway.

The layer is transport-agnostic: the same envelope is used by HTTP, Unix socket
and named pipe adapters. Authorization, nonce replay protection and rate limits
stay in IntegrationGateway; this module only validates framing and dispatches.
"""

from __future__ import annotations

from hashlib import sha256
import json
import time
from uuid import uuid4

from src.integration_gateway import GatewayDenied, GatewayError, IntegrationGateway

VERSION = 1
ROUTES = {
    ("POST", "/v1/status"): "status.read",
    ("POST", "/v1/catalog"): "catalog.read",
    ("POST", "/v1/route/estimate"): "route.estimate",
    ("POST", "/v1/tasks"): "task.create",
    ("POST", "/v1/tasks/status"): "task.read",
    ("POST", "/v1/tasks/list"): "task.read",
    ("POST", "/v1/tasks/claim"): "task.claim",
    ("POST", "/v1/tasks/result"): "task.result",
    ("POST", "/v1/tasks/cancel"): "task.create",
    ("POST", "/v1/tasks/delegate"): "task.delegate",
    ("POST", "/v1/employees"): "employee.manage",
    ("POST", "/v1/employees/list"): "employee.manage",
    ("POST", "/v1/employees/revoke"): "employee.manage",
    ("POST", "/v1/memory/read"): "memory.read",
    ("POST", "/v1/analytics"): "analytics.read",
    ("POST", "/v1/tools/call"): "tool.call",
    ("POST", "/v1/tools/claim"): "tool.claim",
    ("POST", "/v1/tools/result"): "tool.result",
    ("POST", "/v1/tools/cancel"): "tool.call",
    ("POST", "/v1/admin/action"): "employee.manage",
}


def canonical_body(body):
    if not isinstance(body, dict) or len(body) > 64:
        raise GatewayError("invalid body")
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    data = encoded.encode("utf-8")
    if len(data) > 256 * 1024:
        raise GatewayError("body too large")
    return data, sha256(data).hexdigest()


class IntegrationEndpoint:
    def __init__(self, gateway, *, rate_limit=60, window_seconds=60,
                 timeout_seconds=30, clock=None):
        if not isinstance(gateway, IntegrationGateway):
            raise GatewayError("gateway required")
        for value, name, low, high in (
            (rate_limit, "rate limit", 1, 100000),
            (window_seconds, "window", 1, 3600),
            (timeout_seconds, "timeout", 1, 300),
        ):
            if type(value) is not int or not low <= value <= high:
                raise GatewayError("invalid " + name)
        self.gateway = gateway
        self.rate_limit = rate_limit
        self.window_seconds = window_seconds
        self.timeout_seconds = timeout_seconds
        self._clock = clock if callable(clock) else lambda: int(time.time())
        self._handlers = {}

    def register(self, method, path, handler):
        if (method, path) not in ROUTES:
            raise GatewayError("unsupported route")
        if not callable(handler):
            raise GatewayError("handler must be callable")
        self._handlers[(method, path)] = handler
        return self

    def status(self):
        return {
            "version": VERSION,
            "routes": sorted(path for _method, path in ROUTES),
            "rate_limit": self.rate_limit,
            "window_seconds": self.window_seconds,
            "timeout_seconds": self.timeout_seconds,
        }

    def handle(self, envelope, *, now=None):
        if not isinstance(envelope, dict):
            raise GatewayError("invalid envelope")
        required = {"version", "project_id", "method", "path", "timestamp",
                    "nonce", "body", "signature"}
        if not required <= set(envelope):
            raise GatewayError("missing envelope fields")
        if envelope["version"] != VERSION:
            raise GatewayDenied("unsupported version")
        method, path = envelope["method"], envelope["path"]
        if (method, path) not in ROUTES:
            raise GatewayDenied("unsupported route")
        body_bytes, digest = canonical_body(envelope["body"])
        if envelope.get("body_sha256") not in (None, digest):
            raise GatewayDenied("body digest mismatch")
        now = self._clock() if now is None else now
        deadline = envelope.get("deadline")
        if deadline is not None:
            if type(deadline) is not int or deadline < now:
                raise GatewayDenied("request deadline exceeded")
            if deadline - now > self.timeout_seconds:
                raise GatewayError("deadline exceeds transport timeout")
        principal = self.gateway.authorize(
            envelope["project_id"], method=method, path=path,
            timestamp=envelope["timestamp"], nonce=envelope["nonce"],
            body_sha256=digest, signature=envelope["signature"],
            required_scope=ROUTES[(method, path)],
            max_requests=self.rate_limit, window_seconds=self.window_seconds,
        )
        request_id = uuid4().hex
        handler = self._handlers.get((method, path))
        result = {"ok": True, "request_id": request_id, "version": VERSION}
        if handler is not None:
            result["result"] = handler(principal, envelope["body"])
        return result


def make_http_process(endpoint):
    """Return a pure function used by the HTTP adapter and by tests."""
    def process(headers, body):
        try:
            envelope = json.loads(body.decode("utf-8"))
        except (UnicodeError, ValueError):
            return 400, {"error": {"code": "INVALID_REQUEST"}}
        for header, field in (
            ("x-project-id", "project_id"), ("x-timestamp", "timestamp"),
            ("x-nonce", "nonce"), ("x-signature", "signature"),
            ("x-body-sha256", "body_sha256"),
        ):
            if header in headers:
                value = headers[header]
                envelope[field] = int(value) if field == "timestamp" else value
        try:
            result = endpoint.handle(envelope)
        except GatewayDenied as error:
            return 403, {"error": {"code": str(error)}}
        except GatewayError:
            return 400, {"error": {"code": "INVALID_REQUEST"}}
        return 200, result
    return process


def serve_http(endpoint, *, host="127.0.0.1", port=0):
    """Loopback-only REST adapter. Never bind a public interface."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise GatewayError("HTTP adapter is loopback-only")
    process = make_http_process(endpoint)

    class Handler(BaseHTTPRequestHandler):
        server_version = "MODEL-ROUTER/1"
        sys_version = ""

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", "-1"))
            except ValueError:
                length = -1
            if not 0 <= length <= 256 * 1024:
                self.send_response(413); self.end_headers(); return
            body = self.rfile.read(length)
            headers = {key.lower(): value for key, value in self.headers.items()}
            status, payload = process(headers, body)
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            return

    return ThreadingHTTPServer((host, port), Handler)


def serve_unix_socket(endpoint, path, *, max_requests=100):
    """Line-delimited JSON adapter for Linux/macOS.

    The parent directory is made private (0700) and the socket 0600.
    """
    import os
    import socket
    import socketserver
    from pathlib import Path
    if not hasattr(socket, "AF_UNIX"):
        raise GatewayError("Unix sockets are unavailable")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(target.parent, 0o700)
    process = make_http_process(endpoint)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            line = self.rfile.readline(256 * 1024 + 1)
            if not line or len(line) > 256 * 1024:
                return
            status, payload = process({}, line.strip())
            self.wfile.write(json.dumps({"status": status, **payload},
                                        ensure_ascii=False).encode("utf-8") + bytes([10]))

    class Server(socketserver.UnixStreamServer):
        allow_reuse_address = True

        def server_close(self):
            super().server_close()
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass

    server = Server(str(target), Handler)
    if os.name != "nt":
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    return server


def serve_named_pipe(endpoint, name, caller_sid, *, max_connections=100, ready=None):
    """Message-mode Windows named pipe adapter using the existing ACL helper."""
    from src.executor_ipc import _serve_pipe
    process = make_http_process(endpoint)

    def handler(_pipe, _allowed, packet):
        try:
            status, payload = process({}, packet)
        except Exception:
            status, payload = 400, {"error": {"code": "INVALID_REQUEST"}}
        return json.dumps({"status": status, **payload}, ensure_ascii=False).encode("utf-8")

    return _serve_pipe(name, caller_sid, handler, ready,
                       max_connections=max_connections)
