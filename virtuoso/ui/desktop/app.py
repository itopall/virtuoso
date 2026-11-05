"""Entry point and application initialization for Virtuoso Desktop."""

import argparse
import os
import sys
from typing import Optional

from PySide6.QtWidgets import QApplication

from .api_client import DesktopApiClient
from .main_window import VirtuosoMainWindow
from .pr_review_view import ensure_immortal_singletons


def create_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="virtuoso-desktop",
        description="Virtuoso Desktop Client (PySide6 M1a)",
    )
    parser.add_argument(
        "--server",
        default=os.environ.get("VIRTUOSO_WEB_URL", "http://127.0.0.1:8000"),
        help="Virtuoso web gateway URL (default: http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--socket",
        default=os.environ.get("VIRTUOSO_SOCKET_PATH", None),
        help="Unix Domain Socket path for local IPC (e.g. /run/user/1000/virtuoso.sock)",
    )
    parser.add_argument(
        "--project",
        default=None,
        help="Initial project slug to select",
    )
    parser.add_argument(
        "--refresh-interval",
        type=int,
        default=5000,
        help="Polling interval in milliseconds (default: 5000)",
    )
    return parser


def main(args: Optional[list] = None) -> int:
    ensure_immortal_singletons()
    parser = create_argument_parser()
    options = parser.parse_args(args)

    # Respect user/system headless environment
    if os.environ.get("QT_QPA_PLATFORM") is None and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"

    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])

    app.setApplicationName("Virtuoso Desktop")
    app.setApplicationDisplayName("Virtuoso Desktop")

    api_client = DesktopApiClient(
        base_url=options.server,
        socket_path=options.socket,
    )

    window = VirtuosoMainWindow(
        api_client=api_client,
        refresh_interval_ms=options.refresh_interval,
    )
    if options.project:
        window.selected_project = options.project

    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
