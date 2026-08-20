#!/usr/bin/env python3
"""Read-only controlled-pilot host preflight."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.configuration import Settings
from virtuoso.pilot_operations import parse_env_file, run_host_preflight


def _service_is_active(unit="virtuoso.service"):
    try:
        result = subprocess.run(
            ("systemctl", "is-active", "--quiet", unit),
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--repository-root", type=Path)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--min-free-gb", type=float, default=float(os.environ.get("VIRTUOSO_PILOT_MIN_FREE_GB", "5")))
    parser.add_argument("--hard-fail-free-gb", type=float, default=1.0)
    parser.add_argument("--expected-user")
    args = parser.parse_args(argv)
    try:
        values = dict(os.environ)
        if args.env_file:
            values.update(parse_env_file(args.env_file))
        if args.repository_root:
            values["VIRTUOSO_REPOSITORY_ROOT"] = str(args.repository_root.resolve())
        settings = Settings.from_environment(values)
        report = run_host_preflight(
            settings,
            minimum_free_gb=args.min_free_gb,
            hard_fail_free_gb=args.hard_fail_free_gb,
            expected_user=args.expected_user,
            probe_web_port=True,
            web_service_running=_service_is_active(),
        )
    except (OSError, ValueError) as error:
        print(f"Pilot preflight configuration failed: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"Pilot preflight: {report.status.value}")
        for check in report.checks:
            print(f"[{check.status.value}] {check.name}: {check.summary}")
    return 1 if report.status.value == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
