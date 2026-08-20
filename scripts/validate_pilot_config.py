#!/usr/bin/env python3
"""Validate a pilot environment and its referenced typed configuration."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.configuration import Settings
from virtuoso.pilot_operations import parse_env_file, validate_pilot_configuration


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--repository-root", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        values = dict(__import__("os").environ)
        if args.env_file:
            values.update(parse_env_file(args.env_file))
        if args.repository_root:
            values["VIRTUOSO_REPOSITORY_ROOT"] = str(args.repository_root.resolve())
        settings = Settings.from_environment(values)
        report = validate_pilot_configuration(settings)
    except (OSError, ValueError) as error:
        print(f"Pilot configuration invalid: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"Pilot configuration: {report.status.value}")
        for check in report.checks:
            print(f"[{check.status.value}] {check.name}: {check.summary}")
    return 1 if report.status.value == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
