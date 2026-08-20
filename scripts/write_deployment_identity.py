#!/usr/bin/env python3
"""Installer helper: create a local non-hardware deployment identity."""

import argparse
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.core.pilot import DeploymentIdentity
from virtuoso.storage.pilot_store import PilotStateStore


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--projects-root", required=True, type=Path)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--build-file", required=True, type=Path)
    args = parser.parse_args(argv)
    record = DeploymentIdentity(
        1,
        f"deployment-{uuid.uuid4().hex}",
        "24.0-pilot",
        args.revision,
        24,
        datetime.now(timezone.utc).isoformat(),
    )
    PilotStateStore(args.projects_root).write_deployment(record)
    args.build_file.write_text(json.dumps(record.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(record.deployment_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
