"""Verified destination planning and mock-only HTTP exchange."""

from dataclasses import dataclass
from http.client import HTTPConnection
import socket
import ssl
from time import monotonic
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import BoundedSemaphore, Event, Lock, Thread
import json
from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit

from src.provider_adapters import AdapterConfigurationError, validate_endpoint


@dataclass(frozen=True)
class Destination:
    scheme: str
    hostname: str
    port: int
    addresses: tuple[str, ...]

    def verify_peer(self, address):
        if str(ip_address(address)) not in self.addresses:
            raise AdapterConfigurationError("Connected peer is outside the pinned DNS snapshot")


def _allowed_address(value, local):
    address = ip_address(value)
    if address.version == 6 and address.scope_id is not None:
        raise AdapterConfigurationError("Scoped provider address refused")
    if local:
        allowed = str(address) in {"127.0.0.1", "::1"}
    else:
        allowed = address.is_global and not (
            address.is_multicast or address.is_reserved or address.is_loopback
            or address.is_link_local or address.is_unspecified or address.is_private
            or (address.version == 6 and (address.ipv4_mapped or address.sixtofour or address.teredo
                                           or address in _NAT64))
        )
    if not allowed:
        raise AdapterConfigurationError("Provider address refused")
    return str(address)


_NAT64 = ip_network("64:ff9b::/96")


def plan_destination(protocol, endpoint, resolver, *, allow_local=False):
    validate_endpoint(protocol, endpoint, allow_local=allow_local)
    if protocol == "builtin":
        raise AdapterConfigurationError("Builtin models have no network destination")
    target = urlsplit(endpoint)
    host = target.hostname
    local = protocol == "ollama" and allow_local is True and host in {"localhost", "127.0.0.1", "::1"}
    port = target.port or (443 if target.scheme == "https" else 80)
    try:
        literal = ip_address(host)
    except ValueError:
        if local and host == "localhost":
            raw = ("127.0.0.1", "::1")
        else:
            raw = resolver(host, port)
    else:
        raw = (str(literal),)
    if not isinstance(raw, (tuple, list)) or not 1 <= len(raw) <= 32:
        raise AdapterConfigurationError("Invalid DNS answer set")
    try:
        if any(not isinstance(item, str) for item in raw):
            raise ValueError("Invalid IP type")
        addresses = tuple(dict.fromkeys(_allowed_address(item, local) for item in raw))
    except ValueError as error:
        raise AdapterConfigurationError("DNS answer refused") from error
    return Destination(target.scheme, host, port, addresses)


def exchange_fixture(destination, request, connect_fixture):
    """Exercise the connection contract without a socket or a provider credential."""
    connection = connect_fixture(destination.addresses[0], destination.port, destination.hostname)
    destination.verify_peer(connection.peer_address)
    status, body = connection.exchange(request)
    if type(status) is not int or not 200 <= status < 300:
        raise AdapterConfigurationError("Provider reply refused")
    if not isinstance(body, bytes) or not 1 <= len(body) <= 1048576:
        raise AdapterConfigurationError("Invalid provider reply size")
    return body


class ExchangeInterrupted(TimeoutError):
    def __init__(self, message, *, may_have_sent):
        super().__init__(message)
        self.may_have_sent = may_have_sent


class ProviderHTTPError(AdapterConfigurationError):
    def __init__(self, status, retry_after=None):
        super().__init__("Provider reply refused")
        self.status = status
        self.retry_after = retry_after


