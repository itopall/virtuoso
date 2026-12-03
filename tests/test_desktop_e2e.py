"""Automated End-to-End (E2E) integration test for Virtuoso Desktop with real backend."""

import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

# Force headless offscreen rendering for Qt
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import uvicorn
import env_guards  # noqa: E402
from qt_cleanup import dispose_widget  # noqa: E402

env_guards.require_pyside6_module()

from PySide6.QtWidgets import QApplication

from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
from virtuoso.configuration import Settings
from virtuoso.core.authorization import AuthorizationService
from virtuoso.core.task_service import CoordinationService
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.storage.authorization_policy import bootstrap_authorization_policy
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.ui.desktop.api_client import DesktopApiClient
from virtuoso.ui.desktop.main_window import VirtuosoMainWindow


class TestDesktopRealBackendE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.projects_dir = self.root / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)

        self.project_name = "e2e-live-proj"
        self.project = ProjectStore.from_name(self.projects_dir, self.project_name)
        self.project.initialize()

        self.task_store = TaskStore(self.project)
        self.task_id = "live_task_1"
        self.task_store.create_task("# Live task for E2E", agent="codex", task_id=self.task_id)

        self.task_store.record_attempt(
            self.task_id,
            1,
            {
                "attempt": 1,
                "agent": "codex",
                "started_at": "2026-11-04T12:00:00Z",
                "finished_at": "2026-11-04T12:00:05Z",
                "exit_code": 0,
                "stdout": "Running live worker...\ntoken: live_secret_xyz123\nFinished.",
                "stderr": "",
            }
        )

        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects_dir,
            agent_config=default_agent_config_path(),
            plugin_root=self.root / "plugins",
            web_principal="operator:local",
        )
        auth_store = bootstrap_authorization_policy(web_principal_id="operator:local", telegram_user_id=0)
        coordination = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects_dir,
            agent_registry=AgentRegistry.from_file(default_agent_config_path()),
            authorization=AuthorizationService(auth_store),
        )
        self.coordination = coordination
        fastapi_app = create_app(settings=settings, service=coordination)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]

        config = uvicorn.Config(app=fastapi_app, host="127.0.0.1", port=self.port, log_level="error")
        self.server = uvicorn.Server(config)
        self.server_thread = threading.Thread(target=self.server.run, daemon=True)
        self.server_thread.start()

        self.base_url = f"http://127.0.0.1:{self.port}"
        self.client = DesktopApiClient(base_url=self.base_url, timeout=3.0)

        for _ in range(50):
            try:
                if self.client.health().get("status") == "ok":
                    break
            except Exception:
                time.sleep(0.05)
            self.app.processEvents()

    def tearDown(self):
        self.server.should_exit = True
        self.server_thread.join(timeout=2)
        self.temp_dir.cleanup()

    def test_task_attachment_reaches_the_daemon_as_the_web_file_field(self):
        # The desktop's multipart body must parse like the Web form's "Dosya" field (#88).
        from types import SimpleNamespace
        from unittest.mock import patch

        attachment = self.root / 'görsel "ek".png'
        content = b"\x89PNG\r\n--virtuoso-not-a-boundary\r\n\x00\xff"
        attachment.write_bytes(content)
        submitted = SimpleNamespace(task_id="task_upload", project=self.project_name)
        with patch.object(self.coordination, "submit_task", return_value=submitted) as submit:
            result = self.client.submit_task(
                description="Ekteki ekran görüntüsünü incele",
                project=self.project_name,
                agent="codex",
                required_capabilities="code.modify",
                attachment_path=str(attachment),
            )
        self.assertEqual((result["task_id"], result["project"]), ("task_upload", self.project_name))
        args, kwargs = submit.call_args
        self.assertEqual(args[0], "Ekteki ekran görüntüsünü incele")
        self.assertEqual(kwargs["project_name"], self.project_name)
        self.assertEqual(kwargs["agent"], "codex")
        self.assertEqual(list(kwargs["required_capabilities"]), ["code.modify"])
        self.assertEqual(kwargs["asset_name"], "görsel _ek_.png")
        self.assertEqual(kwargs["asset_content"], content)

    def test_real_backend_end_to_end_read_only(self):
        # 1. Health check
        health = self.client.health()
        self.assertEqual(health.get("status"), "ok")

        # 2. Projects list
        projects = self.client.list_projects()
        self.assertIn(self.project_name, projects)

        # 3. Tasks list
        tasks = self.client.list_tasks(project=self.project_name)
        self.assertEqual(len(tasks), 1)
        returned_task_id = tasks[0].get("id") or tasks[0].get("state", {}).get("id")
        self.assertEqual(returned_task_id, self.task_id)

        # 4. Task logs with live redaction
        logs = self.client.get_task_logs(self.project_name, self.task_id, tail=20)
        self.assertIn("Attempt 1", logs["content"])
        self.assertNotIn("live_secret_xyz123", logs["content"])
        self.assertIn("token=[REDACTED]", logs["content"])

        # 5. UI Integration
        window = VirtuosoMainWindow(api_client=self.client, refresh_interval_ms=0, auto_fetch=False)
        window._handle_fetch_success((health, projects, tasks), silent=True)
        window._handle_task_detail_loaded((tasks[0], logs))
        window.show()
        self.app.processEvents()

        # Check tree widget contents populated from real backend
        self.assertEqual(window.tree_widget.topLevelItemCount(), 1)
        proj_item = window.tree_widget.topLevelItem(0)
        self.assertIn(self.project_name, proj_item.text(0))
        self.assertEqual(proj_item.childCount(), 1)
        task_item = proj_item.child(0)
        self.assertIn(self.task_id, task_item.text(0))

        # Check log editor populated with redacted logs
        log_text = window.log_text_edit.toPlainText()
        self.assertIn("Attempt 1", log_text)
        self.assertIn("token=[REDACTED]", log_text)
        self.assertNotIn("live_secret_xyz123", log_text)

        dispose_widget(window)


if __name__ == "__main__":
    unittest.main()
