#!/usr/bin/env python3
"""Read-only end-to-end verification of a controlled Virtuoso pilot host."""

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.configuration import Settings
from virtuoso.pilot_host_verification import verify_pilot_host
from virtuoso.pilot_operations import parse_env_file


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=Path("/etc/virtuoso/virtuoso.env"))
    parser.add_argument("--current-pointer", type=Path, default=Path("/opt/virtuoso-current"))
    parser.add_argument("--releases-root", type=Path, default=Path("/opt/virtuoso-releases"))
    parser.add_argument("--agent-runtime-root", type=Path, default=Path("/opt/virtuoso-agent-runtime"))
    parser.add_argument("--systemd-unit", type=Path, default=Path("/etc/systemd/system/virtuoso.service"))
    parser.add_argument("--service-user", default="virtuoso")
    parser.add_argument("--service-group", default="virtuoso")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        values = dict(os.environ)
        values.update(parse_env_file(args.env_file))
        settings = Settings.from_environment(values)
        report = verify_pilot_host(
            settings,
            current_pointer=args.current_pointer,
            releases_root=args.releases_root,
            agent_runtime_root=args.agent_runtime_root,
            systemd_unit=args.systemd_unit,
            service_user=args.service_user,
            service_group=args.service_group,
        )
    except (OSError, ValueError) as error:
        print(f"Pilot host verification failed: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"Pilot host verification: {report.status.value}")
        for check in report.checks:
            print(f"[{check.status.value}] {check.name}: {check.summary}")
    return 1 if report.status.value == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
