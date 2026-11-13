import os
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn

from fakes import FakeAdapter
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.authorization import Principal
from virtuoso.configuration import Settings
from virtuoso.core.models import (
    Event,
    ExecutionResult,
    ReviewStatus,
    TaskStatus,
    WorkspaceStatus,
)
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.validation import ValidationPipeline, ValidationProfile
from virtuoso.core.supervisor import TaskSupervisor
from virtuoso.gateways.telegram import build_application
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.scripts.registry import ScriptRegistry
from virtuoso.scripts.runner import ScriptRunner
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.lease import SupervisorLease
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.outbox import OutboxStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.vcs.worktree import GitWorktreeManager


def fake_registry(*results):
    definition = AgentDefinition(
        key="fake",
        adapter_path="tests.fakes:FakeAdapter",
        display_name="Fake Agent",
        enabled=True,
        executable="fake",
        timeout_seconds=1,
    )
    registry = AgentRegistry([definition], default_agent="fake")
    registry.register_instance(definition, FakeAdapter("fake", list(results)))
    return registry


class GatewayIndependentAdapter:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def execute(
        self, task_path, project_path, *, control=None, execution_path=None
    ):
        self.started.set()
        self.release.wait(timeout=3)
        return ExecutionResult(True, "independent", 0, stdout="completed")


class ParallelSmokeAdapter:
    def __init__(self):
        self.paths = []
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()
        self.release = threading.Event()

    def execute(
        self, task_path, project_path, *, control=None, execution_path=None
    ):
        workspace = Path(execution_path).resolve()
        task_id = Path(task_path).parent.name
        with self.lock:
            self.paths.append(workspace)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            if self.active >= 2:
                self.release.set()
        self.release.wait(timeout=5)
        (workspace / f"smoke-{task_id}.txt").write_text("isolated", encoding="utf-8")
        with self.lock:
            self.active -= 1
        return ExecutionResult(True, "parallel-smoke", 0, stdout="completed")


