"""Unit tests for desktop-related gateway endpoints."""

import tempfile
import unittest
from pathlib import Path

from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
from virtuoso.configuration import Settings
from virtuoso.core.authorization import AuthorizationService, Capability, Principal, PrincipalType
from virtuoso.core.task_service import CoordinationService
from virtuoso.gateways.web import create_app
from virtuoso.storage.authorization_policy import bootstrap_authorization_policy
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore


class DesktopGatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.settings = Settings(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_config=default_agent_config_path(),
            plugin_root=self.root / "plugins",
            web_principal="operator:local",
        )
        self.auth_store = bootstrap_authorization_policy(
            web_principal_id="operator:local",
            telegram_user_id=0,
        )
        self.coordination = CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=AgentRegistry.from_file(default_agent_config_path()),
            authorization=AuthorizationService(self.auth_store),
        )
        self.app = create_app(settings=self.settings, service=self.coordination)

    def tearDown(self):
        self.temp_dir.cleanup()

    def endpoint(self, path: str, method: str = "GET"):
        for route in self.app.routes:
            if route.path == path and method in getattr(route, "methods", set()):
                return route.endpoint
        raise AssertionError(f"Route not found: {method} {path}")

    def test_health_endpoint(self):
        fn = self.endpoint("/health", "GET")
        res = fn()
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["service"], "virtuoso-daemon")
        self.assertEqual(res["principal"], "operator:local")

    def test_projects_endpoint(self):
        fn = self.endpoint("/projects", "GET")
        res = fn()
        self.assertEqual(res, {"projects": []})

        # Create a project
        p = ProjectStore.from_name(self.root / "projects", "sample-project")
        p.initialize()
        res2 = fn()
        self.assertEqual(res2, {"projects": ["sample-project"]})

    def test_task_logs_endpoint(self):
        project = ProjectStore.from_name(self.root / "projects", "proj-alpha")
        project.initialize()
        task_store = TaskStore(project)
        record = task_store.create_task("# Task 1", agent="codex", task_id="task_1")

        # Record an attempt with stdout and sensitive token
        task_store.record_attempt(
            "task_1",
            1,
            {
                "attempt": 1,
                "agent": "codex",
                "started_at": "2026-11-04T12:00:00Z",
                "finished_at": "2026-11-04T12:00:10Z",
                "exit_code": 0,
                "stdout": "Running tests...\napi_key: secret_token_xyz123\nValidation PASSED",
                "stderr": "",
            }
        )

        fn = self.endpoint("/tasks/{project}/{task_id}/logs", "GET")
        logs = fn(project="proj-alpha", task_id="task_1", tail=100)

        self.assertEqual(logs["task_id"], "task_1")
        self.assertEqual(logs["project"], "proj-alpha")
        self.assertEqual(logs["attempts_count"], 1)

        content = logs["content"]
        self.assertIn("Attempt 1", content)
        self.assertIn("Agent: codex", content)
        self.assertIn("Validation PASSED", content)
        # Verify secret token was redacted
        self.assertNotIn("secret_token_xyz123", content)
        self.assertIn("api_key=[REDACTED]", content)

    def test_task_logs_tail_restriction(self):
        project = ProjectStore.from_name(self.root / "projects", "proj-beta")
        project.initialize()
        task_store = TaskStore(project)
        record = task_store.create_task("# Task 2", agent="codex", task_id="task_2")

        # Generate 50 lines of log
        long_output = "\n".join(f"Line {i}" for i in range(50))
        task_store.record_attempt(
            "task_2",
            1,
            {
                "attempt": 1,
                "agent": "codex",
                "started_at": "2026-11-04T12:00:00Z",
                "finished_at": "2026-11-04T12:00:10Z",
                "exit_code": 0,
                "stdout": long_output,
                "stderr": "",
            }
        )

        fn = self.endpoint("/tasks/{project}/{task_id}/logs", "GET")
        logs = fn(project="proj-beta", task_id="task_2", tail=5)
        self.assertEqual(logs["returned_lines"], 5)
        self.assertIn("Line 49", logs["content"])
        self.assertNotIn("Line 10", logs["content"])


if __name__ == "__main__":
    unittest.main()
