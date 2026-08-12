import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fakes import ScriptAdapter
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.models import ExecutionResult, TaskStatus, WorkspaceStatus
from virtuoso.core.supervisor import TaskSupervisor
from virtuoso.core.task_service import CoordinationService
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.outbox import OutboxStore
from virtuoso.storage.lease import SupervisorLease
from virtuoso.storage.project_store import ProjectStore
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

    def service(self, adapter, registry=None):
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
            event_outbox_retry_seconds=0,
        )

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
        adapter = ParallelWritingAdapter(expected=2, delay=0.08)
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
        non_git = plain_service.submit_task("plain", project_name="plain")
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

    def test_cancel_one_parallel_process_preserves_both_workspaces(self):
        selected = definition(
            "script",
            adapter_path="tests.fakes:ScriptAdapter",
            executable="python",
            timeout_seconds=5,
        )
        registry = AgentRegistry([selected], default_agent="script")
        registry.register_instance(
            selected, ScriptAdapter("script", "import time; time.sleep(1)", 5)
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
