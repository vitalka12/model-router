"""Launch the owner panel on loopback with the local owner controller.

This is the practical single-machine launcher. The hardened multi-SID
acceptance launcher remains src/trusted_role.py. No secret is printed.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn

from panel.server import HOST, PORT, create_app
from src.owner_ipc import OwnerService, owner_transport_unix, serve_owner_unix


def main(argv=None):
    parser = argparse.ArgumentParser(description="MODEL-ROUTER local owner panel")
    parser.add_argument("--db", required=True, help="existing router SQLite path")
    parser.add_argument("--password-path", required=True, help="argon2id owner password file")
    parser.add_argument("--owner-socket", help="Linux/macOS owner Unix socket path")
    args = parser.parse_args(argv)
    db = Path(args.db).resolve()
    password = Path(args.password_path).resolve()
    if not db.is_file():
        print("ERROR: database not found:", db, file=sys.stderr)
        return 2
    if not password.is_file():
        print("ERROR: owner password hash not found:", password, file=sys.stderr)
        return 2
    owner_transport = None
    if args.owner_socket:
        import threading
        ready = threading.Event()
        thread = threading.Thread(
            target=serve_owner_unix,
            args=(args.owner_socket, str(db), ready),
            daemon=True,
        )
        thread.start()
        if not ready.wait(10):
            print("ERROR: owner Unix socket did not start", file=sys.stderr)
            return 2
        owner_transport = owner_transport_unix(args.owner_socket)
    else:
        owner_transport = OwnerService(str(db)).handle_packet
    app = create_app(password_path=str(password),
                     owner_transport=owner_transport)
    print(f"MODEL-ROUTER panel: http://{HOST}:{PORT}", file=sys.stderr)
    uvicorn.run(app, host=HOST, port=PORT, proxy_headers=False,
                server_header=False, access_log=False, workers=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
