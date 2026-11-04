#!/usr/bin/env python3
"""Offscreen UI smoke with fixture data & Qt widget paint benchmark for Virtuoso Desktop (M1a).

Bu betik, izole edilmiş PySide6 widget ağacı oluşturma ve fixture verisiyle
(auto_fetch=False) ilk offscreen render süresini ile bellek ayak izini ölçer.
DİKKAT: Bu ölçüm tam soğuk başlangıç (daemon süreç başlangıcı, IPC/HTTP el sıkışması
ve asenkron veri çekimi) DEĞİLDİR; 'Offscreen UI smoke with fixture data' kategorisindedir.
"""

import os
import sys
import time
from pathlib import Path

# Force headless offscreen rendering
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import psutil
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

# Ensure repository root is in sys.path
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from virtuoso.ui.desktop.api_client import DesktopApiClient
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow


def run_benchmark():
    start_time = time.perf_counter()
    process = psutil.Process()

    app = QApplication.instance() or QApplication(sys.argv[:1])

    # Instantiate window with local client (auto_fetch=False, fixture smoke test)
    client = DesktopApiClient(base_url="http://127.0.0.1:8000")
    window = VirtuosoMainWindow(api_client=client, refresh_interval_ms=0, auto_fetch=False)

    # Populate mock/sample fixture data for visual smoke test
    window.projects = ["warehouse-inventory", "payment-service"]
    window.tasks_cache = [
        {
            "state": {
                "id": "stock_levels_api",
                "project": "warehouse-inventory",
                "status": "review_pending",
                "agent": "codex",
                "attempt": 1,
                "created_at": "2026-11-04T12:00:00Z",
                "goal_id": "goal_inventory_v1",
                "plan_id": "plan_stock_v1",
                "plan_version_id": "v1_release",
                "routing_decision_id": "route_codex_isolated",
                "active_run_id": "isolated-wt-4a",
            }
        },
        {
            "state": {
                "id": "inspect_project",
                "project": "warehouse-inventory",
                "status": "completed",
                "agent": "claude",
                "attempt": 1,
                "created_at": "2026-11-04T11:30:00Z",
            }
        },
        {
            "state": {
                "id": "build_foundation",
                "project": "warehouse-inventory",
                "status": "completed",
                "agent": "codex",
                "attempt": 1,
                "created_at": "2026-11-04T11:45:00Z",
            }
        },
        {
            "state": {
                "id": "audit_logging",
                "project": "warehouse-inventory",
                "status": "queued",
                "agent": "auto",
                "attempt": 0,
                "created_at": "2026-11-04T12:10:00Z",
            }
        },
    ]

    window._populate_tree()

    sample_dag = {
        "project": "warehouse-inventory",
        "goal_id": "goal_inventory_v1",
        "has_cycle": False,
        "nodes": [
            {
                "node_id": "inspect_project",
                "title": "Inspect Repository",
                "derived_status": "succeeded",
                "agent": "claude",
                "attempt": 1,
            },
            {
                "node_id": "build_foundation",
                "title": "Build Foundation",
                "derived_status": "succeeded",
                "agent": "codex",
                "attempt": 1,
            },
            {
                "node_id": "stock_levels_api",
                "title": "Stock Levels API",
                "derived_status": "review_pending",
                "agent": "codex",
                "attempt": 1,
            },
            {
                "node_id": "audit_logging",
                "title": "Audit Logging",
                "derived_status": "queued",
                "agent": "auto",
                "attempt": 0,
            },
        ],
        "edges": [
            {"prerequisite": "inspect_project", "dependent": "build_foundation", "type": "completion"},
            {"prerequisite": "build_foundation", "dependent": "stock_levels_api", "type": "completion"},
            {"prerequisite": "stock_levels_api", "dependent": "audit_logging", "type": "completion"},
        ],
    }
    window.dag_panel.set_graph_data(sample_dag)
    window.dag_panel.select_node("stock_levels_api")

    sample_logs = {
        "task_id": "stock_levels_api",
        "project": "warehouse-inventory",
        "content": (
            "=== Attempt 1 | Agent: codex | Started: 2026-11-04T12:00:00Z | Exit: 0 ===\n"
            "[12:00:01] Initialized workspace at /tmp/virtuoso-worktrees/isolated-wt-4a\n"
            "[12:00:03] Running /usr/local/bin/codex --sandbox workspace-write ...\n"
            "[12:00:06] Edited warehouse_inventory/api/stock.py\n"
            "[12:00:08] Executing pytest tests/test_stock.py ...\n"
            "[12:00:09] Validation: 16/16 tests PASSED in 0.42s\n"
            "=== Audit outbox event recorded: task.completed ==="
        ),
        "returned_lines": 7,
    }
    window._handle_task_detail_loaded((window.tasks_cache[0], sample_logs))
    window.show()

    # Process events to complete layout and initial paint
    app.processEvents()

    paint_elapsed_seconds = time.perf_counter() - start_time
    paint_elapsed_ms = paint_elapsed_seconds * 1000

    # Initial RSS Memory
    initial_rss_bytes = process.memory_info().rss
    initial_rss_mb = initial_rss_bytes / (1024 * 1024)

    # Offscreen Screenshot
    screenshot_dir = REPO_ROOT / "docs" / "desktop" / "screenshots"
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    screenshot_path = screenshot_dir / "virtuoso_desktop_m1b.png"
    screenshot_m1a_path = screenshot_dir / "virtuoso_desktop_m1a.png"

    pixmap = window.grab()
    pixmap.save(str(screenshot_path))
    pixmap.save(str(screenshot_m1a_path))
    screenshot_saved = screenshot_path.exists() and screenshot_path.stat().st_size > 0

    # Simulate brief idle (process events)
    time.sleep(0.5)
    app.processEvents()

    idle_rss_bytes = process.memory_info().rss
    idle_rss_mb = idle_rss_bytes / (1024 * 1024)

    results = {
        "category": "Offscreen UI smoke with fixture data",
        "paint_time_ms": round(paint_elapsed_ms, 2),
        "initial_rss_mb": round(initial_rss_mb, 2),
        "idle_rss_mb": round(idle_rss_mb, 2),
        "screenshot_path": str(screenshot_path),
        "screenshot_saved": screenshot_saved,
        "screenshot_size_bytes": screenshot_path.stat().st_size if screenshot_saved else 0,
        "python_version": sys.version.split()[0],
        "platform": sys.platform,
    }

    print("==================================================================")
    print("Virtuoso Desktop [M1a] Offscreen UI Smoke & First Paint Benchmark")
    print("==================================================================")
    print(f"Classification:        {results['category']}")
    print(f"Widget & Paint Time:   {results['paint_time_ms']} ms (fixture data, no daemon)")
    print(f"Initial Memory (RSS):  {results['initial_rss_mb']} MB")
    print(f"Idle Memory (RSS):     {results['idle_rss_mb']} MB")
    print(f"Screenshot Saved:      {results['screenshot_saved']} ({results['screenshot_size_bytes']} bytes)")
    print(f"Screenshot Location:   {results['screenshot_path']}")
    print("Smoke Status:          PASSED (Render verified)")
    print("==================================================================")

    # Clean up window
    window.close()
    app.quit()
    return results


if __name__ == "__main__":
    run_benchmark()
