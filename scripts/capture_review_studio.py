"""Script to capture real screenshot of the Virtuoso Desktop V2 Review Studio."""

import os
import sys
from unittest.mock import MagicMock
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from virtuoso.ui.desktop.api_client import DesktopApiClient
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow

SAMPLE_CODEX_DIFF = """diff --git a/virtuoso/core/task_service.py b/virtuoso/core/task_service.py
index a1b2c3d..e4f5a6b 100644
--- a/virtuoso/core/task_service.py
+++ b/virtuoso/core/task_service.py
@@ -142,8 +142,10 @@ class TaskCoordinationService:
         self.scheduler.register_hook("on_pre_dispatch", self._pre_dispatch_check)
-        self.legacy_validator.validate_all()
-        log.info("Legacy validation dispatched")
+        # Upgraded validation pipeline with safe preflight checks
+        self.modern_validator.preflight_check()
+        self.telemetry.record_event("task_ready_for_review")
+        log.info("Preflight validation passed cleanly")
         return True
@@ -215,6 +217,8 @@ class TaskCoordinationService:
         if not self.auth_provider.verify(principal, Capability.TASK_REVIEW):
             raise AuthorizationDenied("Review action forbidden")
+        # Enforce canonical review state transition
+        self._apply_review_barrier(task_id, decision)
         return self.store.record_decision(task_id, decision, reason)
diff --git a/tests/test_codex_review.py b/tests/test_codex_review.py
new file mode 100644
index 0000000..9876543
--- /dev/null
+++ b/tests/test_codex_review.py
@@ -0,0 +1,6 @@
+def test_codex_review_pipeline():
+    \"\"\"Verify Codex agent changes conform to canonical review requirements.\"\"\"
+    result = run_codex_review(task_id="task_codex_42")
+    assert result.status == "review_pending"
+    assert result.has_valid_snapshot()
+
diff --git a/legacy/old_runner.py b/legacy/old_runner.py
deleted file mode 100644
index 7778889..0000000
--- a/legacy/old_runner.py
+++ /dev/null
@@ -1,4 +0,0 @@
-def run_deprecated_agent():
-    # Deprecated in V2
-    pass
diff --git a/assets/branding/logo.png b/assets/branding/logo.png
new file mode 100644
index 0000000..1122334
Binary files /dev/null and b/assets/branding/logo.png differ
"""


def capture_review_studio():
    app = QApplication.instance() or QApplication([])

    client = MagicMock(spec=DesktopApiClient)
    client.is_uds = True
    client.socket_path = "/tmp/virtuoso_live.sock"
    client.base_url = "http://127.0.0.1:8000"
    client.health.return_value = {"status": "ok", "principal": "operator:studio"}
    client.list_projects.return_value = ["virtuoso-core-engine", "web-gateway"]

    task_codex = {
        "id": "task_codex_review_42",
        "title": "Codex Optimizasyonu ve Review Studio Entegrasyonu",
        "status": "review_pending",
        "agent": "codex",
        "attempt": 1,
        "parent_task_id": None,
        "state": {
            "id": "task_codex_review_42",
            "project": "virtuoso-core-engine",
            "title": "Codex Optimizasyonu ve Review Studio Entegrasyonu",
            "status": "review_pending",
            "agent": "codex",
            "attempt": 1,
            "created_at": "2026-11-16T12:00:00Z",
        },
        "workspace": {
            "workspace_id": "ws_codex_42",
            "snapshot_commit": "7a9b3c4d1e2f8901",
            "base_revision": "feat/desktop-v2-modern-shell (025e9d4)",
            "branch": "task/codex-review-studio",
            "changed_files": ["virtuoso/core/task_service.py", "tests/test_codex_review.py", "legacy/old_runner.py", "assets/branding/logo.png"],
            "insertions": 12,
            "deletions": 6,
        },
        "validation": {
            "status": "passed",
            "checks": [
                {"name": "lint", "status": "passed", "exit_code": 0},
                {"name": "type_check", "status": "passed", "exit_code": 0},
                {"name": "unit_tests", "status": "passed", "exit_code": 0},
            ],
        },
    }

    client.list_tasks.return_value = [task_codex]
    client.get_task.return_value = task_codex
    client.get_workspace_diff.return_value = SAMPLE_CODEX_DIFF
    client.get_task_logs.return_value = {
        "content": "[2026-11-16 12:05:00] Codex: Task execution started\n[2026-11-16 12:05:15] Codex: Changes written and validated\n[2026-11-16 12:05:20] Review pending snapshot created: 7a9b3c4d1e2f8901",
        "returned_lines": 3,
    }
    client.get_project_dag.return_value = {"nodes": [], "edges": []}
    client.list_sessions.return_value = {"sessions": []}
    client.list_workspaces.return_value = []
    client.get_project_prs_and_reviews.return_value = {
        "pull_requests": [],
        "reviews": [
            {
                "task_id": "task_codex_review_42",
                "reviewer": "claude-code (Advisory)",
                "decision": "ACCEPT",
                "reason": "Kod değişiklikleri ve preflight kontrolleri temiz.",
                "created_at": "2026-11-16T12:05:30Z",
            }
        ],
    }
    client.get_supervisor.return_value = {"status": "active", "active_runs": 0}
    client.get_outbox.return_value = {"pending_count": 0}

    window = VirtuosoMainWindow(api_client=client, refresh_interval_ms=0, auto_fetch=False)
    window.resize(1440, 900)
    window.show()

    # Feed initial mock data
    window._handle_fetch_success(
        (
            client.list_projects.return_value,
            client.list_tasks.return_value,
            client.get_project_dag.return_value,
            client.list_sessions.return_value,
            None,
            client.list_workspaces.return_value,
            client.get_project_prs_and_reviews.return_value,
            client.get_supervisor.return_value,
            client.get_outbox.return_value,
        ),
        silent=True,
    )

    # Switch to Reviews View
    window._set_active_view("reviews")

    # Select the Codex task and load its review & diff
    window.selected_project = "virtuoso-core-engine"
    window.selected_task_id = "task_codex_review_42"
    window._on_jump_to_task("task_codex_review_42")

    window.reviews_view.load_task_review(task_codex, SAMPLE_CODEX_DIFF)

    app.processEvents()

    # Capture window screenshot
    out_dir = os.path.abspath("docs")
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "virtuoso_v2_review_studio.png")

    pixmap = window.grab()
    pixmap.save(out_path, "PNG")
    print(f"Review Studio screenshot saved: {out_path} ({pixmap.width()}x{pixmap.height()})")

    window.close()


if __name__ == "__main__":
    capture_review_studio()
