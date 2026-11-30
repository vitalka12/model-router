"""Import a provider API key into the local DPAPI vault.

Usage:
  python scripts/provider_key_import.py --provider deepseek
  python scripts/provider_key_import.py --provider deepseek --replace
  python scripts/provider_key_import.py --provider deepseek --status

The key is requested with a hidden prompt and is never accepted as a command
line argument, printed or sent over the network. The panel and MCP do not call
this script.
"""

import argparse
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.key_import import KeyImportError, import_provider_key, provider_key_status


DEFAULT_DATABASE = os.environ.get(
    "MODEL_ROUTER_KEY_DB",
    str(Path(__file__).resolve().parents[1] / "data" / "acceptance" / "router.sqlite3"),
)
DEFAULT_VAULT = os.environ.get(
    "MODEL_ROUTER_KEY_VAULT",
    str(Path(__file__).resolve().parents[1] / "data" / "key-vault"),
)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", required=True)
    parser.add_argument("--database", default=DEFAULT_DATABASE)
    parser.add_argument("--vault", default=DEFAULT_VAULT)
    parser.add_argument("--replace", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args(argv)

    try:
        if args.status:
            result = provider_key_status(args.database, args.vault, args.provider)
        else:
            result = import_provider_key(
                args.database, args.vault, args.provider, replace=args.replace,
            )
    except KeyImportError as error:
        print("Key import refused: " + str(error), file=sys.stderr)
        return 2
    except Exception:
        print("Key import failed", file=sys.stderr)
        return 2

    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
