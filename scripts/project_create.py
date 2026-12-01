"""Create or rotate a signed integration project (owner-side, no network).

Run on the host that owns MODEL-ROUTER's integration directory, for example:

  python scripts/project_create.py --integration-dir data/integration \
      --project-id cliner24 --name "CLINER24.RU" \
      --scopes status.read,catalog.read,route.estimate,task.create,task.read,task.claim,task.result,task.delegate,employee.manage,analytics.read,tool.claim,tool.result

The service secret is printed once to stdout so the owner can put it into the
calling project's protected environment (for CLINER24:
``sudo bash deploy/secret.sh set MODEL_ROUTER_SECRET``). The secret is never
sent to a provider, an MCP tool or a browser. Use ``--status`` to list projects
without secrets and ``--rotate`` to replace a leaked secret.
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.integration_gateway import GatewayError  # noqa: E402
from src.project_service import ProjectService  # noqa: E402


def _items(value):
    return tuple(item.strip() for item in (value or "").split(",") if item.strip())


def main(argv=None):
    parser = argparse.ArgumentParser(description="MODEL-ROUTER integration projects")
    parser.add_argument("--integration-dir", required=True)
    parser.add_argument("--project-id")
    parser.add_argument("--name")
    parser.add_argument("--scopes", default="")
    parser.add_argument("--tools", default="")
    parser.add_argument("--models", default="")
    parser.add_argument("--agents", default="")
    parser.add_argument("--budget-kopecks", type=int, default=0)
    parser.add_argument("--memory-scope", default="")
    parser.add_argument("--rotate", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args(argv)

    try:
        service = ProjectService(args.integration_dir)
        if args.status:
            print(json.dumps(service.status(), ensure_ascii=False, sort_keys=True))
            return 0
        if not args.project_id:
            parser.error("--project-id is required unless --status is used")
        if args.budget_kopecks < 0:
            parser.error("--budget-kopecks must be non-negative")
        if args.rotate:
            result = service.rotate(args.project_id)
        else:
            if not args.name:
                parser.error("--name is required when creating a project")
            result = service.create(
                args.project_id, args.name,
                scopes=_items(args.scopes), tools=_items(args.tools),
                models=_items(args.models), agents=_items(args.agents),
                budget_kopecks=args.budget_kopecks,
                memory_scope=args.memory_scope,
            )
    except GatewayError as error:
        print("Project refused: " + str(error), file=sys.stderr)
        return 2
    except Exception:
        print("Project operation failed", file=sys.stderr)
        return 2

    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    print("Секрет показан один раз. Сохраните его в защищённом окружении "
          "внешнего проекта и не передавайте в браузер, MCP или чат.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