def retry_after_seconds(value, *, now=None):
    """Parse delta-seconds or an HTTP date, with a one-hour upper bound."""
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        seconds = int(value)
    else:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                return None
            seconds = (date - (now or datetime.now(timezone.utc))).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return min(3600, int(-(-seconds // 1))) if seconds >= 0 else None


_ACTIVE_EXCHANGES = BoundedSemaphore(8)


def exchange_pinned(protocol, endpoint, request, resolver, *, allow_local=False, timeout=5,
                    cancel=None, stream=False, headers=None):
    """Bound caller wait and outstanding workers, even for blocking DNS."""
    if type(timeout) not in (int, float) or not 0 < timeout <= 30:
        raise AdapterConfigurationError("Invalid HTTP timeout")
    if stream and protocol not in {"openai_responses", "openai_compatible"}:
        raise AdapterConfigurationError("Streaming protocol unavailable")
    deadline = monotonic() + timeout
    if cancel is not None and cancel.is_set():
        raise ExchangeInterrupted("Provider exchange cancelled", may_have_sent=False)
    if not _ACTIVE_EXCHANGES.acquire(blocking=False):
        raise TimeoutError("Provider exchange capacity exhausted")
    stop, done, sending = Event(), Event(), Event()
    socket_lock = Lock()
    active_socket = None
    result = []

    def publish_socket(sock):
        nonlocal active_socket
        with socket_lock:
            active_socket = sock
            if stop.is_set():
                raise TimeoutError("Provider exchange cancelled")

    def work():
        try:
            result.append((True, _exchange_pinned(
                protocol, endpoint, request, resolver, allow_local=allow_local,
                deadline=deadline, stop=stop, publish_socket=publish_socket, stream=stream,
                sending=sending, headers=headers,
            )))
        except BaseException as error:
            result.append((False, error))
        finally:
            _ACTIVE_EXCHANGES.release()
            done.set()

    try:
        Thread(target=work, daemon=True, name="model-router-transport").start()
    except BaseException:
        _ACTIVE_EXCHANGES.release()
        raise
    while True:
        seconds = deadline - monotonic()
        if seconds <= 0 or (cancel is not None and cancel.is_set()):
            stop.set()
            with socket_lock:
                sock = active_socket
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            raise ExchangeInterrupted("Provider exchange cancelled or deadline exceeded",
                                      may_have_sent=sending.is_set())
        if done.wait(seconds if cancel is None else min(seconds, 0.02)):
            if deadline <= monotonic() or (cancel is not None and cancel.is_set()):
                raise ExchangeInterrupted("Provider exchange cancelled or deadline exceeded",
                                          may_have_sent=sending.is_set())
            ok, value = result[0]
            if ok:
                return value
            if isinstance(value, TimeoutError):
                raise ExchangeInterrupted(str(value), may_have_sent=sending.is_set()) from value
            raise value


_SAFE_HEADERS = frozenset({"authorization", "content-type", "accept", "x-api-key"})


def _validated_headers(headers):
    if headers is None:
        return {}
    if not isinstance(headers, dict) or len(headers) > 8:
        raise AdapterConfigurationError("Invalid provider headers")
    result = {}
    for key, value in headers.items():
        if (not isinstance(key, str) or key.lower() not in _SAFE_HEADERS
                or not isinstance(value, str) or not 1 <= len(value) <= 8192
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
            raise AdapterConfigurationError("Invalid provider header")
        result[key] = value
    return result


def _exchange_pinned(protocol, endpoint, request, resolver, *, allow_local, deadline,
                     stop, publish_socket, stream, sending, headers=None):
    """Low-level HTTP exchange; no automatic retry and no credential logging."""
    if not isinstance(request, dict) or request.keys() != {"method", "path", "body"}:
        raise AdapterConfigurationError("Invalid HTTP request")
    path, body = request["path"], request["body"]
    if (request["method"] != "POST" or not isinstance(path, str) or not path.startswith("/")
            or path.startswith("//") or any(ord(ch) < 33 or ord(ch) > 126 or ch in "#?%\\" for ch in path)
            or any(part in {".", ".."} for part in path.split("/"))
            or not isinstance(body, bytes) or not 1 <= len(body) <= 262144
):
        raise AdapterConfigurationError("Invalid HTTP request")
    def remaining():
        seconds = deadline - monotonic()
        if stop.is_set() or seconds <= 0:
            raise TimeoutError("Provider exchange deadline exceeded")
        return seconds

    remaining()
    destination = plan_destination(protocol, endpoint, resolver, allow_local=allow_local)
    remaining()
    address = ip_address(destination.addresses[0])

    class PinnedConnection(HTTPConnection):
        def connect(self):
            sock = socket.socket(socket.AF_INET if address.version == 4 else socket.AF_INET6, socket.SOCK_STREAM)
            try:
                publish_socket(sock)
                sock.settimeout(remaining())
                target = (str(address), destination.port)
                sock.connect(target if address.version == 4 else (*target, 0, 0))
                destination.verify_peer(sock.getpeername()[0])
                if destination.scheme == "https":
                    context = ssl.create_default_context()
                    sock.settimeout(remaining())
                    sock = context.wrap_socket(sock, server_hostname=destination.hostname,
                                               do_handshake_on_connect=False)
                    publish_socket(sock)
                    sock.settimeout(remaining())
                    sock.do_handshake()
                sock.settimeout(remaining())
                self.sock = sock
            except BaseException:
                sock.close()
                raise

        def send(self, data):
            if self.sock is None:
                self.connect()
            self.sock.settimeout(remaining())
            sending.set()
            remaining()
            return super().send(data)

    connection = PinnedConnection(destination.hostname, destination.port, timeout=remaining())
    request_headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
    request_headers.update(_validated_headers(headers))
    try:
        connection.request("POST", path, body=body, headers=request_headers)
        remaining()
        if connection.sock is not None:
            connection.sock.settimeout(remaining())
        response = connection.getresponse()
        remaining()
        if not 200 <= response.status < 300:
            delay = retry_after_seconds(response.getheader("Retry-After")) if response.status in {429, 503} else None
            raise ProviderHTTPError(response.status, delay)
        if stream:
            if response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() != "text/event-stream":
                raise AdapterConfigurationError("Invalid streaming content type")
            if protocol == "openai_responses":
                reply = _read_responses_stream(response, remaining)
            else:
                reply = _read_chat_stream(response, remaining)
        else:
            reply = response.read(1048577)
        remaining()
        if response.length is not None and response.length != 0:
            raise AdapterConfigurationError("Incomplete or oversized provider reply")
        if not 1 <= len(reply) <= 1048576:
            raise AdapterConfigurationError("Invalid provider reply size")
        return reply
    finally:
        connection.close()


def _read_chat_stream(response, remaining):
    """Read a bounded OpenAI-compatible SSE body without interpreting it."""
    total = 0
    chunks = []
    while True:
        remaining()
        raw = response.readline(65538)
        remaining()
        if not raw:
            break
        total += len(raw)
        if total > 1048576 or not raw.endswith(b"\n"):
            raise AdapterConfigurationError("Streaming limit or partial line")
        chunks.append(raw)
        if raw.strip() == b"data: [DONE]":
            break
    body = b"".join(chunks)
    if b"data: [DONE]" not in body:
        raise AdapterConfigurationError("Incomplete chat stream")
    return body


def _read_responses_stream(response, remaining):
    from src.model_adapters import _reject_reply_constant, _unique_reply_object, parse_text_reply, responses_usage

    total = events = event_bytes = 0
    lines = []
    terminal = None
    while True:
        remaining()
        raw = response.readline(65538)
        remaining()
        if not raw:
            break
        total += len(raw)
        event_bytes += len(raw)
        if total > 1048576 or event_bytes > 65536 or not raw.endswith(b"\n"):
            raise AdapterConfigurationError("Streaming limit or partial line")
        try:
            line = raw.decode("utf-8").rstrip("\r\n")
            if not line:
                event_bytes = 0
                if not lines:
                    continue
                events += 1
                if events > 1024 or terminal is not None:
                    raise ValueError("Invalid event sequence")
                event = json.loads("\n".join(lines), object_pairs_hook=_unique_reply_object,
                                   parse_constant=_reject_reply_constant)
                lines.clear()
                kind = event["type"]
                if type(kind) is not str or kind in {"error", "response.failed", "response.incomplete"}:
                    raise ValueError("Unsuccessful stream")
                if kind == "response.completed":
                    terminal = json.dumps(event["response"], ensure_ascii=True, allow_nan=False).encode("ascii")
            elif line.startswith("data:"):
                lines.append(line[5:].removeprefix(" "))
            elif not line.startswith((":", "event:", "id:", "retry:")):
                raise ValueError("Unknown SSE field")
        except (ValueError, TypeError, KeyError, RecursionError) as error:
            raise AdapterConfigurationError("Invalid Responses stream") from error
    if lines or terminal is None:
        raise AdapterConfigurationError("Incomplete Responses stream")
    parse_text_reply("openai_responses", terminal)
    responses_usage(terminal)
    return terminal
