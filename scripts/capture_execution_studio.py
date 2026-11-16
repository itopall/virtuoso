"""Script to capture real screenshot of the Virtuoso Desktop V2 Live Execution Studio."""

import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from virtuoso.ui.desktop.api_client import DesktopApiClient
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow


REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_TASK_DIR = REPO_ROOT / "projects" / ".virtuoso" / "projects" / "e2e-desktop-test" / "tasks" / "task_ad83acb453da45b1bd7ebf1b27c2bff9"


def load_real_task_fixture():
    state_file = REAL_TASK_DIR / "state.json"
    state_data = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}

    attempts_data = []
    for att_file in sorted((REAL_TASK_DIR / "attempts").glob("attempt_*.json")):
        attempts_data.append(json.loads(att_file.read_text(encoding="utf-8")))

    runs_data = []
    for run_file in sorted((REAL_TASK_DIR / "runs").glob("run_*.json")):
        runs_data.append(json.loads(run_file.read_text(encoding="utf-8")))

    validations_data = []
    for val_file in sorted((REAL_TASK_DIR / "validations").glob("validation_*.json")):
        validations_data.append(json.loads(val_file.read_text(encoding="utf-8")))

    reviews_data = []
    for rev_file in sorted((REAL_TASK_DIR / "reviews").glob("review_*.json")):
        reviews_data.append(json.loads(rev_file.read_text(encoding="utf-8")))

    routings_data = []
    for rout_file in sorted((REAL_TASK_DIR / "routing").glob("routing_*.json")):
        routings_data.append(json.loads(rout_file.read_text(encoding="utf-8")))

    detail = {
        "state": state_data,
        "runs": runs_data,
        "active_pid": 164731,
        "last_heartbeat": runs_data[-1].get("heartbeat_at") if runs_data else "2026-11-05T07:16:31Z",
        "validations": validations_data,
        "reviews": reviews_data,
        "routings": routings_data,
        "workspace": {
            "workspace_id": "workspace_e146d931978f",
            "branch": "virtuoso/task/ad83acb453da/attempt-3",
            "worktree_path": ".virtuoso/worktrees/e2e-desktop-test/task_ad83acb453da",
        },
    }

    log_content_lines = []
    for att in attempts_data:
        att_num = att.get("attempt")
        ag = att.get("agent")
        log_content_lines.append(f"=== Attempt {att_num} | Agent: {ag} | Exit: {att.get('exit_code')} ===")
        if att.get("stdout"):
            log_content_lines.append(att["stdout"])
        if att.get("stderr"):
            log_content_lines.append("STDERR:")
            log_content_lines.append(att["stderr"])

    logs = {
        "task_id": state_data.get("id", "task_ad83acb453da45b1bd7ebf1b27c2bff9"),
        "project": "e2e-desktop-test",
        "total_lines": len(log_content_lines),
        "returned_lines": len(log_content_lines),
        "content": "\n".join(log_content_lines),
        "attempts": attempts_data,
    }

    return detail, logs


