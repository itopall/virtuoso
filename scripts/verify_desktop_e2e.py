#!/usr/bin/env python3
"""End-to-End (E2E) Read-Only Verification Script for Virtuoso Desktop with Real Daemon.

Bu betik, izole fixture verileri yerine GERÇEK bir Virtuoso web/daemon arka plan
servisi başlatır, gerçek bir proje ve görev/attempt verisi oluşturur, DesktopApiClient
üzerinden HTTP ile gerçek uçları sorgular ve VirtuosoMainWindow arayüzünü bu gerçek
verilerle render ederek ekran görüntüsünü kaydeder.
"""

import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

# Force headless offscreen rendering for Qt
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import psutil
from PySide6.QtWidgets import QApplication

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import uvicorn
from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
from virtuoso.configuration import Settings
from virtuoso.core.authorization import AuthorizationService, Principal
from virtuoso.core.task_service import CoordinationService
from virtuoso.gateways.web import create_app
from virtuoso.storage.authorization_policy import bootstrap_authorization_policy
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.ui.desktop.api_client import DesktopApiClient
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_e2e_verification():
    print("==================================================================")
    print("Virtuoso Desktop [M1a] Real Daemon End-to-End Read-Only Verification")
    print("==================================================================")

    temp_dir = tempfile.TemporaryDirectory()
    root = Path(temp_dir.name)
    projects_dir = root / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)

    # 1. Initialize real project and task store
    project_name = "e2e-daemon-system"
    project = ProjectStore.from_name(projects_dir, project_name)
    project.initialize()

    task_store = TaskStore(project)
    task_id = "e2e_order_sync"
    task_store.create_task("# Sync external orders to local ledger", agent="codex", task_id=task_id)

    # Record real attempt with stdout and secret token to verify live backend redaction
    task_store.record_attempt(
        task_id,
        1,
        {
            "attempt": 1,
            "agent": "codex",
            "started_at": "2026-11-04T13:00:00Z",
            "finished_at": "2026-11-04T13:00:08Z",
            "exit_code": 0,
            "stdout": (
                "Connecting to upstream payment bridge...\n"
                "api_key: sk-live-REAL_DAEMON_SECRET_KEY_123456\n"
                "Processed 148 orders across 3 stores.\n"
                "All checks passed successfully."
            ),
            "stderr": "",
        }
    )

    # 2. Configure real backend gateway
    settings = Settings(
        repository_root=root,
        projects_root=projects_dir,
        agent_config=default_agent_config_path(),
        plugin_root=root / "plugins",
        web_principal="operator:local",
        # The desktop client speaks HTTP over TCP; this local verification run
        # deliberately uses the unauthenticated legacy mode (P0.1).
        web_legacy_tcp_principal=True,
    )
    auth_store = bootstrap_authorization_policy(web_principal_id="operator:local", telegram_user_id=0)
    coordination = CoordinationService(
        repository_root=root,
        projects_root=projects_dir,
        agent_registry=AgentRegistry.from_file(default_agent_config_path()),
        authorization=AuthorizationService(auth_store),
    )
    fastapi_app = create_app(settings=settings, service=coordination)

    port = find_free_port()
    config = uvicorn.Config(app=fastapi_app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)

    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    # Wait for daemon to become reachable
    base_url = f"http://127.0.0.1:{port}"
    api_client = DesktopApiClient(base_url=base_url, timeout=3.0)

    for _ in range(50):
        try:
            health = api_client.health()
            if health.get("status") == "ok":
                break
        except Exception:
            time.sleep(0.05)
    else:
        server.should_exit = True
        temp_dir.cleanup()
        raise RuntimeError("Virtuoso daemon arka plan servisine bağlanılamadı.")

    print(f"1. Daemon Gateway:      ONLINE ({base_url})")

    # 3. Perform real HTTP queries through DesktopApiClient
    t0 = time.perf_counter()
    health_res = api_client.health()
    projects = api_client.list_projects()
    tasks = api_client.list_tasks(project=project_name)
    task_detail = api_client.get_task(project_name, task_id)
    task_logs = api_client.get_task_logs(project_name, task_id, tail=50)
    api_elapsed_ms = (time.perf_counter() - t0) * 1000

    print(f"2. Real API Calls:      SUCCEEDED ({api_elapsed_ms:.2f} ms total round-trip)")
    print(f"   - /health:           {health_res}")
    print(f"   - /projects:         {projects}")
    print(f"   - /tasks:            Found {len(tasks)} tasks")
    print(f"   - /tasks/.../logs:   {task_logs.get('returned_lines')} lines returned")

    # Verify live redaction on real backend response
    assert "REAL_DAEMON_SECRET_KEY_123456" not in task_logs["content"], "Secret was not redacted!"
    assert "api_key=[REDACTED]" in task_logs["content"], "Redaction placeholder missing!"
    print("3. Real Redaction:      VERIFIED (secret masked in live daemon response)")

    # 4. Mount Qt Application and Main Window with real live client
    app = QApplication.instance() or QApplication(sys.argv[:1])
    window = VirtuosoMainWindow(api_client=api_client, refresh_interval_ms=0, auto_fetch=False)

    # Trigger fetch handler with real backend data
    window._handle_fetch_success((health_res, projects, tasks), silent=True)
    window._handle_task_detail_loaded((task_detail, task_logs))
    window.show()
    app.processEvents()

    # Save real backend E2E screenshot
    screenshot_dir = REPO_ROOT / "docs" / "desktop" / "screenshots"
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    e2e_screenshot_path = screenshot_dir / "virtuoso_desktop_e2e_real_backend.png"

    pixmap = window.grab()
    pixmap.save(str(e2e_screenshot_path))
    screenshot_saved = e2e_screenshot_path.exists() and e2e_screenshot_path.stat().st_size > 0

    print(f"4. E2E UI Render:       VERIFIED ({e2e_screenshot_path.name}, {e2e_screenshot_path.stat().st_size} bytes)")
    print(f"5. End-to-End Status:   PASSED (Real daemon + real HTTP + real offscreen UI)")
    print("==================================================================")

    # Clean up
    window.close()
    app.quit()
    server.should_exit = True
    server_thread.join(timeout=2)
    temp_dir.cleanup()

    return {
        "status": "passed",
        "api_elapsed_ms": round(api_elapsed_ms, 2),
        "screenshot_path": str(e2e_screenshot_path),
        "screenshot_saved": screenshot_saved,
    }


if __name__ == "__main__":
    run_e2e_verification()
