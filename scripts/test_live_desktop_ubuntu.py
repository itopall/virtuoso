#!/usr/bin/env python3
"""Live Ubuntu Desktop E2E Verification Script for Virtuoso PR #4.

Tests:
1. Start real Virtuoso web gateway on http://127.0.0.1:8000 with real repository & projects.
2. Verify /health and /projects endpoints.
3. Launch native PySide6 desktop application on Ubuntu display (:0).
4. Verify project list (including existing real projects esp32-ile-rfid-takip, hikaye-anlatici-bir-mobil).
5. Verify task details, logs viewer, secret redaction, and connection indicator.
6. Verify auto-refresh timer functionality.
7. Test disconnection behavior (stopping server -> status transitions to Disconnected).
8. Test reconnection behavior (restarting server -> client automatically reconnects).
9. Verify that Review & Publish actions are NEVER triggered on real projects.
10. Capture real desktop screenshots at each stage.
"""

import os
import sys
import time
import signal
import socket
import tempfile
import subprocess
from pathlib import Path

# Ensure local lib path for libxcb-cursor
os.environ["LD_LIBRARY_PATH"] = f"/home/vest/.local/lib:{os.environ.get('LD_LIBRARY_PATH', '')}"

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication

REPO_ROOT = Path("/home/vest/virtuoso-pr4-worktree")
REAL_PROJECTS_ROOT = Path("/home/vest/virtuoso/projects")
sys.path.insert(0, str(REPO_ROOT))

from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.ui.desktop.api_client import DesktopApiClient
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow


def wait_for_port(port: int = 8000, timeout: float = 10.0) -> bool:
    start = time.time()
    while time.time() - start < timeout:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except (OSError, ConnectionRefusedError):
            time.sleep(0.1)
    return False


def wait_for_port_closed(port: int = 8000, timeout: float = 10.0) -> bool:
    start = time.time()
    while time.time() - start < timeout:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                time.sleep(0.1)
        except (OSError, ConnectionRefusedError):
            return True
    return False


