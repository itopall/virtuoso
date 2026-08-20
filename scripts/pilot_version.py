#!/usr/bin/env python3
"""Print installed or source-tree Virtuoso pilot build identity."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.configuration import Settings
from virtuoso.pilot_operations import application_identity


def main() -> int:
    settings = Settings.from_environment()
    application_root = Path(__file__).resolve().parents[1]
    print(json.dumps(
        application_identity(application_root, settings.projects_root).to_dict(),
        ensure_ascii=False, indent=2, sort_keys=True,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
