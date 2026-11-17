"""Visual verification script for Virtuoso Desktop V2 layout at 1366x768, 1440x900, and 1920x1080."""

import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from virtuoso.ui.desktop.api_client import DesktopApiClient
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow

REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_TASK_DIR = REPO_ROOT / "projects" / ".virtuoso" / "projects" / "e2e-desktop-test" / "tasks" / "task_ad83acb453da45b1bd7ebf1b27c2bff9"


def load_real_task_fixture():
    state_file = REAL_TASK_DIR / "state.json"
    state_data = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}

    attempts_data = []
    if (REAL_TASK_DIR / "attempts").exists():
        for att_file in sorted((REAL_TASK_DIR / "attempts").glob("attempt_*.json")):
            attempts_data.append(json.loads(att_file.read_text(encoding="utf-8")))

    runs_data = []
    if (REAL_TASK_DIR / "runs").exists():
        for run_file in sorted((REAL_TASK_DIR / "runs").glob("run_*.json")):
            runs_data.append(json.loads(run_file.read_text(encoding="utf-8")))

    validations_data = []
    if (REAL_TASK_DIR / "validations").exists():
        for val_file in sorted((REAL_TASK_DIR / "validations").glob("validation_*.json")):
            validations_data.append(json.loads(val_file.read_text(encoding="utf-8")))

    reviews_data = []
    if (REAL_TASK_DIR / "reviews").exists():
        for rev_file in sorted((REAL_TASK_DIR / "reviews").glob("review_*.json")):
            reviews_data.append(json.loads(rev_file.read_text(encoding="utf-8")))

    routings_data = []
    if (REAL_TASK_DIR / "routing").exists():
        for rout_file in sorted((REAL_TASK_DIR / "routing").glob("routing_*.json")):
            routings_data.append(json.loads(rout_file.read_text(encoding="utf-8")))

    task_id = state_data.get("id", "task_ad83acb453da45b1bd7ebf1b27c2bff9")
    detail = {
        "id": task_id,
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
        "task_id": task_id,
        "project": "e2e-desktop-test",
        "total_lines": len(log_content_lines),
        "returned_lines": len(log_content_lines),
        "content": "\n".join(log_content_lines),
        "attempts": attempts_data,
    }

    return detail, logs


def create_configured_window(client):
    win = VirtuosoMainWindow(api_client=client, refresh_interval_ms=0, auto_fetch=False)
    return win


