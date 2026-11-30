#!/usr/bin/env python3
"""Operator resolve for a stale non-artifact runtime issue (ADR 0033).

The record stays in issues.json, is marked resolved, is audited as
``runtime.issue_resolved`` and reopens automatically if the problem recurs.
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.bootstrap import create_service
from virtuoso.configuration import Settings


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("issue_id")
    parser.add_argument("--reason", required=True)
    parser.add_argument("--principal", default=None)
    args = parser.parse_args(argv)
    settings = Settings.from_environment()
    service = create_service(settings, auto_vcs=False)
    principal = service.authorization.resolve_principal(args.principal or settings.web_principal)
    try:
        result = service.resolve_runtime_issue(args.issue_id, principal=principal, reason=args.reason)
    except (PermissionError, ValueError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
