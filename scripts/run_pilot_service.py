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


def _terminate(child) -> None:
    if child is not None and child.poll() is None:
        child.terminate()


def _wait(child, timeout_seconds: float) -> bool:
    if child is None or child.poll() is not None:
        return True
    try:
        child.wait(timeout=max(0.0, timeout_seconds))
        return True
    except subprocess.TimeoutExpired:
        return False


def _shutdown_children(supervisor, server, settings) -> bool:
    # The supervisor owns agent processes. Give it the first signal and enough
    # time to stop claims, cancel its tracked child tree, and finalize evidence.
    _terminate(supervisor)
    supervisor_stopped = _wait(
        supervisor,
        settings.supervisor_drain_seconds + settings.cancel_grace_seconds + 2,
    )
    # Keep the read-only Web process available during drain, then stop it.
    _terminate(server)
    server_stopped = _wait(server, 5)
    return supervisor_stopped and server_stopped


def main() -> int:
    application_root = Path(__file__).resolve().parents[1]
    child_environment = dict(os.environ)
    child_environment["VIRTUOSO_REPOSITORY_ROOT"] = str(application_root)
    settings = Settings.from_environment(child_environment)
    supervisor = None
    if settings.supervisor_enabled:
        supervisor = subprocess.Popen(
            (sys.executable, "-m", "virtuoso.supervisor"),
            cwd=application_root,
            env=child_environment,
            shell=False,
        )
    server = subprocess.Popen(
        (sys.executable, str(application_root / "server.py")),
        cwd=application_root,
        env=child_environment,
        shell=False,
    )
    children = tuple(child for child in (supervisor, server) if child is not None)
    stopping = False
    shutdown_complete = False
    shutdown_attempted = False

    def request_stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        while True:
            if stopping:
                shutdown_attempted = True
                shutdown_complete = _shutdown_children(
                    supervisor, server, settings
                )
                return 0 if shutdown_complete else 4
            failed = next((child for child in children if child.poll() is not None), None)
            if failed is not None:
                shutdown_attempted = True
                shutdown_complete = _shutdown_children(
                    supervisor, server, settings
                )
                return failed.returncode or 1
            time.sleep(0.25)
    finally:
        if not shutdown_attempted:
            _shutdown_children(supervisor, server, settings)


if __name__ == "__main__":
    raise SystemExit(main())
