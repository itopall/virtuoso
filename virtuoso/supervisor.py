"""Independent Virtuoso supervisor process entrypoint."""

import signal
import sys
import threading
import time
from typing import Optional, Sequence

from .bootstrap import create_service, create_supervisor
from .configuration import ConfigurationError, Settings
from .core.supervisor import SupervisorAlreadyRunning


def main(argv: Optional[Sequence[str]] = None) -> int:
    if argv:
        if list(argv) == ["--help"]:
            print("Usage: python -m virtuoso.supervisor")
            return 0
        print(f"Unknown supervisor arguments: {' '.join(argv)}", file=sys.stderr)
        return 2
    try:
        settings = Settings.from_environment()
        if not settings.supervisor_enabled:
            print("Virtuoso supervisor is disabled by configuration", file=sys.stderr)
            return 2
        service = create_service(settings)
        supervisor = create_supervisor(settings, service)
    except (ConfigurationError, OSError, ValueError) as error:
        print(f"Supervisor configuration failed: {error}", file=sys.stderr)
        return 2

    shutdown_requested = threading.Event()

    def request_shutdown(signum, frame) -> None:
        shutdown_requested.set()

    previous_handlers = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        previous_handlers[signum] = signal.signal(signum, request_shutdown)
    try:
        try:
            supervisor.start()
        except SupervisorAlreadyRunning as error:
            print(f"Supervisor ownership failed: {error}", file=sys.stderr)
            return 3
        print(f"Virtuoso supervisor started for {settings.projects_root}")
        while supervisor.is_running and not shutdown_requested.wait(0.25):
            pass
        if shutdown_requested.is_set():
            if not supervisor.stop():
                print("Supervisor drain timed out", file=sys.stderr)
                return 4
        if supervisor.last_error is not None:
            print(f"Supervisor stopped after error: {supervisor.last_error}", file=sys.stderr)
            return 1
        return 0
    finally:
        for signum, previous in previous_handlers.items():
            signal.signal(signum, previous)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
