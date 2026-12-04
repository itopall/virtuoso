"""Issue #179: the operator can name a new project when creating a task.

``POST /upload`` takes an optional ``new_project`` field. The daemon accepts
only a slug that no entry under the projects root already uses, then creates
the project the same way as an unnamed new project (``git init`` + first
commit). Choosing an existing project and the description-derived default
name are unchanged.
"""

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from fakes import FakeAdapter
from virtuoso.agents.registry import AgentRegistry
from virtuoso.configuration import Settings
from virtuoso.core.task_service import (
    CoordinationService,
    InvalidNewProjectName,
    NewProjectAlreadyExists,
)
from virtuoso.vcs.worktree import GitWorktreeManager
from web_legacy_fixture import legacy_create_app as create_app
from test_worktree_execution import definition


class NewProjectNameTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.projects.mkdir()
        selected = definition()
        self.registry = AgentRegistry([selected], default_agent=selected.key)
        self.registry.register_instance(selected, FakeAdapter(selected.key, []))

    def tearDown(self):
        self.temporary.cleanup()

    def service(self):
        return CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=self.registry,
            workspace_mode="worktree",
            workspace_manager=GitWorktreeManager(
                self.projects, self.projects / ".virtuoso" / "worktrees"
            ),
            event_outbox_retry_seconds=0,
        )

    def client(self):
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
        )
        return TestClient(create_app(settings=settings, service=self.service()))

    def entries(self):
        return sorted(path.name for path in self.projects.iterdir())

    def test_valid_names_are_accepted_and_stripped(self):
        service = self.service()
        for name in ("a", "7", "app", "my-app-2", "x" * 64):
            self.assertEqual(service.validate_new_project_name(f"  {name} "), name)

    def test_names_that_are_not_slugs_are_refused(self):
        service = self.service()
        for name in (
            "", "  ", "My-App", "my app", "my_app", "-app", "app-", "../app",
            "a/b", ".virtuoso", ".hidden", "çalışma", "x" * 65,
        ):
            with self.subTest(name=name), self.assertRaises(InvalidNewProjectName) as caught:
                service.validate_new_project_name(name)
            self.assertIsInstance(caught.exception, ValueError)

    def test_taken_name_is_refused_even_for_a_plain_file(self):
        (self.projects / "taken").mkdir()
        (self.projects / "file-entry").write_text("x", encoding="utf-8")
        service = self.service()
        for name in ("taken", "file-entry"):
            with self.subTest(name=name), self.assertRaises(NewProjectAlreadyExists):
                service.validate_new_project_name(name)

    def test_web_upload_creates_the_named_project(self):
        response = self.client().post(
            "/upload",
            data={"new_project": " smoke-20261204 ", "description": "add a file", "agent": "worker"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["project"], "smoke-20261204")
        self.assertTrue((self.projects / "smoke-20261204" / ".git").exists())
        # The description-derived slug was not used.
        self.assertNotIn("add-file", self.entries())

    def test_web_upload_refuses_an_existing_name_without_touching_it(self):
        existing = self.projects / "taken"
        existing.mkdir()
        (existing / "notes.txt").write_text("keep\n", encoding="utf-8")

        response = self.client().post(
            "/upload",
            data={"new_project": "taken", "description": "add", "agent": "worker"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("zaten var", response.json()["detail"])
        self.assertEqual(sorted(p.name for p in existing.iterdir()), ["notes.txt"])

    def test_web_upload_refuses_an_invalid_name_and_creates_nothing(self):
        response = self.client().post(
            "/upload",
            data={"new_project": "Benim Projem", "description": "add", "agent": "worker"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("geçersiz", response.json()["detail"])
        self.assertEqual([name for name in self.entries() if not name.startswith(".")], [])

    def test_web_upload_refuses_both_selected_and_new_project(self):
        (self.projects / "taken").mkdir()

        response = self.client().post(
            "/upload",
            data={
                "selected_project": "taken",
                "new_project": "fresh",
                "description": "add",
                "agent": "worker",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("ikisi birden", response.json()["detail"])
        self.assertNotIn("fresh", self.entries())

    def test_unknown_selected_project_is_still_refused(self):
        response = self.client().post(
            "/upload",
            data={"selected_project": "smoke", "description": "add", "agent": "worker"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "Geçersiz proje seçimi")
        self.assertNotIn("smoke", self.entries())


if __name__ == "__main__":
    unittest.main()
