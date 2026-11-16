"""Script to capture real screenshot of the Virtuoso Desktop V2 Modern Agent Control Center."""

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from virtuoso.ui.desktop.api_client import DesktopApiClient
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow


def capture_agent_center():
    # Use offscreen or current display
    app = QApplication.instance() or QApplication([])

    client = MagicMock(spec=DesktopApiClient)
    client.is_uds = True
    client.socket_path = "/tmp/virtuoso_live.sock"
    client.base_url = "http://127.0.0.1:8000"
    client.health.return_value = {"status": "ok", "principal": "operator:studio"}
    client.list_projects.return_value = ["e2e-desktop-test", "hikaye-anlatici-bir-mobil", "esp32-ile-rfid-takip", "calculator"]

    # Real task from e2e-desktop-test
    task_real = {
        "id": "task_ad83acb453da45b1bd7ebf1b27c2bff9",
        "title": "Factorial Math Utils Uygulaması (Claude Code & Codex Fallback)",
        "status": "succeeded",
        "agent": "claude-code",
        "attempt": 3,
        "parent_task_id": None,
        "state": {
            "id": "task_ad83acb453da45b1bd7ebf1b27c2bff9",
            "project": "e2e-desktop-test",
            "title": "Factorial Math Utils Uygulaması",
            "status": "succeeded",
            "agent": "claude-code",
            "attempt": 3,
            "created_at": "2026-11-04T19:33:52Z",
        },
        "workspace": {
            "workspace_id": "workspace_e146d931978f471f8b7e9169d89cf9a7",
            "changed_files": ["math_utils.py", "test_math_utils.py"],
            "insertions": 24,
            "deletions": 0,
        },
    }

    client.list_tasks.return_value = [task_real]
    client.get_task.return_value = task_real
    client.get_workspace_diff.return_value = ""
    client.get_project_dag.return_value = {"nodes": [], "edges": []}
    client.list_sessions.return_value = {
        "sessions": [
            {
                "session_id": "run_383f4b67545a42a79a0893350dba5474",
                "run_id": "run_383f4b67545a42a79a0893350dba5474",
                "task_id": "task_ad83acb453da45b1bd7ebf1b27c2bff9",
                "project": "e2e-desktop-test",
                "agent": "claude-code",
                "attempt": 3,
                "status": "succeeded",
                "is_active": False,
                "started_at": "2026-11-05T07:16:14Z",
                "completed_at": "2026-11-05T07:16:31Z",
                "exit_code": 0,
                "error": "",
                "workspace_id": "workspace_e146d931978f",
                "log_preview": "I added math_utils.py with factorial function. All 4 unit tests pass.",
            },
            {
                "session_id": "run_a802931792414ae292f102c4c14409e0",
                "run_id": "run_a802931792414ae292f102c4c14409e0",
                "task_id": "task_ad83acb453da45b1bd7ebf1b27c2bff9",
                "project": "e2e-desktop-test",
                "agent": "codex",
                "attempt": 2,
                "status": "failed",
                "is_active": False,
                "started_at": "2026-11-04T19:34:00Z",
                "completed_at": "2026-11-04T19:34:04Z",
                "exit_code": 1,
                "error": "nonzero_exit (usage limit)",
                "workspace_id": "workspace_530a8e4ccdd8",
                "log_preview": "ERROR: You've hit your usage limit. Upgrade to Pro... try again Nov 5th 12:13 AM.",
            },
            {
                "session_id": "run_c60674573fa944f8b496ddf13a1a8dac",
                "run_id": "run_c60674573fa944f8b496ddf13a1a8dac",
                "task_id": "task_ad83acb453da45b1bd7ebf1b27c2bff9",
                "project": "e2e-desktop-test",
                "agent": "claude-code",
                "attempt": 1,
                "status": "failed",
                "is_active": False,
                "started_at": "2026-11-04T19:33:52Z",
                "completed_at": "2026-11-04T19:34:00Z",
                "exit_code": 1,
                "error": "quota (session limit)",
                "workspace_id": "workspace_530a8e4ccdd8",
                "log_preview": "You've hit your session limit · resets 12:10am (Europe/Istanbul)",
            },
        ],
        "total": 3,
        "offset": 0,
        "limit": 50,
    }
    client.list_workspaces.return_value = []
    client.get_project_prs_and_reviews.return_value = {"pull_requests": [], "reviews": []}
    client.get_supervisor.return_value = {"status": "active", "active_runs": 0}
    client.get_outbox.return_value = {"pending_count": 0}

    window = VirtuosoMainWindow(api_client=client, refresh_interval_ms=0, auto_fetch=False)
    window.resize(1520, 960)
    window.show()

    # Feed data and trigger fetch success
    window._handle_fetch_success(
        (
            client.health.return_value,
            client.list_projects.return_value,
            client.list_tasks.return_value,
            client.get_project_dag.return_value,
            client.list_sessions.return_value,
            client.list_workspaces.return_value,
            client.get_project_prs_and_reviews.return_value,
            0,
            None,
            None,
            None,
            client.get_supervisor.return_value,
            client.get_outbox.return_value,
        ),
        silent=True,
    )

    # Switch to Agents & Sessions View
    window._set_active_view("agents")
    window.agents_view.refresh_telemetry(silent=True)

    app.processEvents()

    # Capture main window screenshot
    out_dir = os.path.abspath("docs")
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "virtuoso_v2_agent_center.png")

    pixmap = window.grab()
    pixmap.save(out_path, "PNG")
    print(f"Agent Control Center screenshot saved: {out_path} ({pixmap.width()}x{pixmap.height()})")

    # Also capture Routing & Fallback tab
    window.agents_view.tabs.setCurrentIndex(1)
    QTest.qWait(150)
    app.processEvents()
    out_path_routing = os.path.join(out_dir, "virtuoso_v2_agent_center_routing.png")
    pixmap_routing = window.grab()
    pixmap_routing.save(out_path_routing, "PNG")
    print(f"Agent Control Center (Routing & Fallback) screenshot saved: {out_path_routing} ({pixmap_routing.width()}x{pixmap_routing.height()})")

    # Also capture Token & Quota tab
    window.agents_view.tabs.setCurrentIndex(2)
    QTest.qWait(150)
    app.processEvents()
    out_path_telemetry = os.path.join(out_dir, "virtuoso_v2_agent_center_telemetry.png")
    pixmap_telemetry = window.grab()
    pixmap_telemetry.save(out_path_telemetry, "PNG")
    print(f"Agent Control Center (Telemetry & Quotas) screenshot saved: {out_path_telemetry} ({pixmap_telemetry.width()}x{pixmap_telemetry.height()})")

    # Return to sessions tab
    window.agents_view.tabs.setCurrentIndex(0)
    QTest.qWait(100)
    app.processEvents()

    window.close()


if __name__ == "__main__":
    capture_agent_center()