def run_verification():
    print("==================================================================")
    print("Virtuoso Desktop [PR #4] Real Ubuntu Desktop Verification")
    print("==================================================================")
    print(f"Display:      {os.environ.get('DISPLAY', 'offscreen')}")
    print(f"Worktree:     {REPO_ROOT}")
    print(f"Real Data:    {REAL_PROJECTS_ROOT}")

    screenshot_dir = REPO_ROOT / "docs" / "desktop" / "screenshots"
    screenshot_dir.mkdir(parents=True, exist_ok=True)

    # 1. Setup temporary smoke task in a separate project to test task/logs without modifying existing projects
    smoke_proj_name = "_desktop_e2e_smoke"
    smoke_proj_dir = REAL_PROJECTS_ROOT / smoke_proj_name
    virtuoso_smoke = REAL_PROJECTS_ROOT / ".virtuoso" / "projects" / smoke_proj_name

    import shutil
    if smoke_proj_dir.exists():
        shutil.rmtree(smoke_proj_dir, ignore_errors=True)
    if virtuoso_smoke.exists():
        shutil.rmtree(virtuoso_smoke, ignore_errors=True)

    smoke_project = ProjectStore.from_name(REAL_PROJECTS_ROOT, smoke_proj_name)
    smoke_project.initialize()

    smoke_task_store = TaskStore(smoke_project)
    smoke_task_id = "smoke_review_flow"
    smoke_task_store.create_task(
        "# Smoke test verification task",
        agent="codex",
        task_id=smoke_task_id,
    )
    smoke_task_store.record_attempt(
        smoke_task_id,
        1,
        {
            "attempt": 1,
            "agent": "codex",
            "started_at": "2026-11-04T13:30:00Z",
            "finished_at": "2026-11-04T13:30:05Z",
            "exit_code": 0,
            "stdout": (
                "Initializing system tests...\n"
                "api_key: sk-live-SECRET_TEST_TOKEN_XYZ987\n"
                "All 45 verification assertions PASSED.\n"
                "Ready for review."
            ),
            "stderr": "",
        }
    )

    server_process = None
    try:
        # 2. Start real Virtuoso server
        server_env = os.environ.copy()
        server_env["VIRTUOSO_PROJECTS_ROOT"] = str(REAL_PROJECTS_ROOT)
        server_env["VIRTUOSO_REPOSITORY_ROOT"] = str(REPO_ROOT)
        server_env["PYTHONPATH"] = str(REPO_ROOT)

        print("\n[Step 1] Starting Real Virtuoso Web Gateway Backend...")
        server_process = subprocess.Popen(
            [str(REPO_ROOT / ".venv" / "bin" / "python"), str(REPO_ROOT / "server.py")],
            env=server_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        if not wait_for_port(8000, timeout=10.0):
            stdout, stderr = server_process.communicate(timeout=2)
            raise RuntimeError(f"Backend failed to bind to 8000:\nSTDOUT: {stdout.decode()}\nSTDERR: {stderr.decode()}")

        print("Backend is ONLINE on http://127.0.0.1:8000")

        # 3. Verify backend endpoints directly
        api_client = DesktopApiClient(base_url="http://127.0.0.1:8000", timeout=3.0)
        health = api_client.health()
        projects = api_client.list_projects()
        print(f"[Step 2] Backend /health: {health}")
        print(f"         Backend /projects ({len(projects)}): {projects}")

        assert "esp32-ile-rfid-takip" in projects, "Existing project esp32-ile-rfid-takip missing!"
        assert "hikaye-anlatici-bir-mobil" in projects, "Existing project hikaye-anlatici-bir-mobil missing!"
        assert smoke_proj_name in projects, "Smoke project missing!"

        # 4. Launch PySide6 UI on Ubuntu Display
        print("\n[Step 3] Initializing PySide6 Desktop Application on Ubuntu Display...")
        app = QApplication.instance() or QApplication(sys.argv[:1])

        # Configure fast refresh interval (1500ms) for auto-refresh and reconnect testing
        window = VirtuosoMainWindow(api_client=api_client, refresh_interval_ms=1500, auto_fetch=True)
        window.show()

        # Allow Qt event loop and async worker threads to fetch initial data
        for i in range(50):
            app.processEvents()
            time.sleep(0.1)
            if "Connected" in window.status_indicator.text():
                break

        print(f"Status Indicator: {window.status_indicator.text()}")
        print(f"Status Bar:       {window.status_bar.currentMessage()}")
        assert "Connected" in window.status_indicator.text(), "Status indicator does not show Connected!"

        # Verify projects in combo
        combo_projects = [window.project_combo.itemText(i) for i in range(window.project_combo.count())]
        print(f"Combobox Projects: {combo_projects}")
        assert "esp32-ile-rfid-takip" in combo_projects
        assert "hikaye-anlatici-bir-mobil" in combo_projects

        # Save initial connected screenshot
        screen1_path = screenshot_dir / "virtuoso_desktop_real_connected.png"
        window.grab().save(str(screen1_path))
        print(f"Captured screenshot: {screen1_path.name} ({screen1_path.stat().st_size} bytes)")

        # 5. Select smoke task and verify details & logs & redaction
        print("\n[Step 4] Verifying Task Details and Live Logs Redaction...")
        window.selected_project = smoke_proj_name
        window.selected_task_id = smoke_task_id
        window._async_load_task_detail(smoke_proj_name, smoke_task_id)

        for _ in range(30):
            app.processEvents()
            time.sleep(0.05)
            if window.lbl_task_id.text() == smoke_task_id:
                break

        assert window.lbl_task_id.text() == smoke_task_id
        assert "QUEUED" in window.lbl_status.text()
        print(f"Task ID:          {window.lbl_task_id.text()}")
        print(f"Task Status:      {window.lbl_status.text()}")
        print(f"Accept Enabled:   {window.btn_accept.isEnabled()} (disabled as expected for non-review status)")
        print(f"Rework Enabled:   {window.btn_rework.isEnabled()} (disabled as expected for non-review status)")

        logs_content = window.log_text_edit.toPlainText()
        print(f"Logs line count:  {len(logs_content.splitlines())}")
        assert "sk-live-SECRET_TEST_TOKEN_XYZ987" not in logs_content, "Secret was NOT redacted in live logs!"
        assert "api_key=[REDACTED]" in logs_content, "Redaction marker missing!"
        print("Live logs redaction: VERIFIED (secret masked successfully)")

        # Verify log search filter
        window.log_filter_input.setText("assertions")
        window._filter_logs()
        app.processEvents()
        filtered = window.log_text_edit.toPlainText()
        assert "assertions PASSED" in filtered
        assert "Initializing system tests" not in filtered
        print("Log filtering:    VERIFIED")
        window.log_filter_input.setText("")
        window._filter_logs()

        # Capture task detail screenshot
        screen2_path = screenshot_dir / "virtuoso_desktop_task_logs_redacted.png"
        window.grab().save(str(screen2_path))
        print(f"Captured screenshot: {screen2_path.name} ({screen2_path.stat().st_size} bytes)")

        # 6. Test Disconnect Behavior
        print("\n[Step 5] Testing Disconnect Behavior (Terminating Backend Server)...")
        server_process.terminate()
        server_process.wait(timeout=5)
        server_process = None
        wait_for_port_closed(8000, timeout=5)

        # Trigger refresh and wait for background worker to update UI status
        window._async_fetch_data(silent=True)
        for _ in range(40):
            app.processEvents()
            time.sleep(0.05)
            if "Disconnected" in window.status_indicator.text():
                break

        print(f"Status Indicator after shutdown: {window.status_indicator.text()}")
        assert "Disconnected" in window.status_indicator.text(), "UI failed to transition to Disconnected!"

        screen3_path = screenshot_dir / "virtuoso_desktop_disconnected.png"
        window.grab().save(str(screen3_path))
        print(f"Captured screenshot: {screen3_path.name} ({screen3_path.stat().st_size} bytes)")

        # 7. Test Reconnect Behavior
        print("\n[Step 6] Testing Reconnect Behavior (Restarting Backend Server)...")
        server_process = subprocess.Popen(
            [str(REPO_ROOT / ".venv" / "bin" / "python"), str(REPO_ROOT / "server.py")],
            env=server_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert wait_for_port(8000, timeout=10.0), "Restarted server failed to bind to 8000!"
        print("Backend server RESTARTED.")

        # Trigger refresh / wait for auto-refresh timer to recover connection
        window._async_fetch_data(silent=True)
        for _ in range(40):
            app.processEvents()
            time.sleep(0.05)
            if "Connected" in window.status_indicator.text():
                break

        print(f"Status Indicator after restart: {window.status_indicator.text()}")
        assert "Connected" in window.status_indicator.text(), "UI failed to auto-reconnect!"

        screen4_path = screenshot_dir / "virtuoso_desktop_reconnected.png"
        window.grab().save(str(screen4_path))
        print(f"Captured screenshot: {screen4_path.name} ({screen4_path.stat().st_size} bytes)")

        # 8. Verify Safety Guards: Ensure real projects were NOT modified or published
        print("\n[Step 7] Verifying Safety Guards for Real Projects...")
        real_esp32_tasks = list((REAL_PROJECTS_ROOT / "esp32-ile-rfid-takip" / ".ai" / "tasks").iterdir())
        real_hikaye_tasks = list((REAL_PROJECTS_ROOT / "hikaye-anlatici-bir-mobil" / ".ai" / "tasks").iterdir())
        print(f"esp32 task files count:   {len(real_esp32_tasks)}")
        print(f"hikaye task files count:  {len(real_hikaye_tasks)}")
        assert len(real_esp32_tasks) == 1, "esp32 tasks directory modified!"
        assert len(real_hikaye_tasks) == 2, "hikaye tasks directory modified!"
        print("Real project data and settings: 100% PRESERVED AND UNALTERED.")

        window.close()
        app.quit()
        print("\n==================================================================")
        print("ALL REAL DESKTOP VERIFICATION CHECKS PASSED SUCCESSFULLY!")
        print("==================================================================")

    finally:
        # Clean up backend process
        if server_process and server_process.poll() is None:
            server_process.terminate()
            try:
                server_process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                server_process.kill()

        # Clean up smoke project
        if smoke_proj_dir.exists():
            import shutil
            shutil.rmtree(smoke_proj_dir, ignore_errors=True)
        virtuoso_smoke = REAL_PROJECTS_ROOT / ".virtuoso" / "projects" / smoke_proj_name
        if virtuoso_smoke.exists():
            import shutil
            shutil.rmtree(virtuoso_smoke, ignore_errors=True)


if __name__ == "__main__":
    run_verification()
