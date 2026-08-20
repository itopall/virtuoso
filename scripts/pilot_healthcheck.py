#!/usr/bin/env python3
"""Report distinct pilot liveness, readiness, and health views."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.bootstrap import create_service
from virtuoso.configuration import Settings
from virtuoso.pilot_operations import run_host_preflight, validate_pilot_configuration


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("liveness", "readiness", "health"), default="readiness")
    parser.add_argument("--principal")
    args = parser.parse_args(argv)
    settings = Settings.from_environment()
    service = create_service(settings, auto_vcs=False)
    principal = service.authorization.resolve_principal(args.principal or settings.web_principal)
    preflight = run_host_preflight(settings)
    configuration = validate_pilot_configuration(settings)
    report = service.get_pilot_readiness_report(
        principal=principal, preflight=preflight, configuration=configuration
    )
    if args.mode == "health":
        payload = report["health"]
        exit_code = 1 if payload["status"] == "operator_attention" else 0
    elif args.mode == "liveness":
        payload = {"schema_version": 1, "liveness": report["liveness"]}
        exit_code = 0 if report["liveness"] else 1
    else:
        payload = report
        exit_code = 0 if report["readiness"] else 1
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
