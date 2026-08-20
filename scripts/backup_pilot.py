#!/usr/bin/env python3
"""Create or verify an operator-invoked transparent pilot backup."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.configuration import Settings
from virtuoso.pilot_operations import PilotBackupManager, PilotOperationError


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    create = sub.add_parser("create")
    create.add_argument("--destination", type=Path, required=True)
    create.add_argument("--project", action="append", dest="projects")
    create.add_argument("--include-config", action="append", type=Path, default=[])
    verify = sub.add_parser("verify")
    verify.add_argument("backup", type=Path)
    verify.add_argument("--no-record", action="store_true")
    args = parser.parse_args(argv)
    settings = Settings.from_environment()
    manager = PilotBackupManager(projects_root=settings.projects_root, repository_root=settings.repository_root)
    try:
        if args.action == "create":
            result = {"backup": str(manager.create_backup(args.destination, projects=args.projects, config_paths=args.include_config)), "result": "created"}
        else:
            result = manager.verify_backup(args.backup, record=not args.no_record).to_dict()
    except (OSError, ValueError, PilotOperationError) as error:
        print(f"Pilot backup operation failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