def capture_execution_studio():
    app = QApplication.instance() or QApplication([])

    client = MagicMock(spec=DesktopApiClient)
    client.is_uds = True
    client.socket_path = "/tmp/virtuoso_live.sock"
    client.base_url = "http://127.0.0.1:8000"
    client.health.return_value = {"status": "ok", "principal": "operator:studio"}
    client.list_projects.return_value = ["e2e-desktop-test", "calculator", "esp32-ile-rfid-takip"]

    detail, logs = load_real_task_fixture()
    task_id = detail["state"].get("id", "task_ad83acb453da45b1bd7ebf1b27c2bff9")

    client.list_tasks.return_value = [
        detail,
        {
            "id": "task_calc_01",
            "state": {"id": "task_calc_01", "project": "calculator", "status": "running", "agent": "codex", "attempt": 1},
        },
        {
            "id": "task_rfid_02",
            "state": {"id": "task_rfid_02", "project": "esp32-ile-rfid-takip", "status": "succeeded", "agent": "claude-code", "attempt": 1},
        },
    ]
    client.get_task.return_value = detail
    client.get_task_logs.return_value = logs
    client.get_project_dag.return_value = {"nodes": [], "edges": []}
    client.list_sessions.return_value = {
        "sessions": [
            {
                "session_id": "run_383f4b67545a",
                "task_id": task_id,
                "project": "e2e-desktop-test",
                "agent": "claude-code",
                "attempt": 3,
                "status": "succeeded",
                "is_active": False,
            },
            {
                "session_id": "run_a80293179241",
                "task_id": task_id,
                "project": "e2e-desktop-test",
                "agent": "codex",
                "attempt": 2,
                "status": "failed",
                "error": "quota limit",
                "is_active": False,
            },
            {
                "session_id": "run_c60674573fa9",
                "task_id": task_id,
                "project": "e2e-desktop-test",
                "agent": "claude-code",
                "attempt": 1,
                "status": "failed",
                "error": "session limit",
                "is_active": False,
            },
        ]
    }
    client.list_workspaces.return_value = []
    client.get_project_prs_and_reviews.return_value = {"pull_requests": [], "reviews": []}
    client.get_supervisor.return_value = {"status": "active", "active_runs": 1}
    client.get_outbox.return_value = {"pending_count": 0}
    client.get_workspace_diff.return_value = ""

    window = VirtuosoMainWindow(api_client=client, refresh_interval_ms=0, auto_fetch=False)
    window.resize(1440, 900)
    window.show()

    # Feed initial data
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
            "e2e-desktop-test",
            None,
            None,
            client.get_supervisor.return_value,
            client.get_outbox.return_value,
        ),
        silent=True,
    )

    # Switch to Live Execution Studio view
    window._set_active_view("execution")

    # Load task details into execution studio
    window.selected_project = "e2e-desktop-test"
    window.selected_task_id = task_id
    window.execution_view.load_task(detail, logs, "e2e-desktop-test", task_id)

    app.processEvents()

    out_dir = os.path.abspath("docs")
    os.makedirs(out_dir, exist_ok=True)

    # 1. Capture Main Execution Studio View (Terminal + Sessions + Run Details)
    out_path_1 = os.path.join(out_dir, "virtuoso_v2_execution_studio.png")
    pixmap_1 = window.grab()
    pixmap_1.save(out_path_1, "PNG")
    print(f"Execution Studio screenshot saved: {out_path_1} ({pixmap_1.width()}x{pixmap_1.height()})")

    # 2. Switch Center Tab to "⏱ Yürütme Olayları" to showcase Quota & Fallback timeline events
    window.execution_view.terminal_studio._set_stream_mode(3)
    window.execution_view.terminal_studio.btn_tab_events.setChecked(True)
    app.processEvents()

    out_path_2 = os.path.join(out_dir, "virtuoso_v2_execution_studio_events.png")
    pixmap_2 = window.grab()
    pixmap_2.save(out_path_2, "PNG")
    print(f"Execution Studio Events screenshot saved: {out_path_2} ({pixmap_2.width()}x{pixmap_2.height()})")

    # 3. Switch back to Terminal stream and resize to 1200x750 to verify responsiveness & readability
    window.execution_view.terminal_studio._set_stream_mode(0)
    window.execution_view.terminal_studio.btn_tab_combined.setChecked(True)
    window.resize(1200, 750)
    app.processEvents()

    out_path_3 = os.path.join(out_dir, "virtuoso_v2_execution_studio_1200x750.png")
    pixmap_3 = window.grab()
    pixmap_3.save(out_path_3, "PNG")
    print(f"Execution Studio 1200x750 screenshot saved: {out_path_3} ({pixmap_3.width()}x{pixmap_3.height()})")

    window.close()


if __name__ == "__main__":
    capture_execution_studio()
