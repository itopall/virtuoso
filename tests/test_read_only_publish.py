"""Issue #67: accepted read-only no-change tasks must not propose publish or fail preflight."""

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.configuration import Settings
from virtuoso.core.authorization import Capability, Principal
from virtuoso.core.models import ExecutionResult, PublishStatus
from virtuoso.core.read_only_report import PUBLISH_NOT_APPLICABLE_READ_ONLY
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.validation import ValidationPipeline, ValidationProfile
from virtuoso.gateways import telegram
from virtuoso.gateways.web import _task_row
from virtuoso.storage.filesystem import atomic_write_json
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.publish_store import InvalidPublishTransition, PublishStore
from virtuoso.vcs.publish import GitPublishManager
from virtuoso.vcs.worktree import GitWorktreeManager
from web_legacy_fixture import legacy_create_app as create_app

READ_ONLY_CAPS = ("research.perform",)


def _git(cwd: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments], cwd=cwd, capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout.strip()


class _FlexibleAdapter:
    def __init__(self) -> None:
        self.actions: list[tuple[bool, str, str]] = []

    def queue_write(self, filename: str = "feature.txt", content: str = "feature\n") -> None:
        self.actions.append((True, filename, content))

    def queue_read_only(self) -> None:
        self.actions.append((False, "", ""))

    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        write, filename, content = self.actions.pop(0)
        if write and execution_path is not None:
            (Path(execution_path) / filename).write_text(content, encoding="utf-8")
        return ExecutionResult(True, "worker", 0, stdout="ok\n")


class ReadOnlyPublishFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        (self.project.project_path / "file.txt").write_text("original\n", encoding="utf-8")
        _git(self.project.project_path, "init", "-b", "trunk")
        _git(self.project.project_path, "config", "user.name", "Virtuoso Test")
        _git(self.project.project_path, "config", "user.email", "test@example.invalid")
        _git(self.project.project_path, "add", "file.txt")
        _git(self.project.project_path, "commit", "-m", "initial")
        self.worktrees = GitWorktreeManager(
            self.projects, self.projects / ".virtuoso" / "worktrees"
        )
        self.publisher = GitPublishManager(
            self.projects, self.projects / ".virtuoso" / "integration"
        )
        profile_path = self.root / "validation-pass.json"
        profile_path.write_text(
            json.dumps(
                {
                    "profiles": {
                        "default": {
                            "checks": [
                                {
                                    "name": "pass",
                                    "command": [sys.executable, "-c", "print('ok')"],
                                    "timeout_seconds": 5,
                                    "required": True,
                                    "working_directory": "task_workspace",
                                }
                            ]
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        definition = AgentDefinition(
            "worker",
            "tests.fakes:FakeAdapter",
            "Worker",
            True,
            "fake",
            5,
            capabilities=(
                AgentTaskCapability.CODE_MODIFY,
                AgentTaskCapability.RESEARCH_PERFORM,
            ),
        )
        registry = AgentRegistry([definition], default_agent="worker")
        self.adapter = _FlexibleAdapter()
        registry.register_instance(definition, self.adapter)
        self.service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
            workspace_mode="worktree",
            workspace_manager=self.worktrees,
            validation_pipeline=ValidationPipeline(
                ValidationProfile.from_file(profile_path), self.worktrees
            ),
            publish_vcs=self.publisher,
            integration_root=self.projects / ".virtuoso" / "integration",
            event_outbox_retry_seconds=0,
        )
        self.principal = Principal.local_operator()

    def tearDown(self):
        self.temporary.cleanup()

    def run_and_review(
        self,
        *,
        read_only: bool,
        decision: str = "accepted",
        write: bool | None = None,
        before_snapshot=None,
    ) -> str:
        should_write = (not read_only) if write is None else write
        if should_write:
            self.adapter.queue_write()
        else:
            self.adapter.queue_read_only()
        submission = self.service.submit_task(
            "inspect repository" if read_only else "modify file",
            project_name="demo",
            required_capabilities=READ_ONLY_CAPS if read_only else (),
        )
        outcome = self.service.execute_task("demo", submission.task_id)
        self.assertTrue(outcome.success)
        detail = self.service.get_task("demo", submission.task_id)
        workspace = detail.workspaces[-1]
        if before_snapshot is not None:
            before_snapshot(submission.task_id, workspace)
        self.service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.principal
        )
        self.service.review_task(
            "demo",
            submission.task_id,
            decision,
            principal=self.principal,
            reason=f"decision {decision}",
        )
        return submission.task_id

    def _patch_json(self, path: Path, mutate) -> None:
        payload = json.loads(path.read_text(encoding="utf-8"))
        mutate(payload)
        atomic_write_json(path, payload)

    def _task_dir(self, task_id: str) -> Path:
        return self.project.tasks_dir / task_id


class MutatingAndNonAcceptedGuardTests(ReadOnlyPublishFixture):
    """Green before and after #67: mutating publish and rework/reject stay unchanged."""

    def test_mutating_task_accept_and_full_publish_lifecycle_unchanged(self):
        task_id = self.run_and_review(read_only=False, decision="accepted")
        payload = self.service.get_task("demo", task_id).to_dict()
        self.assertIsNone(payload.get("publish_status"))
        self.assertTrue(payload["publish_proposal_available"])
        self.assertFalse(payload["publish_ready"])

        proposal = self.service.create_publish_proposal(
            "demo", task_id, principal=self.principal
        )
        self.assertEqual(proposal.status, PublishStatus.PROPOSED)
        ready = self.service.run_publish_preflight(
            "demo", task_id, proposal.publish_id, principal=self.principal
        )
        self.assertEqual(ready.status, PublishStatus.READY)
        published = self.service.publish(
            "demo", task_id, proposal.publish_id, principal=self.principal
        )
        self.assertEqual(published.status, PublishStatus.PUBLISHED)

    def test_rework_and_reject_unchanged_for_mutating_and_read_only(self):
        for read_only in (False, True):
            for decision in ("rework_requested", "rejected"):
                with self.subTest(read_only=read_only, decision=decision):
                    task_id = self.run_and_review(read_only=read_only, decision=decision)
                    payload = self.service.get_task("demo", task_id).to_dict()
                    self.assertIsNone(payload.get("publish_status"))
                    self.assertFalse(payload["publish_proposal_available"])
                    with self.assertRaisesRegex(
                        InvalidPublishTransition, "publish_review_not_accepted"
                    ):
                        self.service.create_publish_proposal(
                            "demo", task_id, principal=self.principal
                        )
                    records, issues = PublishStore(self.project).scan(task_id)
                    self.assertEqual(records, [])
                    self.assertEqual(issues, [])


class ReadOnlyPredicateFailClosedGuardTests(ReadOnlyPublishFixture):
    """Green before and after #67: every predicate condition fails closed when missing/violated."""

    def _assert_not_classified_read_only(self, task_id: str) -> None:
        payload = self.service.get_task("demo", task_id).to_dict()
        self.assertIsNone(payload.get("publish_status"))
        self.assertTrue(payload["publish_proposal_available"])
        proposal = self.service.create_publish_proposal(
            "demo", task_id, principal=self.principal
        )
        self.assertEqual(proposal.status, PublishStatus.PROPOSED)

    def _latest_run_path(self, task_id: str) -> Path:
        return sorted((self._task_dir(task_id) / "runs").glob("run_*.json"))[-1]

    def _latest_requirement_path(self, task_id: str) -> Path:
        return sorted(
            (self._task_dir(task_id) / "requirements").glob("requirement_*.json")
        )[-1]

    def _latest_workspace_path(self, task_id: str) -> Path:
        return sorted(
            (self._task_dir(task_id) / "workspaces").glob("workspace_*.json")
        )[-1]

    def test_fail_closed_when_task_status_not_succeeded(self):
        task_id = self.run_and_review(read_only=True)
        self._patch_json(
            self._task_dir(task_id) / "state.json",
            lambda data: data.__setitem__("status", "failed"),
        )
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_run_history_has_corrupt_record(self):
        task_id = self.run_and_review(read_only=True)
        (self._task_dir(task_id) / "runs" / "run_corrupt.json").write_text(
            "{not-json", encoding="utf-8"
        )
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_run_status_not_succeeded(self):
        task_id = self.run_and_review(read_only=True)
        self._patch_json(
            self._latest_run_path(task_id),
            lambda data: data.__setitem__("status", "failed"),
        )
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_run_attempt_mismatches_workspace_attempt(self):
        task_id = self.run_and_review(read_only=True)
        self._patch_json(
            self._latest_workspace_path(task_id),
            lambda data: data.__setitem__("attempt", 2),
        )
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_run_attempt_mismatches_state_attempt(self):
        task_id = self.run_and_review(read_only=True)
        self._patch_json(
            self._task_dir(task_id) / "state.json",
            lambda data: data.__setitem__("attempt", 2),
        )
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_completion_evidence_missing(self):
        task_id = self.run_and_review(read_only=True)
        self._patch_json(
            self._latest_run_path(task_id),
            lambda data: data.__setitem__("completion_evidence", None),
        )
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_mutation_required_is_not_false(self):
        task_id = self.run_and_review(read_only=True)
        self._patch_json(
            self._latest_run_path(task_id),
            lambda data: data["completion_evidence"].__setitem__(
                "mutation_required", True
            ),
        )
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_workspace_effect_not_no_changes(self):
        task_id = self.run_and_review(read_only=True)
        self._patch_json(
            self._latest_run_path(task_id),
            lambda data: data["completion_evidence"].__setitem__(
                "workspace_effect", "changes_present"
            ),
        )
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_effective_outcome_not_completed(self):
        task_id = self.run_and_review(read_only=True)
        self._patch_json(
            self._latest_run_path(task_id),
            lambda data: data["completion_evidence"].__setitem__(
                "effective_outcome", "failed"
            ),
        )
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_process_success_not_true(self):
        task_id = self.run_and_review(read_only=True)
        self._patch_json(
            self._latest_run_path(task_id),
            lambda data: data["completion_evidence"].__setitem__(
                "process_success", False
            ),
        )
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_requirement_resolutions_corrupt(self):
        task_id = self.run_and_review(read_only=True)
        (
            self._task_dir(task_id) / "requirements" / "requirement_corrupt.json"
        ).write_text("{not-json", encoding="utf-8")
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_requirement_resolutions_empty(self):
        task_id = self.run_and_review(read_only=True)
        for path in (self._task_dir(task_id) / "requirements").glob(
            "requirement_*.json"
        ):
            path.unlink()
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_required_capabilities_empty(self):
        task_id = self.run_and_review(read_only=True)
        self._patch_json(
            self._latest_requirement_path(task_id),
            lambda data: data.__setitem__("required_capabilities", []),
        )
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_required_capabilities_require_mutation(self):
        task_id = self.run_and_review(read_only=True)
        self._patch_json(
            self._latest_requirement_path(task_id),
            lambda data: data.__setitem__("required_capabilities", ["code.modify"]),
        )
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_snapshot_commit_differs_from_base_revision(self):
        def add_empty_commit(_task_id, workspace):
            _git(self.projects / workspace.path, "commit", "--allow-empty", "-m", "noop")

        task_id = self.run_and_review(read_only=True, before_snapshot=add_empty_commit)
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_workspace_has_changed_files(self):
        task_id = self.run_and_review(read_only=True)
        self._patch_json(
            self._latest_workspace_path(task_id),
            lambda data: data.__setitem__("changed_files", ["extra.txt"]),
        )
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_workspace_has_nonzero_insertions(self):
        task_id = self.run_and_review(read_only=True)
        self._patch_json(
            self._latest_workspace_path(task_id),
            lambda data: data.__setitem__("insertions", 1),
        )
        self._assert_not_classified_read_only(task_id)

    def test_fail_closed_when_workspace_has_nonzero_deletions(self):
        task_id = self.run_and_review(read_only=True)
        self._patch_json(
            self._latest_workspace_path(task_id),
            lambda data: data.__setitem__("deletions", 1),
        )
        self._assert_not_classified_read_only(task_id)


class ReadOnlyPublishCoreTests(ReadOnlyPublishFixture):
    """Core #67 behaviour: read-only accepted task rejects publish proposal and surfaces status."""

    def _web_client(self) -> TestClient:
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
        )
        return TestClient(create_app(settings=settings, service=self.service))

    def test_accepted_read_only_task_to_dict_marks_publish_not_applicable(self):
        task_id = self.run_and_review(read_only=True, decision="accepted")
        payload = self.service.get_task("demo", task_id).to_dict()
        self.assertIsNone(payload["publish"])
        self.assertEqual(payload["publish_status"], PUBLISH_NOT_APPLICABLE_READ_ONLY)
        self.assertFalse(payload["publish_proposal_available"])
        self.assertFalse(payload["publish_ready"])

    def test_accepted_read_only_task_rejects_publish_proposal_with_zero_records(self):
        task_id = self.run_and_review(read_only=True, decision="accepted")
        with self.assertRaises(InvalidPublishTransition) as ctx:
            self.service.create_publish_proposal(
                "demo", task_id, principal=self.principal
            )
        self.assertEqual(str(ctx.exception), PUBLISH_NOT_APPLICABLE_READ_ONLY)
        records, issues = PublishStore(self.project).scan(task_id)
        self.assertEqual(records, [])
        self.assertEqual(issues, [])
        self.assertFalse((self._task_dir(task_id) / "publishes").exists())

    def test_web_api_post_publishes_returns_409_for_read_only_task(self):
        task_id = self.run_and_review(read_only=True, decision="accepted")
        client = self._web_client()
        response = client.post(f"/tasks/demo/{task_id}/publishes")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json(), {"detail": "publish_not_applicable_read_only"}
        )
        records, issues = PublishStore(self.project).scan(task_id)
        self.assertEqual(records, [])
        self.assertEqual(issues, [])


class ReadOnlyPublishSurfaceTests(ReadOnlyPublishFixture):
    """Exact-text surface tests for Web and Telegram (#67)."""

    OPERATOR = 4242

    def _web_client(self) -> TestClient:
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
        )
        return TestClient(create_app(settings=settings, service=self.service))

    def _telegram(self, handler, *args) -> list[str]:
        message = SimpleNamespace(reply_text=mock.AsyncMock())
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=self.OPERATOR), message=message
        )
        context = SimpleNamespace(
            args=list(args),
            application=SimpleNamespace(
                bot_data={
                    "settings": SimpleNamespace(
                        allowed_user_id=self.OPERATOR, telegram_default_agent=None
                    ),
                    "coordination": self.service,
                }
            ),
        )
        with mock.patch.object(telegram, "_principal", return_value=self.principal):
            asyncio.run(handler(update, context))
        return [call.args[0] for call in message.reply_text.await_args_list]

    def test_web_dashboard_row_and_live_view_surface_exact_read_only_text(self):
        task_id = self.run_and_review(read_only=True, decision="accepted")
        payload = self.service.get_task("demo", task_id).to_dict()

        row = _task_row(
            payload,
            permissions={
                Capability.PUBLISH_PROPOSE,
                Capability.PUBLISH_PREFLIGHT,
                Capability.PUBLISH_EXECUTE,
                Capability.PUBLISH_CANCEL,
            },
        )
        expected_cell = (
            "<td>accepted · publish not applicable "
            "(read-only task, nothing to publish)</td>"
        )
        self.assertIn(expected_cell, row)
        self.assertNotIn("Create Publish Proposal", row)
        self.assertNotIn("not proposed", row)
        self.assertNotIn("failed", row.lower())

        client = self._web_client()
        live_page = client.get(f"/tasks/demo/{task_id}/live").text
        self.assertIn(
            "<tr><th>Publish</th><td>not applicable (read-only task, nothing to publish)</td></tr>",
            live_page,
        )
        self.assertNotIn("<tr><th>Publish</th><td>not proposed</td></tr>", live_page)
        self.assertNotIn("publish_no_changes", live_page)

    def test_telegram_status_and_publishstatus_surface_exact_read_only_text(self):
        task_id = self.run_and_review(read_only=True, decision="accepted")

        status_replies = self._telegram(telegram.status, task_id)
        self.assertEqual(len(status_replies), 1)
        status_lines = status_replies[0].splitlines()
        self.assertIn("Publish-ready: no", status_lines)
        self.assertIn(
            "Publish: not applicable (read-only task, nothing to publish)",
            status_lines,
        )
        self.assertFalse(any("not proposed" in line for line in status_lines))
        self.assertFalse(any("publish_no_changes" in line for line in status_lines))

        publish_replies = self._telegram(telegram.publish_status, task_id)
        self.assertEqual(
            publish_replies,
            [
                "Publish: publish_not_applicable_read_only\n"
                "Note: read-only task, nothing to publish"
            ],
        )

    def test_mutating_task_surfaces_remain_unchanged(self):
        task_id = self.run_and_review(read_only=False, decision="accepted")
        payload = self.service.get_task("demo", task_id).to_dict()

        row = _task_row(payload, permissions={Capability.PUBLISH_PROPOSE})
        self.assertIn("Create Publish Proposal", row)
        self.assertIn("not proposed", row)
        self.assertNotIn("not applicable (read-only task, nothing to publish)", row)

        status_replies = self._telegram(telegram.status, task_id)
        self.assertIn("Publish: not proposed → -", status_replies[0].splitlines())

        publish_replies = self._telegram(telegram.publish_status, task_id)
        self.assertIn("Publish: not proposed", publish_replies[0].splitlines())
