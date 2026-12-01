"""Issue #44: a task for a project that is not a Git repository is refused at creation.

In worktree mode every task runs in a Git worktree of the project. A project
directory without its own repository used to accept the task and then block it
with ``not a git repository``. Creation must refuse it with a readable message,
the same through the service, the Web/API route and (via that route) the desktop.
"""

import subprocess
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from fakes import FakeAdapter
from virtuoso.agents.registry import AgentRegistry
from virtuoso.configuration import Settings
from virtuoso.core.task_service import CoordinationService, ProjectNotGitRepository
from virtuoso.vcs.worktree import GitWorktreeManager
from web_legacy_fixture import legacy_create_app as create_app
from test_worktree_execution import definition


def git(cwd: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=cwd, check=True, capture_output=True)


class NonGitProjectSubmitTests(unittest.TestCase):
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

    def service(self, workspace_mode="worktree"):
        manager = (
            GitWorktreeManager(self.projects, self.projects / ".virtuoso" / "worktrees")
            if workspace_mode == "worktree"
            else None
        )
        return CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=self.registry,
            workspace_mode=workspace_mode,
            workspace_manager=manager,
            event_outbox_retry_seconds=0,
        )

    def plain_project(self, name="plain"):
        path = self.projects / name
        path.mkdir()
        (path / "notes.txt").write_text("not versioned\n", encoding="utf-8")
        return path

    def test_existing_non_git_project_is_refused_without_creating_a_task(self):
        path = self.plain_project()

        with self.assertRaises(ProjectNotGitRepository) as caught:
            self.service().submit_task("add a file", project_name="plain")

        message = str(caught.exception)
        self.assertIn("plain", message)
        self.assertIn("Git deposu değil", message)
        self.assertIn("git init", message)
        self.assertIsInstance(caught.exception, ValueError)
        # Nothing written into the user's directory and no task recorded.
        self.assertEqual(sorted(p.name for p in path.iterdir()), ["notes.txt"])

    def test_project_nested_inside_another_repository_is_refused(self):
        git(self.projects, "init", "-q")
        self.plain_project("nested")

        with self.assertRaises(ProjectNotGitRepository):
            self.service().submit_task("add a file", project_name="nested")

    def test_git_project_and_new_project_are_still_accepted(self):
        path = self.plain_project("versioned")
        git(path, "init", "-q")
        service = self.service()

        accepted = service.submit_task("add a file", project_name="versioned")
        created = service.submit_task("start fresh", project_name="brand-new")

        self.assertEqual(accepted.project, "versioned")
        self.assertEqual(created.project, "brand-new")
        self.assertTrue((self.projects / "brand-new" / ".git").exists())

    def test_shared_mode_keeps_accepting_non_git_projects(self):
        self.plain_project()

        submission = self.service("shared").submit_task("add a file", project_name="plain")

        self.assertEqual(submission.project, "plain")

    def test_web_upload_returns_readable_400(self):
        self.plain_project()
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
        )
        client = TestClient(create_app(settings=settings, service=self.service()))

        response = client.post(
            "/upload",
            data={"selected_project": "plain", "description": "add", "agent": "worker"},
        )

        self.assertEqual(response.status_code, 400)
        detail = response.json()["detail"]
        self.assertIn("Git deposu değil", detail)
        self.assertNotIn("Traceback", detail)


if __name__ == "__main__":
    unittest.main()