class ApplicationSmokeTests(unittest.TestCase):
    def review_smoke_service(self, repository: Path):
        projects = repository / "projects"
        project = ProjectStore.from_name(projects, "review-smoke")
        (project.project_path / ".gitignore").write_text(".ai/\n")
        (project.project_path / "source.txt").write_text("canonical\n")
        for arguments in (
            ("init",),
            ("config", "user.name", "Virtuoso Smoke"),
            ("config", "user.email", "virtuoso@example.invalid"),
            ("add", ".gitignore", "source.txt"),
            ("commit", "-m", "initial"),
        ):
            completed = subprocess.run(
                ["git", *arguments], cwd=project.project_path,
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
        main_head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=project.project_path,
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        selected = AgentDefinition(
            key="parallel-smoke", adapter_path="tests.fakes:FakeAdapter",
            display_name="Review Smoke", enabled=True, executable="fake",
            timeout_seconds=2,
        )
        registry = AgentRegistry([selected], default_agent=selected.key)
        adapter = ParallelSmokeAdapter()
        adapter.release.set()
        registry.register_instance(selected, adapter)
        manager = GitWorktreeManager(projects, projects / ".virtuoso" / "worktrees")
        config = repository / "validation.json"
        config.write_text(json.dumps({"profiles": {"default": {"checks": [
            {"name": "smoke", "command": [sys.executable, "-c", "print('pass')"],
             "timeout_seconds": 5, "required": True,
             "working_directory": "task_workspace"}
        ]}}}))
        service = CoordinationService(
            repository_root=repository, projects_root=projects,
            agent_registry=registry, workspace_mode="worktree",
            workspace_manager=manager,
            validation_pipeline=ValidationPipeline(
                ValidationProfile.from_file(config), manager
            ),
            event_outbox_retry_seconds=0,
        )
        return service, project, manager, adapter, main_head

    def test_review_accept_snapshot_smoke(self):
        with tempfile.TemporaryDirectory() as directory:
            service, project, manager, adapter, main_head = self.review_smoke_service(
                Path(directory)
            )
            submission = service.submit_task("review", project_name="review-smoke")
            self.assertTrue(service.execute_task("review-smoke", submission.task_id).success)
            detail = service.get_task("review-smoke", submission.task_id)
            workspace = detail.workspaces[0]
            self.assertEqual(detail.validations[0].status.value, "passed")
            self.assertIn("smoke-", service.inspect_workspace_diff("review-smoke", workspace.workspace_id).patch)
            principal = Principal.local_operator()
            snapshot = service.snapshot_workspace(
                "review-smoke", workspace.workspace_id, principal=principal
            )
            review = service.review_task(
                "review-smoke", submission.task_id, "accepted",
                principal=principal,
            )
            self.assertEqual(review.status, ReviewStatus.ACCEPTED)
            self.assertEqual(review.snapshot_commit, snapshot.commit)
            canonical_head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=project.project_path,
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertEqual(canonical_head, main_head)
            events = [item for item in read_audit_log(project.log_path) if item.get("event") == "review.accepted"]
            self.assertEqual(len(events), 1)

    def test_review_rework_new_workspace_feedback_smoke(self):
        with tempfile.TemporaryDirectory() as directory:
            service, project, manager, adapter, _ = self.review_smoke_service(Path(directory))
            submission = service.submit_task("review", project_name="review-smoke")
            self.assertTrue(service.execute_task("review-smoke", submission.task_id).success)
            first = service.get_task("review-smoke", submission.task_id)
            first_path = manager.workspace_path(first.workspaces[0])
            service.review_task(
                "review-smoke", submission.task_id, "rework_requested",
                principal=Principal.local_operator(),
                reason="Address review feedback",
            )
            self.assertTrue(service.execute_task("review-smoke", submission.task_id).success)
            final = service.get_task("review-smoke", submission.task_id)
            self.assertEqual(len(final.workspaces), 2)
            self.assertEqual(len(final.reviews), 2)
            self.assertTrue(first_path.exists())
            self.assertEqual(final.state.review_feedback, "Address review feedback")
            self.assertNotEqual(
                manager.workspace_path(final.workspaces[0]),
                manager.workspace_path(final.workspaces[1]),
            )

    def test_parallel_worktree_execution_preserves_canonical_and_audit(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            projects = repository / "projects"
            project = ProjectStore.from_name(projects, "parallel-smoke")
            (project.project_path / ".gitignore").write_text(
                ".ai/\n", encoding="utf-8"
            )
            canonical = project.project_path / "source.txt"
            canonical.write_text("canonical\n", encoding="utf-8")
            for arguments in (
                ("init",),
                ("config", "user.name", "Virtuoso Smoke"),
                ("config", "user.email", "virtuoso@example.invalid"),
                ("add", ".gitignore", "source.txt"),
                ("commit", "-m", "initial"),
            ):
                completed = subprocess.run(
                    ["git", *arguments],
                    cwd=project.project_path,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=10,
                    check=False,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)

            selected = AgentDefinition(
                key="parallel-smoke",
                adapter_path="tests.fakes:FakeAdapter",
                display_name="Parallel Smoke",
                enabled=True,
                executable="fake",
                timeout_seconds=2,
            )
            registry = AgentRegistry([selected], default_agent=selected.key)
            adapter = ParallelSmokeAdapter()
            registry.register_instance(selected, adapter)
            manager = GitWorktreeManager(
                projects, projects / ".virtuoso" / "worktrees"
            )
            service = CoordinationService(
                repository_root=repository,
                projects_root=projects,
                agent_registry=registry,
                workspace_mode="worktree",
                workspace_manager=manager,
                event_outbox_retry_seconds=0,
            )
            submissions = [
                service.submit_task(name, project_name="parallel-smoke")
                for name in ("first", "second")
            ]

            processed = TaskSupervisor(service, max_parallel_tasks=2).run_once()

            self.assertEqual(processed, 2)
            self.assertEqual(adapter.max_active, 2)
            self.assertEqual(len(set(adapter.paths)), 2)
            self.assertEqual(canonical.read_text(encoding="utf-8"), "canonical\n")
            self.assertFalse(list(project.project_path.glob("smoke-*.txt")))
            tasks = TaskStore(project)
            self.assertTrue(
                all(
                    tasks.get_task(item.task_id).state.status == TaskStatus.SUCCEEDED
                    for item in submissions
                )
            )
            workspaces, issues = WorkspaceStore(project).scan()
            self.assertFalse(issues)
            self.assertEqual(len(workspaces), 2)
            self.assertTrue(
                all(item.status == WorkspaceStatus.COMPLETED for item in workspaces)
            )
            self.assertTrue(all(manager.workspace_path(item).exists() for item in workspaces))
            outbox, outbox_issues = OutboxStore(project).scan()
            self.assertFalse(outbox_issues)
            terminal = [item for item in outbox if item.event_name == "task.completed"]
            self.assertEqual(len(terminal), 2)
            self.assertTrue(all(item.delivery_status == "delivered" for item in terminal))
            audit_ids = [
                item.get("event_id")
                for item in read_audit_log(project.log_path)
                if item.get("event") == "task.completed"
            ]
            self.assertEqual(len(audit_ids), 2)
            self.assertEqual(len(set(audit_ids)), 2)

    def test_independent_supervisor_module_entrypoint(self):
        repository = Path(__file__).resolve().parents[1]
        completed = subprocess.run(
            [sys.executable, "-m", "virtuoso.supervisor", "--help"],
            cwd=repository,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("python -m virtuoso.supervisor", completed.stdout)

    def test_legacy_orchestrator_init_entrypoint(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(__file__).resolve().parents[1]
            project = Path(directory) / "legacy-entrypoint"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(repository / "orchestrator.py"),
                    "--init-project",
                    "--project",
                    str(project),
                ],
                cwd=repository,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertTrue(
                (
                    project.parent / ".virtuoso" / "projects"
                    / project.name / "meta.json"
                ).is_file()
            )
            self.assertFalse((project / ".ai" / "meta.json").exists())

    def test_project_task_fake_agent_and_example_hook(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            plugin_root = Path(__file__).resolve().parents[1] / "scripts" / "plugins"
            service = CoordinationService(
                repository_root=repository,
                projects_root=repository / "projects",
                agent_registry=fake_registry(
                    ExecutionResult(True, "fake", 0, stdout="completed")
                ),
                plugin_roots=[plugin_root],
            )
            submission = service.submit_task(
                "Smoke test task", project_name="smoke", source="smoke"
            )
            outcome = service.execute_task(
                submission.project, submission.task_id, submission.agent
            )

            self.assertTrue(outcome.success)
            project = ProjectStore.from_name(service.projects_root, "smoke")
            state = TaskStore(project).get_task(submission.task_id).state
            self.assertEqual(state.status, TaskStatus.SUCCEEDED)

            registry = ScriptRegistry([plugin_root])
            manifest = registry.discover()["completion_message"]
            hook_result = ScriptRunner().run(
                manifest,
                Event(
                    "task.completed",
                    "now",
                    "smoke",
                    task_id=submission.task_id,
                    agent="fake",
                ),
                project_path=project.project_path,
                repository_path=repository,
            )
            self.assertTrue(hook_result.success)
            self.assertIn(submission.task_id, hook_result.stdout)

    def test_fake_failure_remains_durable(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            service = CoordinationService(
                repository_root=repository,
                projects_root=repository / "projects",
                agent_registry=fake_registry(
                    ExecutionResult(
                        False,
                        "fake",
                        3,
                        stderr="expected smoke failure",
                        error_type="nonzero_exit",
                    )
                ),
            )
            submission = service.submit_task("Fail safely", project_name="failure")
            outcome = service.execute_task(
                submission.project, submission.task_id, submission.agent
            )
            self.assertFalse(outcome.success)
            project = ProjectStore.from_name(service.projects_root, "failure")
            self.assertEqual(
                TaskStore(project).get_task(submission.task_id).state.status,
                TaskStatus.FAILED,
            )

    def test_web_and_telegram_app_construction(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            config = Path(__file__).resolve().parents[1] / "config" / "agents.json"
            settings = Settings(
                repository_root=repository,
                projects_root=repository / "projects",
                agent_config=config,
                plugin_root=repository / "plugins",
                telegram_token="123456:fake-token-for-construction-only",
                allowed_user_id=123456,
            )
            service = CoordinationService(
                repository_root=repository,
                projects_root=repository / "projects",
                agent_registry=fake_registry(),
            )
            web = create_app(settings=settings, service=service)
            telegram = build_application(settings=settings, service=service)
            self.assertIn("/upload", {route.path for route in web.routes})
            self.assertGreaterEqual(len(telegram.handlers), 1)

    def test_web_server_starts_and_serves_dashboard_on_loopback(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            settings = Settings(
                repository_root=repository,
                projects_root=repository / "projects",
                agent_config=Path(__file__).resolve().parents[1]
                / "config"
                / "agents.json",
                plugin_root=repository / "plugins",
            )
            service = CoordinationService(
                repository_root=repository,
                projects_root=repository / "projects",
                agent_registry=fake_registry(),
            )
            application = create_app(settings=settings, service=service)
            try:
                listener = socket.socket()
            except PermissionError:
                if os.environ.get("VIRTUOSO_REQUIRE_SOCKET_SMOKE") == "1":
                    raise
                self.skipTest("Current sandbox does not permit loopback sockets")
            listener.bind(("127.0.0.1", 0))
            listener.listen(5)
            port = listener.getsockname()[1]
            server = uvicorn.Server(
                uvicorn.Config(application, log_level="critical", lifespan="off")
            )
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [listener]}, daemon=True
            )
            thread.start()
            try:
                deadline = time.monotonic() + 3
                while not server.started and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(server.started)
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/", timeout=2
                ) as response:
                    body = response.read().decode("utf-8")
                self.assertIn("Fake Agent", body)
            finally:
                server.should_exit = True
                thread.join(timeout=3)
                listener.close()
            self.assertFalse(thread.is_alive())

    def test_supervisor_crash_restart_recovery_flow(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            service = CoordinationService(
                repository_root=repository,
                projects_root=repository / "projects",
                agent_registry=fake_registry(
                    ExecutionResult(True, "fake", 0, stdout="completed")
                ),
            )

            completed = service.submit_task("complete", project_name="recovery")
            TaskSupervisor(service).run_once()
            project = ProjectStore.from_name(service.projects_root, "recovery")
            tasks = TaskStore(project)
            self.assertEqual(
                tasks.get_task(completed.task_id).state.status,
                TaskStatus.SUCCEEDED,
            )

            cancelled = service.submit_task("cancel", project_name="recovery")
            _, cancel_run = tasks.begin_run(cancelled.task_id, "fake")
            tasks.update_run(cancelled.task_id, cancel_run.state.run_id, pid=99999999)
            service.cancel_task("recovery", cancelled.task_id)
            TaskSupervisor(service).run_once()
            self.assertEqual(
                tasks.get_task(cancelled.task_id).state.status,
                TaskStatus.CANCELLED,
            )

            orphan = service.submit_task("orphan", project_name="recovery")
            _, orphan_run = tasks.begin_run(orphan.task_id, "fake")
            tasks.update_run(
                orphan.task_id,
                orphan_run.state.run_id,
                pid=99999999,
                heartbeat_at=(
                    datetime.now(timezone.utc) - timedelta(minutes=10)
                ).isoformat(),
            )
            restarted = TaskSupervisor(service, orphan_after_seconds=1)
            restarted.run_once()
            self.assertEqual(
                tasks.get_task(orphan.task_id).state.status,
                TaskStatus.BLOCKED,
            )

    def test_terminal_outbox_is_reconciled_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            service = CoordinationService(
                repository_root=repository,
                projects_root=repository / "projects",
                agent_registry=fake_registry(),
                event_outbox_retry_seconds=0,
            )
            submission = service.submit_task("work", project_name="outbox-smoke")
            project = ProjectStore.from_name(
                service.projects_root, submission.project
            )
            tasks = TaskStore(project)
            _, run = tasks.begin_run(submission.task_id, submission.agent)
            _, finished, _ = tasks.finish_run(
                submission.task_id,
                run.state.run_id,
                ExecutionResult(True, "fake", 0),
                task_status=TaskStatus.SUCCEEDED,
            )
            event_id = finished.state.terminal_event_id
            outbox = OutboxStore(project)
            self.assertEqual(outbox.get(event_id).delivery_status, "pending")
            self.assertFalse(
                any(
                    item.get("event_id") == event_id
                    for item in read_audit_log(project.log_path)
                )
            )

            TaskSupervisor(service).run_once()
            TaskSupervisor(service).run_once()

            self.assertEqual(outbox.get(event_id).delivery_status, "delivered")
            terminal = [
                item
                for item in read_audit_log(project.log_path)
                if item.get("event_id") == event_id
            ]
            self.assertEqual(len(terminal), 1)

    def test_gateway_shutdown_does_not_own_active_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            definition = AgentDefinition(
                key="independent",
                adapter_path="tests.fakes:FakeAdapter",
                display_name="Independent",
                enabled=True,
                executable="fake",
                timeout_seconds=3,
            )
            registry = AgentRegistry([definition], default_agent="independent")
            adapter = GatewayIndependentAdapter()
            registry.register_instance(definition, adapter)
            service = CoordinationService(
                repository_root=repository,
                projects_root=repository / "projects",
                agent_registry=registry,
            )
            settings = Settings(
                repository_root=repository,
                projects_root=service.projects_root,
                agent_config=Path(__file__).resolve().parents[1]
                / "config"
                / "agents.json",
                plugin_root=repository / "plugins",
            )
            web = create_app(settings=settings, service=service)
            submission = service.submit_task("work", project_name="independence")
            supervisor = TaskSupervisor(
                service,
                poll_interval_seconds=0.01,
                lease_heartbeat_seconds=0.02,
                lease_timeout_seconds=0.3,
            )
            supervisor.start()
            self.assertTrue(adapter.started.wait(timeout=2))

            async def close_gateway():
                async with web.router.lifespan_context(web):
                    pass

            import asyncio

            asyncio.run(close_gateway())
            self.assertTrue(supervisor.is_running)
            adapter.release.set()
            project = ProjectStore.from_name(service.projects_root, "independence")
            tasks = TaskStore(project)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                if tasks.get_task(submission.task_id).state.status == TaskStatus.SUCCEEDED:
                    break
                time.sleep(0.01)
            else:
                self.fail("Supervisor did not finish after Web gateway shutdown")
            self.assertTrue(supervisor.stop())

    def test_standby_takeover_executes_after_expired_owner_lease(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            service = CoordinationService(
                repository_root=repository,
                projects_root=repository / "projects",
                agent_registry=fake_registry(
                    ExecutionResult(True, "fake", 0, stdout="takeover")
                ),
            )
            submission = service.submit_task("work", project_name="takeover")
            crashed = SupervisorLease(
                service.runtime.lease_path,
                owner_id="crashed-smoke-owner",
                timeout_seconds=0.05,
            )
            crashed.try_acquire()
            standby = TaskSupervisor(
                service,
                poll_interval_seconds=0.01,
                lease_heartbeat_seconds=0.02,
                lease_timeout_seconds=0.3,
                standby_poll_seconds=0.01,
            )
            standby.start()
            deadline = time.monotonic() + 2
            project = ProjectStore.from_name(service.projects_root, "takeover")
            tasks = TaskStore(project)
            while time.monotonic() < deadline:
                if tasks.get_task(submission.task_id).state.status == TaskStatus.SUCCEEDED:
                    break
                time.sleep(0.01)
            else:
                self.fail("Standby did not take over expired lease")
            self.assertTrue(standby.stop())
            events = [item["event"] for item in standby.runtime.read_events()]
            self.assertIn("supervisor.standby", events)
            self.assertIn("supervisor.takeover", events)


if __name__ == "__main__":
    unittest.main()
