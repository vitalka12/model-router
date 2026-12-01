"""Run the project-facing integration gateway (loopback HTTP or Unix socket).

The gateway never executes models and never opens the calling project's
database. It authenticates signed requests, exposes project-scoped tasks and
employees, and enforces project budgets. Owner approval remains in the panel.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agent_runtime import AgentRuntime
from src.catalog_admin import CatalogAdmin, serve as serve_catalog_admin
from src.database import DatabaseManager
from src.finance import FinanceController
from src.integration_gateway import IntegrationGateway
from src.integration_service import GatewayService
from src.integration_transport import IntegrationEndpoint, serve_http, serve_unix_socket
from src.provider_catalog import ProviderCatalog
from src.router import TaskRouter
from src.shutdown import EmergencyShutdown


def build(db_path, integration_dir, *, rate_limit=60, window_seconds=60,
          agent_dir=None):
    database = DatabaseManager(str(db_path))
    catalog = ProviderCatalog(database)
    finance = FinanceController(database, 110000)
    gateway = IntegrationGateway(integration_dir)
    gateway.initialize()
    runtime = AgentRuntime(agent_dir or (Path(integration_dir) / "agents"))
    runtime.initialize()
    service = GatewayService(
        gateway, runtime=runtime, catalog=catalog,
        router=TaskRouter(None, finance),
        shutdown=EmergencyShutdown(database))
    endpoint = IntegrationEndpoint(
        gateway, rate_limit=rate_limit, window_seconds=window_seconds)
    service.register(endpoint)
    return gateway, service, endpoint


def diagnostics(db_path, integration_dir):
    database = DatabaseManager(str(db_path))
    catalog = ProviderCatalog(database)
    gateway = IntegrationGateway(integration_dir)
    if not gateway.path.is_file():
        return {"gateway_initialized": False,
                "database_exists": Path(db_path).is_file(),
                "providers": 0, "models": 0}
    return {
        "gateway_initialized": True,
        "database_exists": Path(db_path).is_file(),
        "providers": len(catalog.list_providers()),
        "models": len(catalog.list_models()),
        "projects": len(gateway.list_projects()),
        "routes": ["/v1/status", "/v1/catalog", "/v1/route/estimate",
                   "/v1/tasks", "/v1/tasks/status", "/v1/tasks/list",
                   "/v1/tasks/claim", "/v1/tasks/result", "/v1/tasks/cancel",
                   "/v1/tasks/delegate", "/v1/employees",
                   "/v1/employees/list", "/v1/employees/revoke",
                   "/v1/analytics"],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="MODEL-ROUTER integration gateway")
    parser.add_argument("--db", required=True, help="router SQLite path")
    parser.add_argument("--integration-dir", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--unix-socket", help="Linux/macOS socket path")
    parser.add_argument("--diagnostics", action="store_true")
    parser.add_argument("--rate-limit", type=int, default=60)
    parser.add_argument("--window-seconds", type=int, default=60)
    parser.add_argument("--admin-port", type=int, default=8767,
                        help="loopback catalog admin port (0 disables)")
    parser.add_argument("--admin-token-file",
                        help="0600 file with the loopback admin bearer token")
    args = parser.parse_args(argv)
    if args.diagnostics:
        import json
        print(json.dumps(diagnostics(args.db, args.integration_dir),
                         ensure_ascii=False, indent=2))
        return 0
    gateway, service, endpoint = build(
        args.db, args.integration_dir,
        rate_limit=args.rate_limit, window_seconds=args.window_seconds,
    )
    if args.admin_token_file and args.admin_port:
        token_path = Path(args.admin_token_file).resolve()
        if os.name != "nt" and token_path.stat().st_mode & 0o077:
            print("ERROR: admin token file must be 0600", file=sys.stderr)
            return 2
        token = token_path.read_text(encoding="ascii").strip()
        admin = CatalogAdmin(args.db)
        admin_server = serve_catalog_admin(admin, args.admin_port, token)
        print(f"catalog admin: http://127.0.0.1:{admin_server.server_address[1]}",
              file=sys.stderr)
    if args.unix_socket:
        server = serve_unix_socket(endpoint, args.unix_socket)
        print("integration gateway: unix socket", args.unix_socket, file=sys.stderr)
    else:
        if args.host not in {"127.0.0.1", "::1", "localhost"}:
            print("ERROR: integration HTTP is loopback-only", file=sys.stderr)
            return 2
        server = serve_http(endpoint, host=args.host, port=args.port)
        print(f"integration gateway: http://{args.host}:{server.server_address[1]}",
              file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
