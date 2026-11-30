"""Private child entry point for the isolated synthetic lab."""

import asyncio
import json
import os
from pathlib import Path
import sys
import threading

from src.trusted_launch import _BOOTSTRAP, take_ticket


def _controller(options):
    from src.controller_ipc import serve_controller
    from src.owner_ipc import serve_owner

    policy = options.get("financial_policy")
    owner_ready, executor_ready = threading.Event(), threading.Event()
    workers = (
        threading.Thread(target=serve_owner, args=(options["owner_pipe"], options["owner_sid"], options["db"], owner_ready),
                         kwargs={"financial_policy": policy}, daemon=True),
        threading.Thread(target=serve_controller,
                         args=(options["executor_pipe"], options["executor_sid"], options["db"], executor_ready),
                         kwargs={"approval_scope": options["approval"], "max_connections": 8, "financial_policy": policy,
                                 "free_scope": options.get("free_scope", False)}, daemon=True),
    )
    for worker in workers:
        worker.start()
    if not (owner_ready.wait(5) and executor_ready.wait(5)) or not all(w.is_alive() for w in workers):
        raise RuntimeError("Controller listeners did not start")
    with Path(options["ready"]).open("x", encoding="ascii") as f:
        f.write("ready")
    # Loss of either listener fails the lab closed. The launcher never restarts automatically.
    while all(worker.is_alive() for worker in workers):
        workers[0].join(0.25)
    return 1


def _owner(options, pin):
    from panel.server import HOST, PORT, create_app
    from src.owner_ipc import owner_transport
    import uvicorn

    app = create_app(password_path=options["password_path"], owner_transport=owner_transport(options["pipe"], pin))
    uvicorn.run(app, host=HOST, port=PORT, proxy_headers=False, access_log=False)
    return 0


def _executor(options, pin):
    from src.controller_ipc import controller_transport
    from src.executor_service import ExecutorService
    from src.executor_vault import ExecutorVault

    service = ExecutorService(controller_transport(options["pipe"], pin), ExecutorVault(options["vault"]))
    simulate = service.simulate_free if options.get("free_scope", False) else service.simulate
    return 0 if simulate(options["fixture"])["status"] == "simulated" else 1


async def _model_probe(options):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    root = Path(__file__).resolve().parents[2]
    bootstrap = _BOOTSTRAP.split("runpy.run_module", 1)[0] + "runpy.run_module('router_mcp.server',run_name='__main__')"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-I", "-S", "-B", "-X", "utf8", "-c", bootstrap, str(root)],
        cwd=str(root / "app"),
        env={"SystemRoot": os.environ["SystemRoot"], "PATH": os.environ["PATH"],
             "MODEL_ROUTER_DB_PATH": options["db"], "MODEL_ROUTER_MEMORY_DIR": "",
             "MODEL_ROUTER_MEMORY_WRITE_DIR": "", "MODEL_ROUTER_MEMORY_READ_TASK": "",
             "MODEL_ROUTER_MEMORY_WRITE_TASK": "", "MODEL_ROUTER_MEMORY_WRITE_ATTEMPT": ""},
    )
    async with asyncio.timeout(20):
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                names = {item.name for item in (await session.list_tools()).tools}
                forbidden = {"confirm_approval", "execute_approved_request", "set_budget", "unlock_finance"}
                status = await session.call_tool("get_router_status", {})
                result = status.structuredContent or json.loads(status.content[0].text)
                if names & forbidden or status.isError or result["paid_requests_allowed"] is not False:
                    raise RuntimeError("Unexpected MCP capability")
    with Path(options["result"]).open("x", encoding="ascii") as f:
        f.write('{"paid_requests_allowed":false,"probe":"ok"}')
    return 0


def main():
    import win32api

    if len(sys.argv) != 3:
        raise ValueError("Expected role and trusted ticket path")
    role, path = sys.argv[1:]
    ticket = take_ticket(path, role)
    options, pin = ticket["options"], ticket["pin"]
    try:
        if role == "controller":
            return _controller(options)
        if role == "owner":
            return _owner(options, pin)
        if role == "executor":
            return _executor(options, pin)
        if role == "model":
            return asyncio.run(_model_probe(options))
        raise ValueError("Invalid role")
    finally:
        if pin is not None:
            win32api.CloseHandle(pin)


if __name__ == "__main__":
    raise SystemExit(main())
