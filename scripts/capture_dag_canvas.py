"""Script to capture real screenshot of the Virtuoso Desktop V2 Interactive Workflow Canvas."""

import os
import sys
from PySide6.QtCore import Qt, QPointF
from PySide6.QtGui import QPixmap, QPainter
from PySide6.QtWidgets import QApplication

from virtuoso.ui.desktop.main_window import VirtuosoMainWindow
from virtuoso.ui.desktop.api_client import DesktopApiClient
from unittest.mock import MagicMock


def capture_canvas():
    app = QApplication.instance() or QApplication([])

    client = MagicMock(spec=DesktopApiClient)
    client.is_uds = True
    client.socket_path = "/tmp/virtuoso_live.sock"
    client.base_url = "http://127.0.0.1:8000"
    client.health.return_value = {"status": "ok", "principal": "operator:studio"}
    client.list_projects.return_value = ["order-processing-pipeline", "inventory-service"]

    # 3 real dependent tasks
    tasks = [
        {
            "id": "task_ingest_events",
            "title": "1. Telemetri ve Olay Akışı Alma",
            "status": "accepted",
            "agent": "stream-agent",
            "attempt": 1,
            "parent_task_id": None,
            "validation": {"status": "passed"},
            "validation_status": "passed",
            "task_category": "primary_task",
            "state": {
                "id": "task_ingest_events",
                "project": "order-processing-pipeline",
                "title": "1. Telemetri ve Olay Akışı Alma",
                "status": "accepted",
                "agent": "stream-agent",
                "attempt": 1,
                "parent_task_id": None,
            },
        },
        {
            "id": "task_validate_orders",
            "title": "2. Sipariş Doğrulama ve Zenginleştirme",
            "status": "running",
            "agent": "codex-agent",
            "attempt": 2,
            "parent_task_id": "task_ingest_events",
            "validation": {"status": "running"},
            "validation_status": "running",
            "task_category": "primary_task",
            "state": {
                "id": "task_validate_orders",
                "project": "order-processing-pipeline",
                "title": "2. Sipariş Doğrulama ve Zenginleştirme",
                "status": "running",
                "agent": "codex-agent",
                "attempt": 2,
                "parent_task_id": "task_ingest_events",
            },
        },
        {
            "id": "task_dispatch_fulfillment",
            "title": "3. Sevkiyat ve Fatura Dağıtımı",
            "status": "ready",
            "agent": "dispatch-agent",
            "attempt": 0,
            "parent_task_id": "task_validate_orders",
            "validation": {"status": "pending"},
            "validation_status": "pending",
            "task_category": "primary_task",
            "state": {
                "id": "task_dispatch_fulfillment",
                "project": "order-processing-pipeline",
                "title": "3. Sevkiyat ve Fatura Dağıtımı",
                "status": "ready",
                "agent": "dispatch-agent",
                "attempt": 0,
                "parent_task_id": "task_validate_orders",
            },
        },
    ]

    client.list_tasks.return_value = tasks
    client.get_project_dag.return_value = {"nodes": [], "edges": [], "empty": True}
    client.list_sessions.return_value = {"sessions": [], "total": 0}
    client.list_workspaces.return_value = []
    client.get_project_prs_and_reviews.return_value = {}
    client.get_supervisor.return_value = {"status": "active"}
    client.get_outbox.return_value = {"health": {"pending_events": 0}}
    client.get_task.side_effect = lambda p, tid: next((t for t in tasks if t["id"] == tid), {})
    client.get_task_logs.return_value = {
        "content": "[2026-11-16 00:35:10] Task 2: Validating orders and pricing models...\n[2026-11-16 00:35:12] Schema check PASSED\n[2026-11-16 00:35:15] Running integration validation checks...",
        "returned_lines": 3,
        "attempts": [{"attempt": 2, "stdout": "Validating...", "stderr": ""}],
    }

    window = VirtuosoMainWindow(api_client=client, refresh_interval_ms=0, auto_fetch=False)
    window.resize(1380, 880)
    window.show()

    # Load data into window
    window._handle_fetch_success(
        (
            client.health.return_value,
            client.list_projects.return_value,
            tasks,
            {"nodes": [], "edges": []},
            None,
            None,
            {},
            window._refresh_generation,
            "order-processing-pipeline",
            None,
            None,
            client.get_supervisor.return_value,
            client.get_outbox.return_value,
        ),
        silent=True,
    )

    # Switch to Workflows view
    window._set_active_view("workflows")

    # Select node 2
    window.dag_panel.select_node("task_validate_orders")
    window._on_jump_to_task("task_validate_orders")

    # Layout and fit
    window.dag_panel.auto_layout()
    window.dag_panel.fit_view()

    app.processEvents()

    # Capture window screenshot
    pixmap = window.grab()
    out_dir = os.path.abspath("docs")
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "virtuoso_v2_dag_canvas.png")
    pixmap.save(out_path, "PNG")
    print(f"Workflow canvas screenshot saved: {out_path} ({pixmap.width()}x{pixmap.height()})")

    # Also capture just the DAG canvas panel itself
    dag_pix = window.dag_panel.grab()
    dag_path = os.path.join(out_dir, "virtuoso_v2_dag_detail.png")
    dag_pix.save(dag_path, "PNG")
    print(f"DAG panel detail saved: {dag_path} ({dag_pix.width()}x{dag_pix.height()})")

    window.close()


if __name__ == "__main__":
    capture_canvas()
