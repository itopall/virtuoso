#!/usr/bin/env python3
"""Explicit human maintenance gate for quiescent pilot operations."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.bootstrap import create_service
from virtuoso.configuration import Settings


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "enter", "exit"))
    parser.add_argument("--reason", default="operator requested pilot maintenance")
    parser.add_argument("--principal", default=None)
    args = parser.parse_args(argv)
    settings = Settings.from_environment()
    service = create_service(settings, auto_vcs=False)
    principal = service.authorization.resolve_principal(args.principal or settings.web_principal)
    if args.action == "status":
        result = service.get_maintenance_state(principal=principal)
    else:
        result = service.set_maintenance_state(args.action == "enter", args.reason, principal=principal)
    print(json.dumps(result or {"enabled": False, "state": "not_initialized"}, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
