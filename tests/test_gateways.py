import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException

from fakes import FakeAdapter
from virtuoso.agents.registry import AgentDefinition
from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
from virtuoso.configuration import Settings
from virtuoso.core.authorization import AuthorizationService
from virtuoso.core.models import (
    ExecutionResult,
    TaskStatus,
    WorkspaceState,
    WorkspaceStatus,
)
from virtuoso.core.task_service import CoordinationService
from virtuoso.gateways.telegram import (
    build_application,
    cancel_task as telegram_cancel,
    resume_task as telegram_resume,
    retry_task as telegram_retry,
    status as telegram_status,
    supervisor_status as telegram_supervisor,
    tasks as telegram_tasks,
    issues as telegram_issues,
)
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.lease import SupervisorLease
from virtuoso.storage.outbox import OutboxStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.storage.authorization_policy import bootstrap_authorization_policy


class GatewayTests(unittest.TestCase):
    def settings(self, root: Path, **overrides):
        values = {
            "repository_root": root,
            "projects_root": root / "projects",
            "agent_config": default_agent_config_path(),
            "plugin_root": root / "plugins",
        }
        values.update(overrides)
        return Settings(**values)

    def service(self, root: Path, telegram_user_id: int = 0):
        return CoordinationService(
            repository_root=root,
            projects_root=root / "projects",
            agent_registry=AgentRegistry.from_file(default_agent_config_path()),
            authorization=AuthorizationService(
                bootstrap_authorization_policy(
                    web_principal_id="operator:local",
                    telegram_user_id=telegram_user_id,
                )
            ),
        )

    @staticmethod
    def endpoint(app, path, method="GET"):
        for route in app.routes:
            if route.path == path and method in getattr(route, "methods", set()):
                return route.endpoint
        raise AssertionError(f"Route not found: {method} {path}")

    def test_web_app_imports_with_dynamic_agents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = create_app(
                settings=self.settings(root), service=self.service(root)
            )
            paths = {route.path for route in app.routes}
            self.assertIn("/", paths)
            self.assertIn("/upload", paths)
            self.assertIn("/tasks", paths)
            self.assertIn("/supervisor", paths)
            self.assertIn("/issues", paths)
            self.assertIn("/outbox", paths)
            self.assertIn("/workspaces", paths)
            self.assertIn("/workspaces/{project}/{workspace_id}/diff", paths)
            self.assertIn("/workspaces/{project}/{workspace_id}/snapshot", paths)
            self.assertIn("/tasks/{project}/{task_id}", paths)
            self.assertIn("/tasks/{project}/{task_id}/accept", paths)
            self.assertIn("/tasks/{project}/{task_id}/rework", paths)
            self.assertIn("/tasks/{project}/{task_id}/reject", paths)
            self.assertIn("/routing/{project}/policy", paths)
            self.assertIn("/routing/{project}/preview", paths)
            self.assertIn("/tasks/{project}/{task_id}/requirements", paths)
            self.assertEqual(
                app.state.coordination.agent_registry.keys(),
                ["claude-code", "antigravity"],
            )

    def test_telegram_config_validation_is_controlled(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = self.settings(root)
            with self.assertRaisesRegex(RuntimeError, "TELEGRAM_BOT_TOKEN"):
                build_application(settings=settings, service=self.service(root))

    def test_web_task_list_detail_and_operator_transitions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = self.service(root)
            app = create_app(settings=self.settings(root), service=service)
            submission = service.submit_task("work", project_name="demo")
            project = ProjectStore.from_name(service.projects_root, "demo")
            store = TaskStore(project)
            store.begin_run(submission.task_id, submission.agent)

            listing = self.endpoint(app, "/tasks")()
            self.assertEqual(listing["tasks"][0]["id"], submission.task_id)
            detail = self.endpoint(
                app, "/tasks/{project}/{task_id}"
            )("demo", submission.task_id)
            self.assertEqual(detail["status"], "running")

            cancelled = self.endpoint(
                app, "/tasks/{project}/{task_id}/cancel", "POST"
            )("demo", submission.task_id)
            self.assertEqual(cancelled["status"], "cancel_requested")

            store.complete_cancel(submission.task_id)
            resumed = self.endpoint(
                app, "/tasks/{project}/{task_id}/resume", "POST"
            )("demo", submission.task_id)
            self.assertEqual(resumed["status"], "queued")

            store.begin_run(submission.task_id, submission.agent)
            active = store.get_task(submission.task_id).state.active_run_id
            store.finish_run(
                submission.task_id,
                active,
                ExecutionResult(False, submission.agent, 2, stderr="failed"),
                task_status=TaskStatus.FAILED,
            )
            retried = self.endpoint(
                app, "/tasks/{project}/{task_id}/retry", "POST"
            )("demo", submission.task_id)
            self.assertEqual(retried["status"], "queued")

    def test_web_submission_returns_queued_and_lifespan_does_not_own_supervisor(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = self.service(root)
            app = create_app(settings=self.settings(root), service=service)
            response = asyncio.run(
                self.endpoint(app, "/upload", "POST")(
                    selected_project=None,
                    description="queued web work",
                    agent="auto",
                    required_capabilities="code.modify",
                    preferred_capabilities="documentation.write",
                    excluded_agents="antigravity",
                    file=None,
                )
            )
            self.assertEqual(response["status"], "queued")
            detail = service.get_task(response["project"], response["task_id"])
            self.assertEqual(detail.state.status, TaskStatus.QUEUED)
            self.assertEqual(detail.state.requested_agent, "auto")
            self.assertEqual(detail.state.required_capabilities, ["code.modify"])
            self.assertEqual(
                detail.state.preferred_capabilities, ["documentation.write"]
            )

            async def lifespan_check():
                async with app.router.lifespan_context(app):
                    self.assertFalse(hasattr(app.state, "supervisor"))

            asyncio.run(lifespan_check())
            detail = service.get_task(response["project"], response["task_id"])
            self.assertEqual(detail.state.status, TaskStatus.QUEUED)

    def test_web_invalid_task_transition_and_html_escaping(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            definition = AgentDefinition(
                key="fake",
                adapter_path="tests.fakes:FakeAdapter",
                display_name="<Fake>",
                enabled=True,
                executable="fake",
                timeout_seconds=1,
            )
            registry = AgentRegistry([definition], default_agent="fake")
            registry.register_instance(
                definition,
                FakeAdapter(
                    "fake",
                    [
                        ExecutionResult(
                            False,
                            "fake",
                            2,
                            stderr="<script>alert(1)</script>",
                            error_type="nonzero_exit",
                        )
                    ],
                ),
            )
            service = CoordinationService(
                repository_root=root,
                projects_root=root / "projects",
                agent_registry=registry,
            )
            app = create_app(settings=self.settings(root), service=service)
            submission = service.submit_task("work", project_name="demo")
            service.execute_task("demo", submission.task_id)
            dashboard = self.endpoint(app, "/")()
            self.assertIn('value="auto"', dashboard)
            self.assertIn("code.modify", dashboard)
            self.assertIn("Agents", dashboard)
            self.assertIn("Project Routing Policies", dashboard)
            self.assertNotIn("<script>alert(1)</script>", dashboard)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", dashboard)

            with self.assertRaises(HTTPException) as missing:
                self.endpoint(app, "/tasks/{project}/{task_id}")("demo", "missing")
            self.assertEqual(missing.exception.status_code, 404)
            with self.assertRaises(HTTPException) as invalid:
                self.endpoint(
                    app, "/tasks/{project}/{task_id}/cancel", "POST"
                )("demo", submission.task_id)
            self.assertEqual(invalid.exception.status_code, 409)

    def test_web_operations_policy_reports_profile_names_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = self.settings(
                root,
                agent_policy_baseline="desktop",
                deployment_profile="desktop",
            )
            app = create_app(settings=settings, service=self.service(root))
            policy = self.endpoint(app, "/operations/policy")()
            self.assertEqual(
                policy,
                {
                    "agent_policy_baseline": "desktop",
                    "deployment_profile": "desktop",
                    "agent_box": settings.agent_box,
                },
            )
            self.assertNotIn(str(root), repr(policy))

    def test_web_supervisor_health_and_quarantine_visibility(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            service = self.service(root)
            app = create_app(settings=self.settings(root), service=service)
            offline = self.endpoint(app, "/supervisor")()
            self.assertEqual(offline["state"], "offline")

            lease = SupervisorLease(
                service.runtime.lease_path,
                owner_id="web-health",
                timeout_seconds=1,
            )
            lease.try_acquire()
            service.runtime.write_health(
                {
                    "state": "active",
                    "owner_id": "web-health",
                    "active_task_id": None,
                    "active_run_id": None,
                    "last_error": None,
                }
            )
            active = self.endpoint(app, "/supervisor")()
            self.assertEqual(active["state"], "active")
            self.assertEqual(active["owner_id"], "web-health")

            service.runtime.record_issue(
                project="demo",
                path="demo/.ai/tasks/broken/state.json",
                record_type="task_state",
                error="<script>unsafe</script>",
            )
            issues = self.endpoint(app, "/issues")()["issues"]
            self.assertEqual(issues[0]["record_type"], "task_state")
            outbox = self.endpoint(app, "/outbox")()
            self.assertEqual(outbox["health"]["pending_events"], 0)

            submission = service.submit_task("delivery", project_name="demo")
            project = ProjectStore.from_name(service.projects_root, "demo")
            store = TaskStore(project)
            _, run = store.begin_run(submission.task_id, submission.agent)
            _, finished, _ = store.finish_run(
                submission.task_id,
                run.state.run_id,
                ExecutionResult(False, submission.agent, 2),
                task_status=TaskStatus.FAILED,
            )
            delivery = OutboxStore(project)
            delivery.begin_delivery(finished.state.terminal_event_id)
            delivery.mark_failed(
                finished.state.terminal_event_id,
                "<script>delivery unavailable</script>",
            )
            WorkspaceStore(project).create(
                WorkspaceState(
                    schema_version=1,
                    workspace_id="workspace_" + "a" * 32,
                    project="demo",
                    task_id=submission.task_id,
                    attempt=1,
                    repository="demo",
                    path=".virtuoso/worktrees/demo/task",
                    branch="virtuoso/task/<unsafe>",
                    base_revision="1" * 40,
                    created_at="2026-08-12T00:00:00+00:00",
                    status=WorkspaceStatus.COMPLETED,
                    changed_files=["file.py"],
                    insertions=2,
                    deletions=1,
                )
            )
            outbox = self.endpoint(app, "/outbox")()
            self.assertEqual(outbox["health"]["pending_events"], 1)
            self.assertEqual(outbox["health"]["failed_deliveries"], 1)
            self.assertNotIn("payload", outbox["events"][0])
            workspaces = self.endpoint(app, "/workspaces")()["workspaces"]
            self.assertEqual(workspaces[0]["task_id"], submission.task_id)
            detail = self.endpoint(app, "/tasks/{project}/{task_id}")(
                "demo", submission.task_id
            )
            self.assertEqual(detail["workspace"]["insertions"], 2)
            issues = self.endpoint(app, "/issues")()["issues"]
            self.assertTrue(
                any(item["record_type"] == "event_delivery" for item in issues)
            )
            dashboard = self.endpoint(app, "/")()
            self.assertNotIn("<script>unsafe</script>", dashboard)
            self.assertIn("&lt;script&gt;unsafe&lt;/script&gt;", dashboard)
            self.assertNotIn("<script>delivery unavailable</script>", dashboard)
            self.assertIn(
                "&lt;script&gt;delivery unavailable&lt;/script&gt;", dashboard
            )
            self.assertIn("Event Outbox", dashboard)
            self.assertIn("Task Workspaces", dashboard)
            self.assertNotIn("virtuoso/task/<unsafe>", dashboard)
            lease.release()

    def test_telegram_operator_commands_and_auth_without_network(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = self.settings(
                root,
                telegram_token="123456:fake-token-for-construction-only",
                allowed_user_id=42,
            )
            service = self.service(root, telegram_user_id=42)
            submission = service.submit_task("work", project_name="demo")
            project = ProjectStore.from_name(service.projects_root, "demo")
            store = TaskStore(project)
            store.begin_run(submission.task_id, submission.agent)
            WorkspaceStore(project).create(
                WorkspaceState(
                    schema_version=1,
                    workspace_id="workspace_" + "b" * 32,
                    project="demo",
                    task_id=submission.task_id,
                    attempt=1,
                    repository="demo",
                    path=".virtuoso/worktrees/demo/task",
                    branch="virtuoso/task/demo",
                    base_revision="2" * 40,
                    created_at="2026-08-12T00:00:00+00:00",
                    status=WorkspaceStatus.IN_USE,
                )
            )
            replies = []

            class Message:
                async def reply_text(self, text):
                    replies.append(text)

            application = SimpleNamespace(
                bot_data={
                    "settings": settings,
                    "coordination": service,
                    "current_project": None,
                }
            )
            update = SimpleNamespace(
                effective_user=SimpleNamespace(id=42), message=Message()
            )
            context = SimpleNamespace(application=application, args=[])
            asyncio.run(telegram_tasks(update, context))
            self.assertIn(submission.task_id, replies[-1])

            context.args = [submission.task_id]
            asyncio.run(telegram_status(update, context))
            self.assertIn("Status: running", replies[-1])
            self.assertIn("Branch: virtuoso/task/demo", replies[-1])
            asyncio.run(telegram_cancel(update, context))
            self.assertIn("cancel_requested", replies[-1])

            store.complete_cancel(submission.task_id)
            asyncio.run(telegram_resume(update, context))
            self.assertIn("queued", replies[-1])

            store.begin_run(submission.task_id, submission.agent)
            active = store.get_task(submission.task_id).state.active_run_id
            store.finish_run(
                submission.task_id,
                active,
                ExecutionResult(False, submission.agent, 2),
                task_status=TaskStatus.FAILED,
            )
            failed_run = store.get_run(submission.task_id, active)
            outbox = OutboxStore(project)
            outbox.begin_delivery(failed_run.state.terminal_event_id)
            outbox.mark_failed(
                failed_run.state.terminal_event_id, "audit unavailable"
            )
            asyncio.run(telegram_retry(update, context))
            self.assertIn("queued", replies[-1])

            asyncio.run(telegram_supervisor(update, context))
            self.assertIn("Supervisor: OFFLINE", replies[-1])
            service.runtime.record_issue(
                project="demo",
                path="demo/.ai/tasks/broken/state.json",
                record_type="task_state",
                error="bad json",
            )
            asyncio.run(telegram_issues(update, context))
            self.assertIn("task_state", replies[-1])
            self.assertIn("event_delivery", replies[-1])

            reply_count = len(replies)
            unauthorized = SimpleNamespace(
                effective_user=SimpleNamespace(id=99), message=Message()
            )
            asyncio.run(telegram_tasks(unauthorized, context))
            asyncio.run(telegram_supervisor(unauthorized, context))
            asyncio.run(telegram_issues(unauthorized, context))
            self.assertEqual(len(replies), reply_count)


if __name__ == "__main__":
    unittest.main()
