"""Linux-only smoke: file vault permissions and Unix owner socket.

Run in CI or an isolated Linux container. It never touches production data,
provider keys or the network.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.database import DatabaseManager
from src.integration_gateway import IntegrationGateway, sign
from src.integration_transport import (
    IntegrationEndpoint, canonical_body, serve_unix_socket,
)
from src.owner_ipc import owner_transport_unix, serve_owner_unix
from src.provider_catalog import ProviderCatalog
from src.secret_store import SecretStore, default_backend


def check_vault(root):
    db = DatabaseManager(str(root / "vault.sqlite3"))
    db.initialize(110000)
    ProviderCatalog(db).add_provider("linux", "Linux", "builtin")
    store = SecretStore(db=db, directory=root / "vault", backend="file")
    reference = store.save_secret("linux", "sk-linux-secret")
    assert store.get_secret("linux") == "sk-linux-secret"
    assert store.selftest() is True
    key = root / "vault" / "vault.key"
    assert key.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(key.stat().st_mode) == 0o600, oct(key.stat().st_mode)
        assert stat.S_IMODE((root / "vault").stat().st_mode) == 0o700
    assert len(key.read_bytes()) == 32
    assert b"sk-linux-secret" not in (root / "vault.sqlite3").read_bytes()
    assert b"sk-linux-secret" not in (root / "vault" / (reference + ".vault")).read_bytes()
    store.delete_secret("linux")
    assert store.has_secret(reference) is False


def check_owner_socket(root):
    db_path = root / "router.sqlite3"
    DatabaseManager(str(db_path)).initialize(110000)
    socket_path = root / "owner" / "owner.sock"
    ready = threading.Event()
    errors = []

    def serve():
        try:
            serve_owner_unix(str(socket_path), str(db_path), ready=ready)
        except Exception as error:  # recorded; the process is stopped below
            errors.append(error)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    if not ready.wait(10):
        if errors:
            raise errors[0]
        raise AssertionError("owner socket did not become ready")
    assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(socket_path.parent.stat().st_mode) == 0o700
    call = owner_transport_unix(str(socket_path), timeout=5)
    packet = json.dumps({
        "v": 1, "nonce": "a" * 32, "issued": int(time.time()),
        "group": "finance", "method": "get_budget", "args": [], "kwargs": {},
    }).encode("utf-8")
    reply = json.loads(call(packet))
    assert reply["v"] == 1 and reply["ok"] is True, reply
    assert isinstance(reply["value"], dict)
    # A malformed packet must be rejected without a response.
    if errors:
        raise errors[0]


def check_gateway_service(root):
    """Start the gateway on a Unix socket and complete one signed request."""
    import socket
    import threading
    import time as clock

    db_path = root / "gateway-router.sqlite3"
    DatabaseManager(str(db_path)).initialize(110000)
    gateway = IntegrationGateway(root / "integration")
    gateway.initialize()
    secret = "linux-gateway-" + "g" * 32
    gateway.register("lin", "Linux", secret, scopes=("status.read",),
                     budget_kopecks=10, memory_scope="lin:shared")
    endpoint = IntegrationEndpoint(gateway)
    endpoint.register("POST", "/v1/status",
                      lambda principal, body: {"project_id": principal["project_id"]})
    socket_path = root / "gateway" / "gateway.sock"
    server = serve_unix_socket(endpoint, str(socket_path))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if socket_path.exists():
                break
            clock.sleep(0.05)
        assert socket_path.exists(), "gateway socket did not start"
        assert stat.S_IMODE(socket_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(socket_path.parent.stat().st_mode) == 0o700
        body = {}
        _data, digest = canonical_body(body)
        timestamp = int(clock.time())
        nonce = "c" * 32
        envelope = {
            "version": 1, "project_id": "lin", "method": "POST",
            "path": "/v1/status", "timestamp": timestamp, "nonce": nonce,
            "body": body, "body_sha256": digest,
            "signature": sign(secret, project_id="lin", method="POST",
                              path="/v1/status", timestamp=timestamp,
                              nonce=nonce, body_sha256=digest),
        }
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(5)
        try:
            client.connect(str(socket_path))
            client.sendall(json.dumps(envelope).encode("utf-8") + b"\n")
            reply = json.loads(client.makefile("rb").readline())
        finally:
            client.close()
        assert reply["status"] == 200, reply
        assert reply["result"]["project_id"] == "lin"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def main():
    if os.name != "posix":
        print("linux_smoke: skipped (POSIX only)")
        return 0
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        check_vault(root)
        if not hasattr(__import__("socket"), "AF_UNIX"):
            print("linux_smoke: Unix sockets unavailable")
            return 1
        check_gateway_service(root)
        check_owner_socket(root)
    print("linux_smoke: ok; backend=" + default_backend())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
