import subprocess
import tempfile
import unittest
from pathlib import Path

from virtuoso.core.pilot import PilotCheckStatus
from virtuoso.pilot_host_verification import (
    canonical_repository_runtime_hygiene,
)
from virtuoso.storage.filesystem import atomic_write_json
from virtuoso.storage.project_store import ProjectStore


def git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout.strip()


class RuntimeStateHygieneTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.repository = self.projects / "demo"
        self.repository.mkdir(parents=True)
        git(self.repository, "init", "-b", "main")
        git(self.repository, "config", "user.name", "Virtuoso Test")
        git(self.repository, "config", "user.email", "test@example.invalid")
        (self.repository / "README.md").write_text("demo\n", encoding="utf-8")
        git(self.repository, "add", "README.md")
        git(self.repository, "commit", "-m", "initial")

    def tearDown(self):
        self.temporary.cleanup()

    def test_new_runtime_and_atomic_writes_leave_canonical_repository_clean(self):
        project = ProjectStore.from_name(self.projects, "demo")
        atomic_write_json(project.tasks_dir / "task_example" / "state.json", {"ok": True})
        project.log_action("worker", "test", "ok")
        project.update_handoff("worker", "completed")

        self.assertEqual(git(self.repository, "status", "--porcelain"), "")
        self.assertFalse(list((self.repository / ".ai").glob(".*.tmp")))
        check = canonical_repository_runtime_hygiene(self.projects)
        self.assertEqual(check.status, PilotCheckStatus.PASS)
        self.assertTrue(project.tasks_dir.is_relative_to(self.projects / ".virtuoso"))

    def test_verifier_warns_for_user_dirtiness_without_misclassifying_it(self):
        ProjectStore.from_name(self.projects, "demo")
        user_file = self.repository / "notes.txt"
        user_file.write_text("user work\n", encoding="utf-8")

        check = canonical_repository_runtime_hygiene(self.projects)

        self.assertEqual(check.status, PilotCheckStatus.WARN)
        self.assertEqual(check.details["known_runtime_paths"], [])
        self.assertEqual(user_file.read_text(), "user work\n")

    def test_verifier_fails_for_legacy_runtime_and_stale_atomic_temp_paths(self):
        legacy_task = self.repository / ".ai" / "tasks" / "task_old" / "state.json"
        legacy_task.parent.mkdir(parents=True)
        legacy_task.write_text("{}\n", encoding="utf-8")
        stale = self.repository / ".ai" / ".CONTEXT.md.agwcce86.tmp"
        stale.write_text("temporary\n", encoding="utf-8")

        check = canonical_repository_runtime_hygiene(self.projects)

        self.assertEqual(check.status, PilotCheckStatus.FAIL)
        paths = {item["path"] for item in check.details["known_runtime_paths"]}
        self.assertIn(".ai/tasks/task_old/state.json", paths)
        self.assertIn(".ai/.CONTEXT.md.agwcce86.tmp", paths)
        self.assertTrue(legacy_task.exists())
        self.assertTrue(stale.exists())

    def test_verifier_detects_tracked_runtime_modification_and_deleted_temp(self):
        ai = self.repository / ".ai"
        ai.mkdir()
        handoff = ai / "handoff.md"
        temporary = ai / ".CONTEXT.md.tracked.tmp"
        handoff.write_text("baseline\n", encoding="utf-8")
        temporary.write_text("baseline\n", encoding="utf-8")
        git(self.repository, "add", ".ai/handoff.md", ".ai/.CONTEXT.md.tracked.tmp")
        git(self.repository, "commit", "-m", "legacy runtime")
        handoff.write_text("runtime append\n", encoding="utf-8")
        temporary.unlink()

        check = canonical_repository_runtime_hygiene(self.projects)

        self.assertEqual(check.status, PilotCheckStatus.FAIL)
        paths = {item["path"] for item in check.details["known_runtime_paths"]}
        self.assertEqual(
            paths, {".ai/handoff.md", ".ai/.CONTEXT.md.tracked.tmp"}
        )


if __name__ == "__main__":
    unittest.main()
