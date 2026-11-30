"""Register and inspect local agents in the presence registry.

Examples:
  python scripts/agent_presence.py register --id cline-vscode --role cline --kind ide --capabilities execute,review
  python scripts/agent_presence.py list
"""

import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agent_registry import AgentRegistry


def _directory(value):
    return value or os.environ.get(
        "MODEL_ROUTER_AGENT_REGISTRY_DIR",
        str(Path(__file__).resolve().parents[1] / "data"),
    )


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    register = sub.add_parser("register")
    register.add_argument("--id", required=True)
    register.add_argument("--role", required=True)
    register.add_argument("--kind", required=True)
    register.add_argument("--capabilities", default="")
    register.add_argument("--pid", type=int, default=None)
    register.add_argument("--transport", default="stdio")
    register.add_argument("--db-path", default=None)
    register.add_argument("--ttl", type=int, default=3600)

    heartbeat = sub.add_parser("heartbeat")
    heartbeat.add_argument("--id", required=True)
    heartbeat.add_argument("--ttl", type=int, default=None)

    remove = sub.add_parser("unregister")
    remove.add_argument("--id", required=True)

    sub.add_parser("list")
    args = parser.parse_args(argv)

    registry = AgentRegistry(_directory(args.directory))
    if args.command != "list":
        registry.initialize()

    if args.command == "register":
        capabilities = tuple(
            item for item in args.capabilities.split(",") if item
        )
        value = registry.register(
            args.id, args.role, args.kind, capabilities=capabilities,
            pid=args.pid, transport=args.transport, db_path=args.db_path,
            ttl_seconds=args.ttl,
        )
    elif args.command == "heartbeat":
        value = registry.heartbeat(args.id, ttl_seconds=args.ttl)
    elif args.command == "unregister":
        value = {"unregistered": registry.unregister(args.id)}
    else:
        value = {"agents": registry.list_agents(), "summary": registry.summary()}
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
