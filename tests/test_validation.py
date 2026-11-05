import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from virtuoso.core.models import ValidationRequirement, ValidationStatus
from virtuoso.core.validation import (
    SERVICE_PYTHON_PLACEHOLDER,
    ValidationConfigurationError,
    ValidationPipeline,
    ValidationProfile,
)
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.validation_store import ValidationStore
from virtuoso.vcs.worktree import GitWorktreeManager


def git(cwd, *args):
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        (self.project.project_path / ".gitignore").write_text(".ai/\n")
        (self.project.project_path / "source.txt").write_text("base\n")
        git(self.project.project_path, "init")
        git(self.project.project_path, "config", "user.name", "Test")
        git(self.project.project_path, "config", "user.email", "test@example.invalid")
        git(self.project.project_path, "add", ".")
        git(self.project.project_path, "commit", "-m", "base")
        self.manager = GitWorktreeManager(
            self.projects, self.projects / ".virtuoso" / "worktrees"
        )
        task = TaskStore(self.project).create_task("work", agent="fake")
        self.workspace = self.manager.create_workspace(self.project, task.state.id, 1)
        (self.manager.workspace_path(self.workspace) / "source.txt").write_text("changed\n")
        self.workspace = self.manager.complete_workspace(
            self.project, task.state.id, self.workspace.workspace_id
        )

    def tearDown(self):
        self.temp.cleanup()

    def profile(self, checks):
        path = self.root / "validation.json"
        path.write_text(json.dumps({"profiles": {"default": {"checks": checks}}}))
        return ValidationProfile.from_file(path)

    def test_required_failure_optional_warning_and_durable_fingerprint(self):
        profile = self.profile([
            {"name": "required", "command": [sys.executable, "-c", "raise SystemExit(2)"], "timeout_seconds": 3, "required": True, "working_directory": "task_workspace"},
            {"name": "optional", "command": [sys.executable, "-c", "raise SystemExit(3)"], "timeout_seconds": 3, "required": False, "working_directory": "task_workspace"},
        ])

        result = ValidationPipeline(profile, self.manager).run(self.project, self.workspace)

        self.assertEqual(result.status, ValidationStatus.FAILED)
        self.assertTrue(result.workspace_fingerprint.startswith("sha256:"))
        self.assertEqual(len(result.checks), 2)
        persisted = ValidationStore(self.project).get(
            self.workspace.task_id, result.validation_id
        )
        self.assertEqual(persisted.status, ValidationStatus.FAILED)

    def test_optional_failure_does_not_fail_pipeline_and_output_is_bounded(self):
        profile = self.profile([
            {"name": "warning", "command": [sys.executable, "-c", "import sys; print('x'*3000, file=sys.stderr); raise SystemExit(1)"], "timeout_seconds": 3, "required": False, "working_directory": "task_workspace"}
        ])
        result = ValidationPipeline(profile, self.manager).run(self.project, self.workspace)
        self.assertEqual(result.status, ValidationStatus.PASSED)
        self.assertLessEqual(len(result.checks[0].message), 1000)

    def test_invalid_profile_rejects_shell_string_and_canonical_cwd(self):
        for check in (
            {"name": "bad", "command": "echo unsafe", "timeout_seconds": 1, "required": True, "working_directory": "task_workspace"},
            {"name": "bad", "command": ["echo"], "timeout_seconds": 1, "required": True, "working_directory": "canonical_project"},
        ):
            with self.subTest(check=check):
                with self.assertRaises(ValidationConfigurationError):
                    self.profile([check])

    def test_service_python_placeholder_resolves_and_preserves_remaining_argv(self):
        remaining = ["-c", "import sys; raise SystemExit(0)", "literal-argument"]

        profile = self.profile([{
            "name": "controlled-python",
            "command": [SERVICE_PYTHON_PLACEHOLDER, *remaining],
            "timeout_seconds": 3,
            "required": True,
            "working_directory": "task_workspace",
        }])
        result = ValidationPipeline(profile, self.manager).run(
            self.project, self.workspace
        )

        self.assertEqual(profile.checks[0].command[0], sys.executable)
        self.assertEqual(profile.checks[0].command[1:], remaining)
        self.assertEqual(result.status, ValidationStatus.PASSED)

    def test_unknown_or_misplaced_command_placeholders_fail_closed(self):
        commands = (
            ["@UNKNOWN_VALIDATION_EXECUTABLE@", "--version"],
            [sys.executable, SERVICE_PYTHON_PLACEHOLDER],
            [sys.executable, "--option=@UNKNOWN_VALUE@"],
        )
        for command in commands:
            with self.subTest(command=command):
                with self.assertRaisesRegex(
                    ValidationConfigurationError, "unsupported placeholder"
                ):
                    self.profile([{
                        "name": "unsupported-placeholder",
                        "command": command,
                        "timeout_seconds": 3,
                        "required": True,
                        "working_directory": "task_workspace",
                    }])

    def test_normal_command_without_placeholder_is_unchanged(self):
        command = [sys.executable, "-c", "raise SystemExit(0)"]

        profile = self.profile([{
            "name": "normal-python",
            "command": command,
            "timeout_seconds": 3,
            "required": True,
            "working_directory": "task_workspace",
        }])
        result = ValidationPipeline(profile, self.manager).run(
            self.project, self.workspace
        )

        self.assertEqual(profile.checks[0].command, command)
        self.assertEqual(result.status, ValidationStatus.PASSED)

    def test_unittest_profile_derives_test_generation_guidance(self):
        profile = self.profile([{
            "name": "python-unittest-discovery",
            "command": [
                SERVICE_PYTHON_PLACEHOLDER, "-m", "unittest", "discover"
            ],
            "timeout_seconds": 10,
            "required": True,
            "working_directory": "task_workspace",
        }])

        guidance = profile.test_generation_guidance()

        self.assertIn("python-unittest-discovery", guidance)
        self.assertIn("standard-library unittest", guidance)
        self.assertIn("Do not import or require pytest", guidance)

    def test_generic_profile_guidance_does_not_invent_unittest_or_pytest(self):
        profile = self.profile([{
            "name": "repository-test-command",
            "command": [sys.executable, "-c", "raise SystemExit(0)"],
            "timeout_seconds": 10,
            "required": True,
            "working_directory": "task_workspace",
        }])

        guidance = profile.test_generation_guidance()

        self.assertIn("repository-test-command", guidance)
        self.assertNotIn("standard-library unittest", guidance)
        self.assertNotIn("pytest", guidance)

    def test_zero_checks_are_not_configured_when_validation_is_required(self):
        result = ValidationPipeline(self.profile([]), self.manager).run(
            self.project,
            self.workspace,
            requirement=ValidationRequirement.REQUIRED,
        )

        self.assertEqual(result.status, ValidationStatus.NOT_CONFIGURED)
        self.assertFalse(result.allows_progression)
        self.assertEqual(result.checks, [])
        self.assertIn("no executable checks", result.summary)

    def test_read_only_work_is_explicitly_validation_not_required(self):
        result = ValidationPipeline(self.profile([]), self.manager).run(
            self.project,
            self.workspace,
            requirement=ValidationRequirement.NOT_REQUIRED,
        )

        self.assertEqual(result.status, ValidationStatus.NOT_REQUIRED)
        self.assertTrue(result.allows_progression)
        self.assertEqual(result.requirement, ValidationRequirement.NOT_REQUIRED)
        self.assertEqual(result.checks, [])

    def test_configured_python_unittest_discovery_runs_and_passes(self):
        path = self.manager.workspace_path(self.workspace)
        (path / "test_calculator.py").write_text(
            "import unittest\n\n"
            "class CalculatorTests(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(2 + 3, 5)\n",
            encoding="utf-8",
        )
        self.workspace = self.manager.complete_workspace(
            self.project, self.workspace.task_id, self.workspace.workspace_id
        )
        profile = self.profile([
            {
                "name": "python-unittest-discovery",
                "command": [sys.executable, "-m", "unittest", "discover"],
                "timeout_seconds": 10,
                "required": True,
                "working_directory": "task_workspace",
                "env": {"PYTHONDONTWRITEBYTECODE": "1"},
            }
        ])

        result = ValidationPipeline(profile, self.manager).run(
            self.project, self.workspace
        )

        self.assertEqual(result.status, ValidationStatus.PASSED)
        self.assertEqual(len(result.checks), 1)
        self.assertEqual(result.checks[0].name, "python-unittest-discovery")
        self.assertEqual(result.checks[0].status, "passed")

    def test_failing_python_unittest_discovery_blocks_progression(self):
        path = self.manager.workspace_path(self.workspace)
        (path / "test_failure.py").write_text(
            "import unittest\n\n"
            "class FailureTests(unittest.TestCase):\n"
            "    def test_failure(self):\n"
            "        self.fail('expected failure')\n",
            encoding="utf-8",
        )
        self.workspace = self.manager.complete_workspace(
            self.project, self.workspace.task_id, self.workspace.workspace_id
        )
        profile = self.profile([
            {
                "name": "python-unittest-discovery",
                "command": [sys.executable, "-m", "unittest", "discover"],
                "timeout_seconds": 10,
                "required": True,
                "working_directory": "task_workspace",
                "env": {
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONNOUSERSITE": "1",
                },
            }
        ])

        result = ValidationPipeline(profile, self.manager).run(
            self.project, self.workspace
        )

        self.assertEqual(result.status, ValidationStatus.FAILED)
        self.assertFalse(result.allows_progression)
        self.assertEqual(result.checks[0].status, "failed")

    def test_default_repository_validation_config_uses_safe_service_python(self):
        repo_root = Path(__file__).resolve().parents[1]
        config_path = repo_root / "config" / "validation.json"

        raw_payload = json.loads(config_path.read_text(encoding="utf-8"))
        default_profile = raw_payload["profiles"]["default"]
        discovery_check = next(
            check for check in default_profile["checks"]
            if check["name"] == "python-unittest-discovery"
        )
        self.assertEqual(
            discovery_check["command"][0],
            SERVICE_PYTHON_PLACEHOLDER,
            "Default validation profile must use portable @VIRTUOSO_SERVICE_PYTHON@ rather than hardcoded 'python'",
        )
        self.assertNotIn(
            "python",
            [c["command"][0] for c in default_profile["checks"]],
            "Default validation checks must not invoke bare 'python' executable",
        )

        profile = ValidationProfile.from_file(config_path)
        resolved_check = next(
            c for c in profile.checks if c.name == "python-unittest-discovery"
        )
        self.assertEqual(resolved_check.command[0], sys.executable)

        path = self.manager.workspace_path(self.workspace)
        (path / "test_portable.py").write_text(
            "import unittest\n\n"
            "class PortableValidationTests(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        self.workspace = self.manager.complete_workspace(
            self.project, self.workspace.task_id, self.workspace.workspace_id
        )
        result = ValidationPipeline(profile, self.manager).run(
            self.project, self.workspace
        )
        self.assertEqual(result.status, ValidationStatus.PASSED)
        self.assertTrue(result.allows_progression)
        self.assertEqual(result.checks[0].status, "passed")
        self.assertEqual(result.checks[0].exit_code, 0)


if __name__ == "__main__":
    unittest.main()
