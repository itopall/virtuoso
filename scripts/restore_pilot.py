#!/usr/bin/env python3
"""Restore a verified pilot backup to a new empty inspection root."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.configuration import Settings
from virtuoso.pilot_operations import PilotBackupManager, PilotOperationError


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--project", action="append", dest="projects")
    parser.add_argument("--no-record", action="store_true")
    args = parser.parse_args(argv)
    settings = Settings.from_environment()
    manager = PilotBackupManager(projects_root=settings.projects_root, repository_root=settings.repository_root)
    try:
        record = manager.restore_backup(args.backup, args.destination, projects=args.projects, record=not args.no_record)
    except (OSError, ValueError, PilotOperationError) as error:
        print(f"Pilot restore failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(record.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