def run_visual_verification():
    app = QApplication.instance() or QApplication(sys.argv[:1])

    detail, logs = load_real_task_fixture()
    task_id = detail["state"].get("id", "task_ad83acb453da45b1bd7ebf1b27c2bff9")

    client = MagicMock(spec=DesktopApiClient)
    client.is_uds = True
    client.socket_path = "/tmp/virtuoso_live.sock"
    client.base_url = "http://127.0.0.1:8000"
    client.health.return_value = {"status": "ok", "principal": "operator:studio"}
    client.list_projects.return_value = ["e2e-desktop-test", "calculator", "mini-stok-yonetim-sistemi"]

    task_calc = {
        "id": "task_calc_01",
        "state": {
            "id": "task_calc_01",
            "project": "calculator",
            "status": "running",
            "agent": "codex",
            "attempt": 1,
            "created_at": "2026-11-16T10:00:00Z",
        },
    }
    task_stok = {
        "id": "task_stok_02",
        "state": {
            "id": "task_stok_02",
            "project": "mini-stok-yonetim-sistemi",
            "status": "succeeded",
            "agent": "claude-code",
            "attempt": 1,
            "created_at": "2026-11-16T11:00:00Z",
        },
    }

    client.list_tasks.return_value = [detail, task_calc, task_stok]
    client.get_task.return_value = detail
    client.get_task_logs.return_value = logs
    client.get_project_dag.return_value = {
        "nodes": [
            {"id": "task_init", "title": "Repo Setup & Initial Config", "status": "succeeded", "agent": "claude-code"},
            {"id": task_id, "title": "Factorial Math Utils Implementation", "status": "succeeded", "agent": "claude-code"},
            {"id": "task_docs", "title": "Documentation & Publish", "status": "queued", "agent": "auto"},
        ],
        "edges": [
            {"from": "task_init", "to": task_id},
            {"from": task_id, "to": "task_docs"},
        ],
    }
    client.list_sessions.return_value = {
        "sessions": [
            {
                "session_id": "run_383f4b67545a",
                "run_id": "run_383f4b67545a",
                "task_id": task_id,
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
                "log_preview": "Added math_utils.py. All 4 unit tests pass.",
            },
            {
                "session_id": "run_a80293179241",
                "run_id": "run_a80293179241",
                "task_id": task_id,
                "project": "e2e-desktop-test",
                "agent": "codex",
                "attempt": 2,
                "status": "failed",
                "is_active": False,
                "started_at": "2026-11-04T19:34:00Z",
                "completed_at": "2026-11-04T19:34:04Z",
                "exit_code": 1,
                "error": "nonzero_exit (quota limit)",
                "workspace_id": "workspace_530a8e4ccdd8",
                "log_preview": "ERROR: You have reached your usage limit. Try again tomorrow.",
            },
        ]
    }
    client.list_workspaces.return_value = [
        {"workspace_id": "workspace_e146d931978f", "project": "e2e-desktop-test", "branch": "virtuoso/task/ad83acb453da/attempt-3", "status": "active"}
    ]
    client.get_project_prs_and_reviews.return_value = {
        "pull_requests": [],
        "reviews": [
            {
                "review_id": "rev_01",
                "task_id": task_id,
                "project": "e2e-desktop-test",
                "status": "approved",
                "verdict": "accept",
                "summary": "Implementation verified with 100% test pass rate.",
            }
        ],
    }
    client.get_supervisor.return_value = {"status": "active", "active_runs": 1, "state": "active"}
    client.get_outbox.return_value = {"pending_count": 0, "health": {"pending_events": 0, "failed_deliveries": 0}}
    sample_diff = """--- a/math_utils.py
+++ b/math_utils.py
@@ -0,0 +1,15 @@
+def factorial(n: int) -> int:
+    if n < 0:
+        raise ValueError("Cannot calculate factorial of negative number")
+    if n in (0, 1):
+        return 1
+    return n * factorial(n - 1)
"""
    client.get_workspace_diff.return_value = sample_diff

    out_dir = Path(os.environ.get("VIRTUOSO_EVIDENCE_DIR", "docs/v2_layout_fix_evidence"))
    out_dir.mkdir(parents=True, exist_ok=True)

    window = VirtuosoMainWindow(api_client=client, refresh_interval_ms=0, auto_fetch=False)

    # Populate data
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

    window.selected_project = "e2e-desktop-test"
    window.selected_task_id = task_id
    window._handle_task_detail_loaded((detail, logs, "e2e-desktop-test", task_id, window._task_request_id, sample_diff))
    window.execution_view.load_task(detail, logs, "e2e-desktop-test", task_id)

    resolutions = [
        (1366, 768),
        (1440, 900),
        (1920, 1080),
    ]

    for w, h in resolutions:
        res_tag = f"{w}x{h}"
        screen_geo = app.primaryScreen().geometry()
        if (screen_geo.width(), screen_geo.height()) == (w, h):
            # A framed window cannot reach the full screen size; use fullscreen for an exact capture.
            window.showFullScreen()
        else:
            window.showNormal()
            window.resize(w, h)
            window.show()
        QTest.qWait(100)
        app.processEvents()

        # 1. Projects View — Default (Right Drawer Closed, Bottom Logs Closed, Center Filled)
        window._set_active_view("projects")
        window._toggle_details_drawer(False)
        window._toggle_logs_panel(False)
        QTest.qWait(100)
        app.processEvents()
        p1 = str(out_dir / f"{res_tag}_01_projects_default.png")
        window.grab().save(p1)
        print(f"[{res_tag}] Saved: {p1} | center width: {window.center_tabs.width()} | right width: {window.right_scroll.width()}")

        # 2. Projects View — Drawer Open on Demand
        window._toggle_details_drawer(True)
        QTest.qWait(100)
        app.processEvents()
        p2 = str(out_dir / f"{res_tag}_02_projects_drawer_open.png")
        window.grab().save(p2)
        print(f"[{res_tag}] Saved: {p2} | center width: {window.center_tabs.width()} | right drawer: {window.right_scroll.width()}")

        # 2b. Drawer with "Teknik Ayrıntılar" expanded (scrolled into view)
        window.tech_section.set_expanded(True)
        QTest.qWait(100)
        app.processEvents()
        window.right_scroll.ensureWidgetVisible(window.tech_section, 0, 0)
        app.processEvents()
        p2b = str(out_dir / f"{res_tag}_02b_projects_drawer_tech_details.png")
        window.grab().save(p2b)
        print(f"[{res_tag}] Saved: {p2b}")
        window.tech_section.set_expanded(False)
        window.right_scroll.verticalScrollBar().setValue(0)

        # 2c. Left task list collapsed (drawer still open)
        window._toggle_left_panel(False)
        QTest.qWait(100)
        app.processEvents()
        p2c = str(out_dir / f"{res_tag}_02c_projects_left_collapsed.png")
        window.grab().save(p2c)
        print(f"[{res_tag}] Saved: {p2c}")
        window._toggle_left_panel(True)

        # 3. Projects View — Logs Open on Demand
        window._toggle_details_drawer(False)
        window._toggle_logs_panel(True)
        QTest.qWait(100)
        app.processEvents()
        p3 = str(out_dir / f"{res_tag}_03_projects_logs_open.png")
        window.grab().save(p3)
        print(f"[{res_tag}] Saved: {p3} | bottom logs height: {window.bottom_widget.height()}")

        # 4. Agent Control Center View (Zero overlapping text, spacious cards)
        window._set_active_view("agents")
        QTest.qWait(150)
        app.processEvents()
        p4 = str(out_dir / f"{res_tag}_04_agent_control_center.png")
        window.grab().save(p4)
        print(f"[{res_tag}] Saved: {p4}")

        # 5. Live Execution Studio View
        window._set_active_view("execution")
        QTest.qWait(150)
        app.processEvents()
        p5 = str(out_dir / f"{res_tag}_05_execution_studio.png")
        window.grab().save(p5)
        print(f"[{res_tag}] Saved: {p5}")

        # 6. Review Studio View
        window._set_active_view("reviews")
        window.reviews_view.load_task_review(
            task_detail=detail,
            raw_patch=sample_diff,
        )
        QTest.qWait(150)
        app.processEvents()
        p6 = str(out_dir / f"{res_tag}_06_review_studio.png")
        window.grab().save(p6)
        print(f"[{res_tag}] Saved: {p6}")

        # 7. Workflows DAG View
        window._set_active_view("workflows")
        window.workflows_view.fit_view()
        QTest.qWait(150)
        app.processEvents()
        p7 = str(out_dir / f"{res_tag}_07_workflows_dag.png")
        window.grab().save(p7)
        print(f"[{res_tag}] Saved: {p7}")

        # 8. Dashboard View
        window._set_active_view("dashboard")
        QTest.qWait(100)
        app.processEvents()
        p8 = str(out_dir / f"{res_tag}_08_dashboard.png")
        window.grab().save(p8)
        print(f"[{res_tag}] Saved: {p8}")

    window.close()
    print("\nVisual verification completed successfully!")


if __name__ == "__main__":
    run_visual_verification()
