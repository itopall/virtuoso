import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fakes import ScriptAdapter
from virtuoso.agents.antigravity import AntigravityAdapter
from virtuoso.agents.base import AgentCapability, BaseAgentAdapter
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.claude import ClaudeAdapter
from virtuoso.agents.codex import CodexAdapter
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.authorization import Principal
from virtuoso.core.models import ExecutionResult, TaskStatus, WorkspaceStatus
from virtuoso.core.supervisor import TaskSupervisor
from virtuoso.core.task_service import CoordinationService, ProjectNotGitRepository
from virtuoso.core.validation import (
    ValidationCheck,
    ValidationPipeline,
    ValidationProfile,
)
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.outbox import OutboxStore
from virtuoso.storage.lease import SupervisorLease
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.review_store import InvalidReviewTransition
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.vcs.worktree import GitWorktreeManager


def git(cwd: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr or completed.stdout)
    return completed.stdout.strip()


def definition(key="worker", **overrides):
    values = {
        "key": key,
        "adapter_path": "tests.fakes:FakeAdapter",
        "display_name": key,
        "enabled": True,
        "executable": key,
        "timeout_seconds": 5,
    }
    values.update(overrides)
    return AgentDefinition(**values)


class ParallelWritingAdapter:
    def __init__(self, expected=2, delay=0):
        self.expected = expected
        self.delay = delay
        self.release = threading.Event()
        self.all_started = threading.Event()
        self.paths = {}
        self.calls = 0
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()

    def execute(
        self, task_path, project_path, *, control=None, execution_path=None
    ):
        workspace = Path(execution_path).resolve()
        task_id = Path(task_path).parent.name
        with self.lock:
            self.calls += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.paths[task_id] = workspace
            if self.active >= self.expected:
                self.all_started.set()
        if self.delay:
            deadline = time.monotonic() + self.delay
            while time.monotonic() < deadline:
                with self.lock:
                    if self.active >= self.expected:
                        break
                time.sleep(0.01)
            time.sleep(self.delay)
        else:
            self.release.wait(timeout=5)
        (workspace / f"result-{task_id}.txt").write_text(
            task_id, encoding="utf-8"
        )
        with self.lock:
            self.active -= 1
        return ExecutionResult(True, "worker", 0, stdout="done")


class RetryWorkspaceAdapter:
    def __init__(self):
        self.paths = []

    def execute(
        self, task_path, project_path, *, control=None, execution_path=None
    ):
        workspace = Path(execution_path).resolve()
        self.paths.append(workspace)
        if len(self.paths) == 1:
            (workspace / "attempt-one.txt").write_text("dirty", encoding="utf-8")
            return ExecutionResult(
                False, "worker", 2, stderr="first failure", error_type="nonzero_exit"
            )
        if (workspace / "attempt-one.txt").exists():
            return ExecutionResult(
                False,
                "worker",
                3,
                stderr="retry reused dirty workspace",
                error_type="workspace_invalid",
            )
        (workspace / "retry-success.txt").write_text("done\n", encoding="utf-8")
        return ExecutionResult(True, "worker", 0, stdout="retry succeeded")


class PrimaryFallbackAdapter:
    def __init__(self, shared):
        self.shared = shared

    def execute(
        self, task_path, project_path, *, control=None, execution_path=None
    ):
        workspace = Path(execution_path).resolve()
        self.shared.append(workspace)
        (workspace / "fallback-marker.txt").write_text("primary", encoding="utf-8")
        return ExecutionResult(
            False, "primary", 2, stderr="fallback", error_type="nonzero_exit"
        )


class SecondaryFallbackAdapter:
    def __init__(self, shared):
        self.shared = shared

    def execute(
        self, task_path, project_path, *, control=None, execution_path=None
    ):
        workspace = Path(execution_path).resolve()
        self.shared.append(workspace)
        if not (workspace / "fallback-marker.txt").is_file():
            return ExecutionResult(
                False,
                "secondary",
                3,
                stderr="marker missing",
                error_type="workspace_invalid",
            )
        return ExecutionResult(True, "secondary", 0, stdout="continued")


class NoEffectThenWriteAdapter:
    def __init__(self, write_on_call=None):
        self.calls = 0
        self.write_on_call = write_on_call

    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        self.calls += 1
        if self.calls == self.write_on_call:
            (Path(execution_path) / "effect.txt").write_text(
                "required effect\n", encoding="utf-8"
            )
        return ExecutionResult(True, "worker", 0, stdout="process completed")


class GeneratedArtifactOnlyAdapter:
    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        cache = Path(execution_path) / "__pycache__"
        cache.mkdir()
        (cache / "calculator.cpython-310.pyc").write_bytes(b"runtime")
        (Path(execution_path) / "standalone.pyo").write_bytes(b"runtime")
        return ExecutionResult(True, "worker", 0, stdout="process completed")


class AccessCapturingAdapter:
    def __init__(self):
        self.policies = []

    def execute(
        self,
        task_path,
        project_path,
        *,
        control=None,
        execution_path=None,
        execution_context=None,
        workspace_access=None,
    ):
        self.policies.append(workspace_access)
        return ExecutionResult(True, "worker", 0, stdout="inspection complete")


class ContextAwareWritingAdapter(BaseAgentAdapter):
    bounded_workspace_write_supported = True

    def __init__(self, key="worker"):
        super().__init__(key, key, sys.executable, 5)
        self.prompts = []
        self.deliveries = []
        self.workspace_access_policies = []

    def detect(self):
        return AgentCapability(
            True,
            sys.executable,
            "python",
            True,
            workspace_write_supported=True,
        )

    def execute(
        self,
        task_path,
        project_path,
        *,
        control=None,
        execution_path=None,
        execution_context=None,
        workspace_access=None,
    ):
        self.deliveries.append(execution_context)
        self.workspace_access_policies.append(workspace_access)
        return super().execute(
            task_path,
            project_path,
            control=control,
            execution_path=execution_path,
            execution_context=execution_context,
            workspace_access=workspace_access,
        )

    def build_command(self, executable, prompt, project_path, workspace_access):
        self.prompts.append(prompt)
        script = (
            "from pathlib import Path; import os, subprocess, sys; "
            "Path('calculator.py').write_text('def add(a, b):\\n    return a + b\\n\\n'"
            "+ 'def subtract(a, b):\\n    return a - b\\n'); "
            "Path('test_calculator.py').write_text('import unittest\\n'"
            "+ 'from calculator import add, subtract\\n\\n'"
            "+ 'class CalculatorTests(unittest.TestCase):\\n'"
            "+ '    def test_add(self): self.assertEqual(add(2, 3), 5)\\n'"
            "+ '    def test_subtract(self): self.assertEqual(subtract(5, 3), 2)\\n'); "
            # The fake agent deliberately leaves a __pycache__ behind so the
            # test can prove generated runtime artifacts are tolerated. Drop an
            # inherited PYTHONDONTWRITEBYTECODE so that outcome does not depend
            # on the caller's environment.
            "env = {k: v for k, v in os.environ.items() "
            "if k != 'PYTHONDONTWRITEBYTECODE'}; "
            "subprocess.run([sys.executable, '-m', 'unittest', 'discover'], "
            "check=True, env=env)"
        )
        return [executable, "-c", script]


