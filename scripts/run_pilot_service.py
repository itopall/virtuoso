#!/usr/bin/env python3
"""Systemd-friendly supervisor/Web launcher without runtime package installs."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.configuration import Settings


def main() -> int:
    application_root = Path(__file__).resolve().parents[1]
    child_environment = dict(os.environ)
    child_environment["VIRTUOSO_REPOSITORY_ROOT"] = str(application_root)
    settings = Settings.from_environment(child_environment)
    commands = []
    if settings.supervisor_enabled:
        commands.append((sys.executable, "-m", "virtuoso.supervisor"))
    commands.append((sys.executable, str(application_root / "server.py")))
    children = [
        subprocess.Popen(
            command, cwd=application_root, env=child_environment, shell=False
        )
        for command in commands
    ]
    stopping = False

    def request_stop(signum, frame):
        nonlocal stopping
        stopping = True
        for child in children:
            if child.poll() is None:
                child.terminate()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        while True:
            if stopping:
                deadline = time.monotonic() + settings.supervisor_drain_seconds + 5
                while any(child.poll() is None for child in children) and time.monotonic() < deadline:
                    time.sleep(0.1)
                return 0 if all(child.poll() is not None for child in children) else 4
            failed = next((child for child in children if child.poll() is not None), None)
            if failed is not None:
                request_stop(signal.SIGTERM, None)
                return failed.returncode or 1
            time.sleep(0.25)
    finally:
        if not stopping:
            request_stop(signal.SIGTERM, None)


if __name__ == "__main__":
    raise SystemExit(main())
