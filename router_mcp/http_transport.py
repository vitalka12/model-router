"""Streamable HTTP transport for the MODEL-ROUTER MCP server.

The adapter is loopback-only. It reuses the official FastMCP Streamable HTTP
application, so the same tools, schemas and JSON-RPC session handling are used
as over STDIO.
"""

from __future__ import annotations

LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


class HttpTransportError(ValueError):
    pass


def configure(mcp, *, host="127.0.0.1", port=8766, path="/mcp", stateless_http=False):
    if host not in LOOPBACK:
        raise HttpTransportError("streamable HTTP is loopback-only")
    if type(port) is not int or not 0 <= port <= 65535:
        raise HttpTransportError("invalid port")
    if not isinstance(path, str) or not path.startswith("/") or "\\" in path:
        raise HttpTransportError("invalid path")
    mcp.settings.host = host
    mcp.settings.port = port
    mcp.settings.streamable_http_path = path
    mcp.settings.stateless_http = bool(stateless_http)
    return mcp


def streamable_http_app(mcp, **options):
    return configure(mcp, **options).streamable_http_app()


def run_streamable_http(mcp, **options):
    configure(mcp, **options)
    mcp.run(transport="streamable-http")


def start_server(mcp, *, host="127.0.0.1", port=0, log_level="warning"):
    """Create a uvicorn server bound to loopback; caller starts it."""
    import uvicorn
    app = streamable_http_app(mcp, host=host, port=port)
    return uvicorn.Server(uvicorn.Config(app, host=host, port=port,
                                         log_level=log_level, lifespan="on"))