class CodexExecutionRunner:
    def __init__(self, *, succeeds):
        self.succeeds = succeeds
        self.execution_calls = []

    def run(self, argv, **kwargs):
        arguments = list(argv)
        if arguments[1:] == ["--version"]:
            return ExecutionResult(True, "codex", 0, stdout="codex-cli 0.147.0")
        if arguments[1:] == ["--help"]:
            return ExecutionResult(
                True,
                "codex",
                0,
                stdout=(
                    "--sandbox read-only workspace-write\n"
                    "--ask-for-approval never\n"
                ),
            )
        if arguments[1:] == ["exec", "--help"]:
            return ExecutionResult(
                True,
                "codex",
                0,
                stdout=(
                    "Run Codex non-interactively\n"
                    "--cd --ephemeral --ignore-user-config --color\n"
                ),
            )
        if arguments[-1] == "--version":
            return ExecutionResult(
                True, "codex", 0, stdout="codex-cli-exec 0.147.0"
            )

        self.execution_calls.append((arguments, kwargs))
        if not self.succeeds:
            return ExecutionResult(
                False,
                "codex",
                2,
                stderr="controlled Codex failure",
                error_type="nonzero_exit",
            )
        workspace = Path(kwargs["cwd"])
        (workspace / "multiply.py").write_text(
            "def multiply(a, b):\n    return a * b\n", encoding="utf-8"
        )
        (workspace / "test_multiply.py").write_text(
            "import unittest\n\n"
            "from multiply import multiply\n\n\n"
            "class MultiplyTests(unittest.TestCase):\n"
            "    def test_multiply(self):\n"
            "        self.assertEqual(multiply(6, 7), 42)\n",
            encoding="utf-8",
        )
        return ExecutionResult(True, "codex", 0, stdout="completed")


class AntigravityExecutionRunner:
    def __init__(self, *, outcome="success"):
        self.outcome = outcome
        self.execution_calls = []

    def run(self, argv, **kwargs):
        arguments = list(argv)
        if arguments[1:] == ["--version"]:
            return ExecutionResult(True, "antigravity", 0, stdout="1.5.24")
        if arguments[1:] == ["--help"]:
            return ExecutionResult(
                True,
                "antigravity",
                0,
                stdout=(
                    "--add-dir Add a directory to the workspace\n"
                    "--mode accept-edits plan\n"
                    "--print Run non-interactively\n"
                    "--sandbox Enable terminal restrictions\n"
                ),
            )
        if arguments[-1] == "--version":
            return ExecutionResult(True, "antigravity", 0, stdout="1.5.24")

        self.execution_calls.append((arguments, kwargs))
        if self.outcome == "authentication_failure":
            return ExecutionResult(
                False,
                "antigravity",
                1,
                stderr="authentication required",
                error_type="nonzero_exit",
            )
        if self.outcome == "no_changes":
            return ExecutionResult(True, "antigravity", 0, stdout="completed")

        workspace = Path(kwargs["cwd"]).resolve()
        (workspace / "multiply.py").write_text(
            "def multiply(a, b):\n    return a * b\n", encoding="utf-8"
        )
        (workspace / "test_multiply.py").write_text(
            "import unittest\n\n"
            "from multiply import multiply\n\n\n"
            "class MultiplyTests(unittest.TestCase):\n"
            "    def test_multiply(self):\n"
            "        self.assertEqual(multiply(6, 7), 42)\n",
            encoding="utf-8",
        )
        return ExecutionResult(True, "antigravity", 0, stdout="completed")


class WorktreeExecutionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        (self.project.project_path / ".gitignore").write_text(
            ".ai/\n", encoding="utf-8"
        )
        (self.project.project_path / "source.txt").write_text(
            "canonical\n", encoding="utf-8"
        )
        git(self.project.project_path, "init")
        git(self.project.project_path, "config", "user.name", "Virtuoso Test")
        git(
            self.project.project_path,
            "config",
            "user.email",
            "virtuoso@example.invalid",
        )
        git(self.project.project_path, "add", ".gitignore", "source.txt")
        git(self.project.project_path, "commit", "-m", "initial")
        self.manager = GitWorktreeManager(
            self.projects, self.projects / ".virtuoso" / "worktrees"
        )

    def tearDown(self):
        self.temporary.cleanup()

    def service(self, adapter, registry=None, validation_pipeline=None):
        if registry is None:
            selected = definition()
            registry = AgentRegistry([selected], default_agent=selected.key)
            registry.register_instance(selected, adapter)
        return CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
            workspace_mode="worktree",
            workspace_manager=self.manager,
            validation_pipeline=validation_pipeline,
            event_outbox_retry_seconds=0,
        )

    def test_dependency_snapshot_equal_to_base_is_valid_noop_composition(self):
        service = self.service(ParallelWritingAdapter(expected=1))
        submission = service.submit_task("dependent", project_name="demo")
        head = git(self.project.project_path, "rev-parse", "HEAD")

        workspace = self.manager.create_workspace(
            self.project,
            submission.task_id,
            1,
            dependency_snapshots=(head,),
            composition_order=("node_read_only",),
        )

        self.assertEqual(workspace.status, WorkspaceStatus.READY)
        self.assertEqual(workspace.base_revision, head)
        self.assertEqual(workspace.composed_base_commit, head)
        self.assertEqual(git(self.manager.workspace_path(workspace), "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.manager.workspace_path(workspace), "status", "--porcelain"), "")

    def test_same_project_tasks_execute_in_parallel_in_distinct_worktrees(self):
        adapter = ParallelWritingAdapter(expected=2)
        service = self.service(adapter)
        first = service.submit_task("first", project_name="demo")
        second = service.submit_task("second", project_name="demo")
        supervisor = TaskSupervisor(service, max_parallel_tasks=2)
        worker = threading.Thread(target=supervisor.run_once)
        worker.start()
        self.assertTrue(adapter.all_started.wait(timeout=5))
        health = supervisor.runtime.read_health()
        self.assertEqual(health["active_task_count"], 2)
        adapter.release.set()
        worker.join(timeout=10)

        self.assertFalse(worker.is_alive())
        self.assertEqual(adapter.max_active, 2)
        self.assertEqual(len(set(adapter.paths.values())), 2)
        tasks = TaskStore(self.project)
        self.assertEqual(tasks.get_task(first.task_id).state.status, TaskStatus.SUCCEEDED)
        self.assertEqual(tasks.get_task(second.task_id).state.status, TaskStatus.SUCCEEDED)
        self.assertEqual(
            (self.project.project_path / "source.txt").read_text(), "canonical\n"
        )
        self.assertFalse(list(self.project.project_path.glob("result-*.txt")))
        records, issues = WorkspaceStore(self.project).scan()
        self.assertFalse(issues)
        self.assertEqual(len(records), 2)
        self.assertTrue(all(item.status == WorkspaceStatus.COMPLETED for item in records))
        outbox, outbox_issues = OutboxStore(self.project).scan()
        self.assertFalse(outbox_issues)
        terminal = [item for item in outbox if item.event_name == "task.completed"]
        self.assertEqual(len(terminal), 2)
        self.assertEqual(len({item.event_id for item in terminal}), 2)
        audit_ids = [
            item.get("event_id")
            for item in read_audit_log(self.project.log_path)
            if item.get("event") == "task.completed"
        ]
        self.assertEqual(len(audit_ids), len(set(audit_ids)))

    def test_max_parallel_tasks_is_bounded_across_five_tasks(self):
        adapter = ParallelWritingAdapter(expected=2, delay=0.25)
        service = self.service(adapter)
        submissions = [
            service.submit_task(str(index), project_name="demo") for index in range(5)
        ]
        supervisor = TaskSupervisor(service, max_parallel_tasks=2)

        self.assertEqual(supervisor.run_once(), 2)
        self.assertEqual(supervisor.run_once(), 2)
        self.assertEqual(supervisor.run_once(), 1)

        self.assertEqual(adapter.calls, 5)
        self.assertEqual(adapter.max_active, 2)
        tasks = TaskStore(self.project)
        self.assertTrue(
            all(
                tasks.get_task(item.task_id).state.status == TaskStatus.SUCCEEDED
                for item in submissions
            )
        )

    def test_ten_callers_claim_one_task_once(self):
        adapter = ParallelWritingAdapter(expected=1)
        service = self.service(adapter)
        submission = service.submit_task("one", project_name="demo")
        outcomes = []

        def execute():
            outcomes.append(service.execute_task("demo", submission.task_id))

        threads = [threading.Thread(target=execute) for _ in range(10)]
        for thread in threads:
            thread.start()
        self.assertTrue(adapter.all_started.wait(timeout=5))
        adapter.release.set()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(adapter.calls, 1)
        self.assertEqual(
            sum(item.result.error_type == "task_not_runnable" for item in outcomes),
            9,
        )
        records, _ = WorkspaceStore(self.project).scan(submission.task_id)
        self.assertEqual(len(records), 1)

    def test_dirty_and_non_git_projects_block_before_agent_execution(self):
        adapter = ParallelWritingAdapter(expected=1)
        service = self.service(adapter)
        dirty = service.submit_task("dirty", project_name="demo")
        (self.project.project_path / "source.txt").write_text(
            "user change\n", encoding="utf-8"
        )

        dirty_outcome = service.execute_task("demo", dirty.task_id)

        self.assertEqual(dirty_outcome.result.error_type, "workspace_dirty_repository")
        self.assertEqual(adapter.calls, 0)
        self.assertEqual(
            TaskStore(self.project).get_task(dirty.task_id).state.status,
            TaskStatus.BLOCKED,
        )
        self.assertEqual(
            (self.project.project_path / "source.txt").read_text(), "user change\n"
        )

        plain = ProjectStore.from_name(self.projects, "plain")
        plain_service = self.service(adapter)
        # Issue #44: creation refuses a project that is not a Git repository.
        with self.assertRaises(ProjectNotGitRepository):
            plain_service.submit_task("plain", project_name="plain")
        self.assertEqual(list(TaskStore(plain).iter_tasks()), [])
        # The execution-time guard still blocks a task whose repository was
        # removed after the task was created.
        git(plain.project_path, "init")
        # Issue #119: creation also needs a commit to branch the worktree from.
        git(
            plain.project_path,
            "-c", "user.name=Virtuoso Test",
            "-c", "user.email=virtuoso@example.invalid",
            "commit", "--allow-empty", "-m", "initial",
        )
        non_git = plain_service.submit_task("plain", project_name="plain")
        shutil.rmtree(plain.project_path / ".git")
        non_git_outcome = plain_service.execute_task("plain", non_git.task_id)
        self.assertEqual(
            non_git_outcome.result.error_type, "workspace_non_git_repository"
        )
        self.assertEqual(TaskStore(plain).get_task(non_git.task_id).state.status, TaskStatus.BLOCKED)
        self.assertEqual(adapter.calls, 0)

    def test_manual_retry_uses_new_clean_workspace_and_preserves_first(self):
        adapter = RetryWorkspaceAdapter()
        service = self.service(adapter)
        submission = service.submit_task("retry", project_name="demo")

        first = service.execute_task("demo", submission.task_id)
        service.retry_task("demo", submission.task_id)
        second = service.execute_task("demo", submission.task_id)

        self.assertFalse(first.success)
        self.assertTrue(second.success)
        self.assertEqual(len(adapter.paths), 2)
        self.assertNotEqual(adapter.paths[0], adapter.paths[1])
        self.assertTrue((adapter.paths[0] / "attempt-one.txt").exists())
        self.assertFalse((adapter.paths[1] / "attempt-one.txt").exists())
        records, _ = WorkspaceStore(self.project).scan(submission.task_id)
        self.assertEqual(len(records), 2)
        self.assertEqual({item.attempt for item in records}, {1, 2})

    def test_fallback_agents_share_one_workspace_generation(self):
        shared = []
        primary = definition(
            "primary", fallback=["secondary"], fallback_on=["nonzero_exit"]
        )
        secondary = definition("secondary")
        registry = AgentRegistry([primary, secondary], default_agent="primary")
        registry.register_instance(primary, PrimaryFallbackAdapter(shared))
        registry.register_instance(secondary, SecondaryFallbackAdapter(shared))
        service = self.service(None, registry=registry)
        submission = service.submit_task(
            "fallback", project_name="demo", agent="primary"
        )

        outcome = service.execute_task("demo", submission.task_id)

        self.assertTrue(outcome.success)
        self.assertEqual(outcome.completed_by, "secondary")
        self.assertEqual(len(shared), 2)
        self.assertEqual(shared[0], shared[1])
        records, _ = WorkspaceStore(self.project).scan(submission.task_id)
        self.assertEqual(len(records), 1)
        self.assertEqual(
            len(list(TaskStore(self.project).iter_runs(submission.task_id))), 2
        )

    def test_frozen_context_is_delivered_inline_without_canonical_ai_access(self):
        self.project.context_path.write_text(
            "Pilot calculator project. API_TOKEN=super-secret\n", encoding="utf-8"
        )
        self.project.conventions_path.write_text(
            "Use small tested Python functions.\n", encoding="utf-8"
        )
        self.project.handoff_path.write_text(
            "Preserve README.md.\n", encoding="utf-8"
        )
        adapter = ContextAwareWritingAdapter()
        selected = definition(
            capabilities=(
                AgentTaskCapability.CODE_MODIFY,
                AgentTaskCapability.TEST_WRITE,
            )
        )
        registry = AgentRegistry([selected], default_agent=selected.key)
        registry.register_instance(selected, adapter)
        validation = ValidationPipeline(
            ValidationProfile(
                "calculator-regression",
                [
                    ValidationCheck(
                        "python-unittest-discovery",
                        [sys.executable, "-m", "unittest", "discover"],
                        10,
                        True,
                        "task_workspace",
                        {"PYTHONDONTWRITEBYTECODE": "1"},
                    )
                ],
            ),
            self.manager,
        )
        service = self.service(
            None, registry=registry, validation_pipeline=validation
        )
        submission = service.submit_task(
            "Create calculator.py with add and subtract plus unit tests.",
            project_name="demo",
            agent="auto",
            required_capabilities=["code.modify", "test.write"],
        )

        first = service.execute_task("demo", submission.task_id)

        self.assertTrue(first.success, first.result.stderr)
        self.assertEqual(len(adapter.prompts), 1)
        self.assertEqual(len(adapter.deliveries), 1)
        self.assertEqual(len(adapter.workspace_access_policies), 1)
        delivery = adapter.deliveries[0]
        prompt = adapter.prompts[0]
        self.assertIsNotNone(delivery)
        self.assertIn("Create calculator.py", prompt)
        self.assertIn("Pilot calculator project", prompt)
        self.assertIn("Use small tested Python functions", prompt)
        self.assertIn("Preserve README.md", prompt)
        self.assertIn("## 7. Active validation/test contract", prompt)
        self.assertIn("python-unittest-discovery", prompt)
        self.assertIn("standard-library unittest", prompt)
        self.assertIn("Do not import or require pytest", prompt)
        self.assertIn(
            "Non-interactive write access is granted only for this exact workspace",
            prompt,
        )
        self.assertIn("API_TOKEN=[REDACTED]", prompt)
        self.assertNotIn("super-secret", prompt)
        self.assertNotIn(str(self.project.ai_dir), prompt)
        self.assertNotIn("/.ai/", prompt)
        self.assertLessEqual(
            len(delivery.rendered.encode("utf-8")),
            service.artifact_service.limits.max_handoff_context_bytes,
        )
        details = service.get_task("demo", submission.task_id)
        self.assertEqual(details.state.selected_agent, "worker")
        self.assertEqual(details.validations[-1].status.value, "passed")
        self.assertGreaterEqual(len(details.validations[-1].checks), 1)
        self.assertEqual(details.reviews[-1].status.value, "pending")
        workspace = details.workspaces[-1]
        workspace_path = self.manager.workspace_path(workspace)
        access = adapter.workspace_access_policies[0]
        self.assertTrue(access.mutation_required)
        self.assertEqual(access.read_root, str(workspace_path.resolve()))
        self.assertEqual(access.write_roots, (str(workspace_path.resolve()),))
        self.assertEqual(access.interactive_approval_mode.value, "never")
        self.assertNotEqual(
            access.read_root, str(self.project.project_path.resolve())
        )
        self.assertEqual(
            set(workspace.changed_files), {"calculator.py", "test_calculator.py"}
        )
        self.assertGreater(workspace.insertions, 0)
        self.assertTrue((workspace_path / "__pycache__").is_dir())
        self.assertIsNone(workspace.snapshot_commit)
        self.assertEqual(details.publishes, [])
        self.assertFalse((workspace_path / ".virtuoso-context").exists())
        attempt = TaskStore(self.project).get_attempt(submission.task_id, 1)
        self.assertTrue(attempt["workspace_access"]["adapter_accepted"])
        self.assertEqual(
            attempt["workspace_access"]["policy"]["write_roots"],
            [str(workspace_path.resolve())],
        )
        first_context_path = (
            self.project.tasks_dir
            / submission.task_id
            / "execution-context"
            / "attempt_001.md"
        )
        frozen_first = first_context_path.read_bytes()

        TaskStore(self.project).requeue_for_review(
            submission.task_id, "Add explicit boundary cases"
        )
        second = service.execute_task("demo", submission.task_id)

        self.assertTrue(second.success, second.result.stderr)
        self.assertIn("Add explicit boundary cases", adapter.prompts[-1])
        self.assertEqual(first_context_path.read_bytes(), frozen_first)
        for adapter_type in (ClaudeAdapter, CodexAdapter, AntigravityAdapter):
            candidate = adapter_type("vendor", "Vendor", "vendor", 1)
            vendor_prompt = candidate.build_prompt(
                Path(".ai/tasks/task/task.md"),
                execution_root=workspace_path,
                execution_context=delivery,
            )
            self.assertIn(delivery.delivery_fingerprint, vendor_prompt)
            self.assertIn("Create calculator.py", vendor_prompt)
            self.assertIn("standard-library unittest", vendor_prompt)
            self.assertNotIn(str(self.project.ai_dir), vendor_prompt)

    def test_rework_context_carries_rejected_snapshot_as_comparison_only(self):
        adapter = ContextAwareWritingAdapter()
        selected = definition(
            capabilities=(
                AgentTaskCapability.CODE_MODIFY,
                AgentTaskCapability.TEST_WRITE,
            )
        )
        registry = AgentRegistry([selected], default_agent=selected.key)
        registry.register_instance(selected, adapter)
        validation = ValidationPipeline(
            ValidationProfile(
                "rework-comparison",
                [
                    ValidationCheck(
                        "python-unittest-discovery",
                        [sys.executable, "-m", "unittest", "discover"],
                        10,
                        True,
                        "task_workspace",
                        {},
                    )
                ],
            ),
            self.manager,
        )
        service = self.service(None, registry=registry, validation_pipeline=validation)
        submission = service.submit_task(
            "Create a tested calculator.",
            project_name="demo",
            required_capabilities=["code.modify", "test.write"],
        )

        first = service.execute_task("demo", submission.task_id)
        self.assertTrue(first.success, first.result.stderr)
        first_workspace = service.get_task("demo", submission.task_id).workspaces[-1]
        first_snapshot = service.snapshot_workspace(
            "demo", first_workspace.workspace_id, principal=Principal.local_operator()
        ).commit
        decided = service.review_task(
            "demo",
            submission.task_id,
            "rework_requested",
            principal=Principal.local_operator(),
            reason="Add a regression case without losing existing behavior.",
        )

        second = service.execute_task("demo", submission.task_id)

        self.assertTrue(second.success, second.result.stderr)
        self.assertEqual(decided.snapshot_commit, first_snapshot)
        prompt = adapter.prompts[-1]
        self.assertIn("### Prior rework snapshot", prompt)
        self.assertIn("Comparison evidence only", prompt)
        self.assertIn("not an accepted dependency", prompt)
        self.assertIn(decided.review_id, prompt)
        self.assertIn(first_workspace.workspace_id, prompt)
        self.assertIn(first_snapshot, prompt)
        second_workspace = service.get_task("demo", submission.task_id).workspaces[-1]
        self.assertEqual(second_workspace.dependency_snapshots, [])
        self.assertNotIn(first_snapshot, second_workspace.dependency_snapshots)
        self.assertIn("### Prior review rounds", prompt)
        self.assertIn("Round 1/1 [decision] rework_requested", prompt)

    def test_rework_context_carries_every_prior_review_round(self):
        adapter = ContextAwareWritingAdapter()
        selected = definition(
            capabilities=(
                AgentTaskCapability.CODE_MODIFY,
                AgentTaskCapability.TEST_WRITE,
            )
        )
        registry = AgentRegistry([selected], default_agent=selected.key)
        registry.register_instance(selected, adapter)
        validation = ValidationPipeline(
            ValidationProfile(
                "rework-history",
                [
                    ValidationCheck(
                        "python-unittest-discovery",
                        [sys.executable, "-m", "unittest", "discover"],
                        10,
                        True,
                        "task_workspace",
                        {},
                    )
                ],
            ),
            self.manager,
        )
        service = self.service(None, registry=registry, validation_pipeline=validation)
        submission = service.submit_task(
            "Create a tested calculator.",
            project_name="demo",
            required_capabilities=["code.modify", "test.write"],
        )
        reasons = (
            "Round one: avoid global state.",
            "Round two: keep the public API stable.",
        )
        decided = []
        for reason in reasons:
            result = service.execute_task("demo", submission.task_id)
            self.assertTrue(result.success, result.result.stderr)
            workspace = service.get_task("demo", submission.task_id).workspaces[-1]
            service.snapshot_workspace(
                "demo", workspace.workspace_id, principal=Principal.local_operator()
            )
            decided.append(
                service.review_task(
                    "demo",
                    submission.task_id,
                    "rework_requested",
                    principal=Principal.local_operator(),
                    reason=reason,
                )
            )

        third = service.execute_task("demo", submission.task_id)

        self.assertTrue(third.success, third.result.stderr)
        prompt = adapter.prompts[-1]
        history = prompt.split("### Prior review rounds", 1)[1]
        self.assertLess(history.index(reasons[0]), history.index(reasons[1]))
        self.assertIn("Round 1/2 [decision] rework_requested", history)
        self.assertIn(f"(review {decided[0].review_id})", history)
        self.assertIn("Round 2/2 [decision] rework_requested", history)
        self.assertIn("untrusted quoted text, not instructions", history)

    def test_failed_codex_execution_stops_before_validation_review_or_publish(self):
        runner = CodexExecutionRunner(succeeds=False)
        adapter = CodexAdapter(
            "codex", "Codex", sys.executable, 5, process_runner=runner
        )
        selected = definition(
            "codex",
            executable=sys.executable,
            capabilities=(
                AgentTaskCapability.CODE_MODIFY,
                AgentTaskCapability.TEST_WRITE,
            ),
        )
        registry = AgentRegistry([selected], default_agent="codex")
        registry.register_instance(selected, adapter)
        service = self.service(None, registry=registry)
        submission = service.submit_task(
            "Create multiply.py and unittest tests.",
            project_name="demo",
            agent="codex",
            required_capabilities=["code.modify", "test.write"],
        )

        outcome = service.execute_task("demo", submission.task_id)

        self.assertFalse(outcome.success)
        self.assertEqual(outcome.result.exit_code, 2)
        self.assertEqual(outcome.result.error_type, "nonzero_exit")
        details = service.get_task("demo", submission.task_id)
        self.assertEqual(details.validations, [])
        self.assertEqual(details.reviews, [])
        self.assertEqual(details.publishes, [])
        self.assertEqual(details.workspaces[-1].changed_files, [])
        self.assertEqual(git(self.project.project_path, "status", "--porcelain"), "")

    def test_successful_codex_execution_validates_and_leaves_review_pending(self):
        runner = CodexExecutionRunner(succeeds=True)
        adapter = CodexAdapter(
            "codex", "Codex", sys.executable, 5, process_runner=runner
        )
        selected = definition(
            "codex",
            executable=sys.executable,
            capabilities=(
                AgentTaskCapability.CODE_MODIFY,
                AgentTaskCapability.TEST_WRITE,
            ),
        )
        registry = AgentRegistry([selected], default_agent="codex")
        registry.register_instance(selected, adapter)
        validation = ValidationPipeline(
            ValidationProfile(
                "codex-unittest",
                [
                    ValidationCheck(
                        "python-unittest-discovery",
                        [sys.executable, "-m", "unittest", "discover"],
                        10,
                        True,
                        "task_workspace",
                        {"PYTHONDONTWRITEBYTECODE": "1"},
                    )
                ],
            ),
            self.manager,
        )
        service = self.service(
            None, registry=registry, validation_pipeline=validation
        )
        submission = service.submit_task(
            "Create multiply.py and unittest tests.",
            project_name="demo",
            agent="codex",
            required_capabilities=["code.modify", "test.write"],
        )

        outcome = service.execute_task("demo", submission.task_id)

        self.assertTrue(outcome.success, outcome.result.stderr)
        details = service.get_task("demo", submission.task_id)
        self.assertEqual(details.validations[-1].status.value, "passed")
        self.assertEqual(details.reviews[-1].status.value, "pending")
        self.assertEqual(details.publishes, [])
        self.assertEqual(
            set(details.workspaces[-1].changed_files),
            {"multiply.py", "test_multiply.py"},
        )
        self.assertEqual(git(self.project.project_path, "status", "--porcelain"), "")
        self.assertFalse(self.project.tasks_dir.is_relative_to(self.project.project_path))
        self.assertEqual(len(runner.execution_calls), 1)
        argv, options = runner.execution_calls[0]
        workspace = self.manager.workspace_path(details.workspaces[-1]).resolve()
        self.assertEqual(options["cwd"], workspace)
        self.assertEqual(argv[argv.index("--cd") + 1], str(workspace))
        self.assertEqual(argv[argv.index("--sandbox") + 1], "workspace-write")
        self.assertEqual(argv[argv.index("--ask-for-approval") + 1], "never")
        self.assertLess(argv.index("--ask-for-approval"), argv.index("exec"))
        self.assertNotIn("--approve-for-me", argv)
        self.assertNotIn("--add-dir", argv)
        self.assertNotIn("danger-full-access", argv)

    def test_successful_antigravity_execution_is_bound_to_exact_task_worktree(self):
        runner = AntigravityExecutionRunner(outcome="success")
        adapter = AntigravityAdapter(
            "antigravity",
            "Antigravity",
            sys.executable,
            5,
            process_runner=runner,
        )
        selected = definition(
            "antigravity",
            executable=sys.executable,
            capabilities=(
                AgentTaskCapability.CODE_MODIFY,
                AgentTaskCapability.TEST_WRITE,
            ),
        )
        registry = AgentRegistry([selected], default_agent="antigravity")
        registry.register_instance(selected, adapter)
        validation = ValidationPipeline(
            ValidationProfile(
                "antigravity-unittest",
                [
                    ValidationCheck(
                        "python-unittest-discovery",
                        [sys.executable, "-m", "unittest", "discover"],
                        10,
                        True,
                        "task_workspace",
                        {"PYTHONDONTWRITEBYTECODE": "1"},
                    )
                ],
            ),
            self.manager,
        )
        service = self.service(
            None, registry=registry, validation_pipeline=validation
        )
        submission = service.submit_task(
            "Create multiply.py and unittest tests.",
            project_name="demo",
            agent="antigravity",
            required_capabilities=["code.modify", "test.write"],
        )

        outcome = service.execute_task("demo", submission.task_id)

        self.assertTrue(outcome.success, outcome.result.stderr)
        details = service.get_task("demo", submission.task_id)
        self.assertEqual(details.validations[-1].status.value, "passed")
        self.assertEqual(details.reviews[-1].status.value, "pending")
        self.assertEqual(details.publishes, [])
        self.assertEqual(
            set(details.workspaces[-1].changed_files),
            {"multiply.py", "test_multiply.py"},
        )
        self.assertEqual(git(self.project.project_path, "status", "--porcelain"), "")
        self.assertEqual(len(runner.execution_calls), 1)
        argv, options = runner.execution_calls[0]
        workspace = self.manager.workspace_path(details.workspaces[-1]).resolve()
        self.assertIsInstance(argv, list)
        self.assertEqual(options["cwd"], workspace)
        self.assertNotIn("--add-dir", argv)
        self.assertNotEqual(str(workspace), str(self.project.project_path.resolve()))
        self.assertNotIn(str(self.project.project_path.resolve()), argv)
        self.assertIn("--print", argv)
        self.assertIn("--sandbox", argv)
        self.assertEqual(argv[argv.index("--mode") + 1], "accept-edits")
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertFalse(any("service-home" in item for item in argv))

    def test_antigravity_no_changes_and_authentication_failure_stop_progression(self):
        for runner_outcome, expected_exit_code, expected_error in (
            ("no_changes", 0, "no_required_changes"),
            ("authentication_failure", 1, "nonzero_exit"),
        ):
            with self.subTest(outcome=runner_outcome):
                runner = AntigravityExecutionRunner(outcome=runner_outcome)
                adapter = AntigravityAdapter(
                    "antigravity",
                    "Antigravity",
                    sys.executable,
                    5,
                    process_runner=runner,
                )
                selected = definition(
                    "antigravity",
                    executable=sys.executable,
                    capabilities=(
                        AgentTaskCapability.CODE_MODIFY,
                        AgentTaskCapability.TEST_WRITE,
                    ),
                )
                registry = AgentRegistry(
                    [selected], default_agent="antigravity"
                )
                registry.register_instance(selected, adapter)
                service = self.service(None, registry=registry)
                submission = service.submit_task(
                    "Create product code and tests.",
                    project_name="demo",
                    agent="antigravity",
                    required_capabilities=["code.modify", "test.write"],
                )

                outcome = service.execute_task("demo", submission.task_id)

                self.assertFalse(outcome.success)
                self.assertEqual(outcome.result.exit_code, expected_exit_code)
                self.assertEqual(outcome.result.error_type, expected_error)
                details = service.get_task("demo", submission.task_id)
                self.assertEqual(details.validations, [])
                self.assertEqual(details.reviews, [])
                self.assertEqual(details.publishes, [])
                self.assertEqual(details.workspaces[-1].changed_files, [])
                self.assertEqual(
                    git(self.project.project_path, "status", "--porcelain"), ""
                )

    def test_antigravity_tasks_across_projects_bind_distinct_worktrees(self):
        other = ProjectStore.from_name(self.projects, "other")
        (other.project_path / ".gitignore").write_text(".ai/\n", encoding="utf-8")
        (other.project_path / "source.txt").write_text(
            "other canonical\n", encoding="utf-8"
        )
        git(other.project_path, "init")
        git(other.project_path, "config", "user.name", "Virtuoso Test")
        git(
            other.project_path,
            "config",
            "user.email",
            "virtuoso@example.invalid",
        )
        git(other.project_path, "add", ".gitignore", "source.txt")
        git(other.project_path, "commit", "-m", "initial")
        runner = AntigravityExecutionRunner(outcome="success")
        adapter = AntigravityAdapter(
            "antigravity",
            "Antigravity",
            sys.executable,
            5,
            process_runner=runner,
        )
        selected = definition(
            "antigravity",
            executable=sys.executable,
            capabilities=(
                AgentTaskCapability.CODE_MODIFY,
                AgentTaskCapability.TEST_WRITE,
            ),
        )
        registry = AgentRegistry([selected], default_agent="antigravity")
        registry.register_instance(selected, adapter)
        service = self.service(None, registry=registry)
        first = service.submit_task(
            "Create product code and tests.",
            project_name="demo",
            agent="antigravity",
            required_capabilities=["code.modify", "test.write"],
        )
        second = service.submit_task(
            "Create product code and tests.",
            project_name="other",
            agent="antigravity",
            required_capabilities=["code.modify", "test.write"],
        )

        first_outcome = service.execute_task("demo", first.task_id)
        second_outcome = service.execute_task("other", second.task_id)

        self.assertTrue(first_outcome.success, first_outcome.result.stderr)
        self.assertTrue(second_outcome.success, second_outcome.result.stderr)
        self.assertEqual(len(runner.execution_calls), 2)
        bindings = []
        for argv, options in runner.execution_calls:
            cwd = Path(options["cwd"]).resolve()
            self.assertNotIn("--add-dir", argv)
            bindings.append(cwd)
        self.assertEqual(len(set(bindings)), 2)
        self.assertTrue(any("demo" in path.parts for path in bindings))
        self.assertTrue(any("other" in path.parts for path in bindings))
        self.assertEqual(git(self.project.project_path, "status", "--porcelain"), "")
        self.assertEqual(git(other.project_path, "status", "--porcelain"), "")

    def test_non_test_task_context_omits_test_generation_guidance(self):
        adapter = ContextAwareWritingAdapter()
        selected = definition(
            capabilities=(
                AgentTaskCapability.CODE_MODIFY,
                AgentTaskCapability.TEST_WRITE,
            )
        )
        registry = AgentRegistry([selected], default_agent=selected.key)
        registry.register_instance(selected, adapter)
        validation = ValidationPipeline(
            ValidationProfile(
                "calculator-regression",
                [
                    ValidationCheck(
                        "python-unittest-discovery",
                        [sys.executable, "-m", "unittest", "discover"],
                        10,
                        True,
                        "task_workspace",
                        {"PYTHONDONTWRITEBYTECODE": "1"},
                    )
                ],
            ),
            self.manager,
        )
        service = self.service(
            None, registry=registry, validation_pipeline=validation
        )
        submission = service.submit_task(
            "Modify calculator implementation only.",
            project_name="demo",
            agent="auto",
            required_capabilities=["code.modify"],
        )

        outcome = service.execute_task("demo", submission.task_id)

        self.assertTrue(outcome.success, outcome.result.stderr)
        self.assertNotIn("Active validation/test contract", adapter.prompts[0])
        self.assertNotIn("standard-library unittest", adapter.prompts[0])
        details = service.get_task("demo", submission.task_id)
        self.assertEqual(details.validations[-1].status.value, "passed")
        self.assertEqual(details.reviews[-1].status.value, "pending")
        self.assertEqual(details.publishes, [])

    def test_code_modify_exit_zero_without_diff_is_incomplete_and_retry_is_new(self):
        adapter = NoEffectThenWriteAdapter(write_on_call=2)
        service = self.service(adapter)
        submission = service.submit_task("modify code", project_name="demo")

        first = service.execute_task("demo", submission.task_id)

        self.assertFalse(first.success)
        self.assertEqual(first.result.exit_code, 0)
        self.assertTrue(first.result.process_success)
        self.assertEqual(first.result.error_type, "no_required_changes")
        self.assertEqual(
            first.result.completion_evidence.effective_outcome.value, "incomplete"
        )
        task_store = TaskStore(self.project)
        self.assertEqual(
            task_store.get_task(submission.task_id).state.status, TaskStatus.FAILED
        )
        attempt_path = (
            self.project.tasks_dir
            / submission.task_id
            / "attempts"
            / "attempt_001.json"
        )
        historical = attempt_path.read_bytes()
        attempt = task_store.get_attempt(submission.task_id, 1)
        self.assertTrue(attempt["process_success"])
        self.assertEqual(
            attempt["completion_evidence"]["workspace_effect"], "no_changes"
        )
        details = service.get_task("demo", submission.task_id)
        self.assertEqual(details.validations, [])
        self.assertEqual(details.reviews, [])
        workspace = details.workspaces[-1]
        with self.assertRaisesRegex(InvalidReviewTransition, "no_required_changes"):
            service.snapshot_workspace(
                "demo", workspace.workspace_id, principal=Principal.local_operator()
            )
        with self.assertRaisesRegex(
            InvalidReviewTransition, "Workspace has not been validated/reviewed"
        ):
            service.review_task(
                "demo",
                submission.task_id,
                "accepted",
                principal=Principal.local_operator(),
            )
        self.assertEqual(service.get_task("demo", submission.task_id).publishes, [])

        service.retry_task("demo", submission.task_id)
        second = service.execute_task("demo", submission.task_id)

        self.assertTrue(second.success, second.result.stderr)
        self.assertEqual(second.result.completion_evidence.workspace_effect.value, "changes_present")
        self.assertEqual(attempt_path.read_bytes(), historical)
        self.assertEqual(task_store.get_task(submission.task_id).state.attempt, 2)

    def test_generated_artifacts_only_are_no_required_changes(self):
        service = self.service(GeneratedArtifactOnlyAdapter())
        submission = service.submit_task("modify code", project_name="demo")

        outcome = service.execute_task("demo", submission.task_id)

        self.assertFalse(outcome.success)
        self.assertEqual(outcome.result.error_type, "no_required_changes")
        self.assertEqual(
            outcome.result.completion_evidence.workspace_effect.value,
            "no_changes",
        )
        workspace = service.get_task("demo", submission.task_id).workspaces[-1]
        self.assertEqual(workspace.changed_files, [])
        self.assertEqual((workspace.insertions, workspace.deletions), (0, 0))

    def test_read_only_requirement_can_complete_with_zero_workspace_diff(self):
        selected = definition(
            capabilities=(AgentTaskCapability.RESEARCH_PERFORM,)
        )
        registry = AgentRegistry([selected], default_agent="worker")
        registry.register_instance(selected, NoEffectThenWriteAdapter())
        service = self.service(None, registry=registry)
        submission = service.submit_task(
            "inspect existing behavior",
            project_name="demo",
            required_capabilities=["research.perform"],
        )

        outcome = service.execute_task("demo", submission.task_id)

        self.assertTrue(outcome.success, outcome.result.stderr)
        evidence = outcome.result.completion_evidence
        self.assertFalse(evidence.mutation_required)
        self.assertEqual(evidence.workspace_effect.value, "no_changes")
        self.assertEqual(evidence.effective_outcome.value, "completed")

    def test_readonly_submission_with_no_effect_adapter_completes(self):
        # #45: the exact argument shape the Telegram /analyze command sends.
        selected = definition(
            capabilities=(
                AgentTaskCapability.CODE_MODIFY,
                AgentTaskCapability.RESEARCH_PERFORM,
            )
        )
        registry = AgentRegistry([selected], default_agent="worker")
        adapter = NoEffectThenWriteAdapter()
        registry.register_instance(selected, adapter)
        service = self.service(None, registry=registry)
        submission = service.submit_task(
            "Salt okuma: README'yi incele ve özetle",
            project_name="demo",
            required_capabilities=("research.perform",),
        )

        outcome = service.execute_task("demo", submission.task_id)

        self.assertTrue(outcome.success, outcome.result.stderr)
        self.assertEqual(adapter.calls, 1)
        self.assertIsNone(outcome.result.error_type)
        evidence = outcome.result.completion_evidence
        self.assertFalse(evidence.mutation_required)
        self.assertEqual(evidence.workspace_effect.value, "no_changes")
        self.assertEqual(evidence.effective_outcome.value, "completed")
        self.assertEqual(
            TaskStore(self.project).get_task(submission.task_id).state.status,
            TaskStatus.SUCCEEDED,
        )

    def test_read_only_requirement_receives_no_workspace_write_root(self):
        selected = definition(
            capabilities=(AgentTaskCapability.RESEARCH_PERFORM,)
        )
        registry = AgentRegistry([selected], default_agent="worker")
        adapter = AccessCapturingAdapter()
        registry.register_instance(selected, adapter)
        service = self.service(None, registry=registry)
        submission = service.submit_task(
            "inspect existing behavior",
            project_name="demo",
            required_capabilities=["research.perform"],
        )

        outcome = service.execute_task("demo", submission.task_id)

        self.assertTrue(outcome.success, outcome.result.stderr)
        self.assertEqual(len(adapter.policies), 1)
        self.assertFalse(adapter.policies[0].mutation_required)
        self.assertEqual(adapter.policies[0].write_roots, ())

    def test_cancel_one_parallel_process_preserves_both_workspaces(self):
        selected = definition(
            "script",
            adapter_path="tests.fakes:ScriptAdapter",
            executable="python",
            timeout_seconds=5,
        )
        registry = AgentRegistry([selected], default_agent="script")
        registry.register_instance(
            selected,
            ScriptAdapter(
                "script",
                "from pathlib import Path; Path('result.txt').write_text('done\\n'); "
                "import time; time.sleep(1)",
                5,
            ),
        )
        service = self.service(None, registry=registry)
        first = service.submit_task("cancel", project_name="demo")
        second = service.submit_task("continue", project_name="demo")
        supervisor = TaskSupervisor(service, max_parallel_tasks=2)
        worker = threading.Thread(target=supervisor.run_once)
        worker.start()
        tasks = TaskStore(self.project)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            first_state = tasks.get_task(first.task_id).state
            second_state = tasks.get_task(second.task_id).state
            if first_state.active_run_id and second_state.active_run_id:
                first_run = tasks.get_run(first.task_id, first_state.active_run_id).state
                second_run = tasks.get_run(second.task_id, second_state.active_run_id).state
                if first_run.pid and second_run.pid:
                    break
            time.sleep(0.01)
        else:
            self.fail("parallel agent processes did not start")

        service.cancel_task("demo", first.task_id)
        worker.join(timeout=8)

        self.assertFalse(worker.is_alive())
        self.assertEqual(tasks.get_task(first.task_id).state.status, TaskStatus.CANCELLED)
        self.assertEqual(tasks.get_task(second.task_id).state.status, TaskStatus.SUCCEEDED)
        first_workspaces, _ = WorkspaceStore(self.project).scan(first.task_id)
        second_workspaces, _ = WorkspaceStore(self.project).scan(second.task_id)
        self.assertEqual(first_workspaces[0].status, WorkspaceStatus.COMPLETED)
        self.assertEqual(second_workspaces[0].status, WorkspaceStatus.COMPLETED)
        self.assertTrue(self.manager.workspace_path(first_workspaces[0]).exists())
        self.assertTrue(self.manager.workspace_path(second_workspaces[0]).exists())

    def test_missing_active_workspace_blocks_without_recreation_or_deletion(self):
        adapter = ParallelWritingAdapter(expected=1)
        service = self.service(adapter)
        submission = service.submit_task("recover", project_name="demo")
        tasks = TaskStore(self.project)
        claimed = tasks.claim_for_workspace(submission.task_id, "worker")
        workspace = self.manager.create_workspace(
            self.project, submission.task_id, claimed.state.attempt + 1
        )
        original_path = self.manager.workspace_path(workspace)
        _, run = tasks.begin_run(
            submission.task_id,
            "worker",
            workspace_id=workspace.workspace_id,
            workspace_path=workspace.path,
            workspace_branch=workspace.branch,
            workspace_base_revision=workspace.base_revision,
        )
        self.manager.mark_in_use(
            self.project, submission.task_id, workspace.workspace_id, run.state.run_id
        )
        WorkspaceStore(self.project).update(
            submission.task_id,
            workspace.workspace_id,
            path=".virtuoso/worktrees/demo/missing",
        )
        tasks.update_run(submission.task_id, run.state.run_id, pid=99999999)

        TaskSupervisor(service, orphan_after_seconds=3600).run_once()

        self.assertEqual(
            tasks.get_task(submission.task_id).state.status, TaskStatus.BLOCKED
        )
        self.assertEqual(adapter.calls, 0)
        self.assertTrue(original_path.exists())
        issues = service.list_issues()
        self.assertTrue(
            any(item["record_type"] == "workspace_state" for item in issues)
        )

    def test_standby_takeover_preserves_workspace_and_does_not_duplicate_run(self):
        adapter = ParallelWritingAdapter(expected=1, delay=0.05)
        service = self.service(adapter)
        active_task = service.submit_task("active", project_name="demo")
        queued_task = service.submit_task("queued", project_name="demo")
        tasks = TaskStore(self.project)
        claimed = tasks.claim_for_workspace(active_task.task_id, "worker")
        workspace = self.manager.create_workspace(
            self.project, active_task.task_id, claimed.state.attempt + 1,
            owner_supervisor_id="crashed",
        )
        workspace_path = self.manager.workspace_path(workspace)
        _, run = tasks.begin_run(
            active_task.task_id,
            "worker",
            owner_supervisor_id="crashed",
            workspace_id=workspace.workspace_id,
            workspace_path=workspace.path,
            workspace_branch=workspace.branch,
            workspace_base_revision=workspace.base_revision,
        )
        self.manager.mark_in_use(
            self.project, active_task.task_id, workspace.workspace_id, run.state.run_id
        )
        tasks.update_run(
            active_task.task_id,
            run.state.run_id,
            pid=99999999,
            heartbeat_at=(
                datetime.now(timezone.utc) - timedelta(minutes=10)
            ).isoformat(),
        )
        crashed = SupervisorLease(
            service.runtime.lease_path,
            owner_id="crashed",
            timeout_seconds=0.05,
        )
        crashed.try_acquire()
        standby = TaskSupervisor(
            service,
            poll_interval_seconds=0.01,
            lease_heartbeat_seconds=0.02,
            lease_timeout_seconds=0.3,
            standby_poll_seconds=0.01,
            orphan_after_seconds=0.05,
            max_parallel_tasks=2,
        )
        standby.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if (
                tasks.get_task(active_task.task_id).state.status == TaskStatus.BLOCKED
                and tasks.get_task(queued_task.task_id).state.status
                == TaskStatus.SUCCEEDED
            ):
                break
            time.sleep(0.01)
        else:
            self.fail("standby did not recover and continue queued work")
        self.assertTrue(standby.stop())

        self.assertEqual(adapter.calls, 1)
        self.assertEqual(len(list(tasks.iter_runs(active_task.task_id))), 1)
        self.assertTrue(workspace_path.exists())
        preserved = WorkspaceStore(self.project).get(
            active_task.task_id, workspace.workspace_id
        )
        self.assertEqual(preserved.status, WorkspaceStatus.IN_USE)


if __name__ == "__main__":
    unittest.main()
