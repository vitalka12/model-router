"""Issue a short-lived owner assertion from the trusted local machine.

Never expose this script or its output over the integration gateway. The token
is action-bound, project-bound, expires in at most 15 minutes and is single-use.

    python scripts/issue_owner_assertion.py --dir data/integration-owner \
      --project cliner24 --action set_budget \
      --params '{"agent_id":"anna","budget_kopecks":500}'
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.owner_assertion import OwnerAuthority  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description="Issue an owner assertion")
    parser.add_argument("--dir", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--action", required=True)
    parser.add_argument("--params", default="{}")
    parser.add_argument("--ttl", type=int, default=300)
    arguments = parser.parse_args(argv)
    try:
        params = json.loads(arguments.params)
    except ValueError:
        print("params must be JSON", file=sys.stderr)
        return 2
    authority = OwnerAuthority(arguments.dir, ttl_seconds=arguments.ttl)
    token = authority.issue(arguments.project, arguments.action, params,
                            ttl_seconds=arguments.ttl)
    print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
