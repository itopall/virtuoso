import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.authorization import (
    AuthorizationDenied,
    AuthorizationService,
    Capability,
    Principal,
    PrincipalGrant,
    PrincipalSource,
    PrincipalType,
    StaticAuthorizationPolicy,
)
from virtuoso.core.models import ExecutionResult, PublishStatus
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.validation import (
    ValidationCheck,
    ValidationPipeline,
    ValidationProfile,
)
from virtuoso.gateways.web import _task_row
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.outbox import OutboxStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.publish_store import InvalidPublishTransition, PublishStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.validation_store import ValidationStore
from virtuoso.vcs.publish import GitPublishManager
from virtuoso.vcs.worktree import GitWorktreeManager


def git(cwd: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments], cwd=cwd, capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout.strip()


class QueueWriter:
    def __init__(self):
        self.changes = []

    def queue(self, filename, content):
        self.changes.append((filename, content))

    def queue_many(self, *changes):
        self.changes.append(list(changes))

    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        selected = self.changes.pop(0)
        changes = selected if isinstance(selected, list) else [selected]
        root = Path(execution_path)
        for filename, content in changes:
            (root / filename).write_text(content, encoding="utf-8")
        cache = root / "__pycache__"
        cache.mkdir()
        (cache / "runtime.cpython-310.pyc").write_bytes(b"runtime")
        return ExecutionResult(True, "writer", 0, stdout="done")


class PublishBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        (self.project.project_path / "file.txt").write_text("original\n", encoding="utf-8")
        git(self.project.project_path, "init", "-b", "trunk")
        git(self.project.project_path, "config", "user.name", "Virtuoso Test")
        git(self.project.project_path, "config", "user.email", "test@example.invalid")
        git(self.project.project_path, "add", "file.txt")
        git(self.project.project_path, "commit", "-m", "initial")
        self.initial = git(self.project.project_path, "rev-parse", "HEAD")
        self.worktrees = GitWorktreeManager(
            self.projects, self.projects / ".virtuoso" / "worktrees"
        )
        self.publisher = GitPublishManager(
            self.projects, self.projects / ".virtuoso" / "integration"
        )
        self.pass_profile = self.profile("pass", "print('ok')")
        definition = AgentDefinition(
            "writer", "tests.fakes:FakeAdapter", "Writer", True, "fake", 5,
            capabilities=(
                AgentTaskCapability.CODE_MODIFY,
                AgentTaskCapability.TEST_WRITE,
            ),
        )
        registry = AgentRegistry([definition], default_agent="writer")
        self.writer = QueueWriter()
        registry.register_instance(definition, self.writer)
        self.service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry,
            workspace_mode="worktree",
            workspace_manager=self.worktrees,
            validation_pipeline=ValidationPipeline(self.pass_profile, self.worktrees),
            publish_vcs=self.publisher,
            integration_root=self.projects / ".virtuoso" / "integration",
            event_outbox_retry_seconds=0,
        )
        self.principal = Principal.local_operator()

    def tearDown(self):
        self.temporary.cleanup()

    def profile(self, name, script):
        path = self.root / f"validation-{name}.json"
        path.write_text(json.dumps({"profiles": {"default": {"checks": [{
            "name": name,
            "command": [sys.executable, "-c", script],
            "timeout_seconds": 5,
            "required": True,
            "working_directory": "task_workspace",
        }]}}}), encoding="utf-8")
        return ValidationProfile.from_file(path)

    def accepted(self, filename="feature.txt", content="feature\n"):
        self.writer.queue(filename, content)
        submission = self.service.submit_task("change", project_name="demo")
        outcome = self.service.execute_task("demo", submission.task_id)
        self.assertTrue(outcome.success)
        detail = self.service.get_task("demo", submission.task_id)
        workspace = detail.workspaces[-1]
        snapshot = self.service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.principal
        )
        review = self.service.review_task(
            "demo", submission.task_id, "accepted", principal=self.principal
        )
        return submission, workspace, snapshot, review

    def proposal_ready(self, filename="feature.txt", content="feature\n"):
        submission, workspace, snapshot, review = self.accepted(filename, content)
        proposal = self.service.create_publish_proposal(
            "demo", submission.task_id, principal=self.principal
        )
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.initial)
        ready = self.service.run_publish_preflight(
            "demo", submission.task_id, proposal.publish_id,
            principal=self.principal,
        )
        return submission, workspace, snapshot, review, ready

    def test_proposal_requires_accepted_snapshot_and_is_durable(self):
        self.writer.queue("new.txt", "new\n")
        submission = self.service.submit_task("change", project_name="demo")
        self.service.execute_task("demo", submission.task_id)
        with self.assertRaisesRegex(InvalidPublishTransition, "not_accepted"):
            self.service.create_publish_proposal(
                "demo", submission.task_id, principal=self.principal
            )

        workspace = self.service.get_task("demo", submission.task_id).workspaces[-1]
        self.service.review_task(
            "demo", submission.task_id, "rejected",
            principal=self.principal, reason="not ready"
        )
        with self.assertRaises(InvalidPublishTransition):
            self.service.create_publish_proposal(
                "demo", submission.task_id, principal=self.principal
            )
        self.assertFalse((self.project.tasks_dir / submission.task_id / "publishes").exists())

    def test_target_policy_uses_current_branch_and_rejects_ref_expressions(self):
        submission, _, _, _ = self.accepted()
        proposal = self.service.create_publish_proposal(
            "demo", submission.task_id, principal=self.principal
        )
        self.assertEqual(proposal.target_branch, "trunk")
        for target in ("HEAD~1", "refs/heads/trunk", "origin/trunk", "../trunk"):
            with self.subTest(target=target):
                with self.assertRaises(ValueError):
                    self.service.create_publish_proposal(
                        "demo", submission.task_id, target,
                        principal=self.principal,
                    )

    def test_web_publish_action_is_ready_only_confirmed_and_escaped(self):
        base = {
            "id": "task_1",
            "project": "demo",
            "status": "succeeded",
            "selected_agent": "writer",
            "current_agent": "writer",
            "attempt_count": 1,
            "retry_count": 0,
            "workspace": {"workspace_id": "workspace_1", "snapshot_commit": "a" * 40},
            "validation": {"status": "passed"},
            "review": {"status": "accepted"},
            "publish": {
                "publish_id": "publish_1",
                "status": "ready",
                "target_branch": "<script>alert(1)</script>",
                "preflight_result": {"changed_files": ["file.txt"]},
            },
        }
        rendered = _task_row(base)
        self.assertIn("/publish", rendered)
        self.assertIn("confirm(", rendered)
        self.assertIn("&lt;script&gt;", rendered)
        self.assertNotIn("<script>alert", rendered)
        base["publish"]["status"] = "proposed"
        self.assertNotIn(">Publish</button>", _task_row(base))

    def test_clean_preflight_does_not_publish_and_explicit_publish_is_idempotent(self):
        submission, _, snapshot, review, ready = self.proposal_ready()
        self.assertEqual(ready.status, PublishStatus.READY)
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.initial)
        self.assertEqual((self.project.project_path / "file.txt").read_text(), "original\n")
        self.assertEqual(ready.review_id, review.review_id)
        self.assertEqual(ready.snapshot_commit, snapshot.commit)
        self.assertEqual(ready.preflight_result["changed_files"], ["feature.txt"])
        integration = self.publisher.integration_path(ready.integration_workspace)
        self.assertFalse((integration / "__pycache__").exists())

        published = self.service.publish(
            "demo", submission.task_id, ready.publish_id,
            principal=self.principal,
        )
        again = self.service.publish(
            "demo", submission.task_id, ready.publish_id,
            principal=self.principal,
        )

        self.assertEqual(published.status, PublishStatus.PUBLISHED)
        self.assertEqual(again.merge_commit, published.merge_commit)
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), published.merge_commit)
        parents = git(self.project.project_path, "show", "-s", "--format=%P", published.merge_commit).split()
        self.assertEqual(parents, [self.initial, snapshot.commit])
        self.assertTrue((self.project.project_path / "feature.txt").exists())
        events, _ = OutboxStore(self.project).scan()
        completed = [item for item in events if item.event_name == "publish.completed"]
        self.assertEqual(len(completed), 1)
        self.service.reconcile_events("demo", force=True)
        audit = [item for item in read_audit_log(self.project.log_path) if item.get("event_id") == published.event_id]
        self.assertEqual(len(audit), 1)

    def test_full_lifecycle_keeps_runtime_state_outside_canonical_git(self):
        unittest_profile = ValidationProfile(
            "python-unittest",
            [ValidationCheck(
                "python-unittest-discovery",
                [sys.executable, "-m", "unittest", "discover"],
                10,
                True,
                "task_workspace",
                {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": ""},
            )],
        )
        pipeline = ValidationPipeline(unittest_profile, self.worktrees)
        self.service.validation_pipeline = pipeline
        self.service.publish_service.validation_pipeline = pipeline
        self.writer.queue_many(
            ("modulus.py", "def modulus(a, b):\n    return a % b\n"),
            (
                "test_modulus.py",
                "import unittest\n\n"
                "from modulus import modulus\n\n"
                "class ModulusTests(unittest.TestCase):\n"
                "    def test_modulus(self):\n"
                "        self.assertEqual(modulus(7, 3), 1)\n",
            ),
        )
        submission = self.service.submit_task(
            "add modulus", project_name="demo",
            required_capabilities=["code.modify", "test.write"],
        )
        self.assertEqual(git(self.project.project_path, "status", "--porcelain"), "")

        outcome = self.service.execute_task("demo", submission.task_id)
        self.assertTrue(outcome.success, outcome.result.stderr)
        self.assertEqual(git(self.project.project_path, "status", "--porcelain"), "")
        detail = self.service.get_task("demo", submission.task_id)
        workspace = detail.workspaces[-1]
        snapshot = self.service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.principal
        )
        self.assertEqual(git(self.project.project_path, "status", "--porcelain"), "")
        self.service.review_task(
            "demo", submission.task_id, "accepted", principal=self.principal
        )
        self.assertEqual(git(self.project.project_path, "status", "--porcelain"), "")
        proposal = self.service.create_publish_proposal(
            "demo", submission.task_id, principal=self.principal
        )
        self.assertEqual(git(self.project.project_path, "status", "--porcelain"), "")
        ready = self.service.run_publish_preflight(
            "demo", submission.task_id, proposal.publish_id,
            principal=self.principal,
        )
        self.assertEqual(ready.status, PublishStatus.READY)
        self.assertEqual(git(self.project.project_path, "status", "--porcelain"), "")
        published = self.service.publish(
            "demo", submission.task_id, ready.publish_id,
            principal=self.principal,
        )

        self.assertEqual(published.status, PublishStatus.PUBLISHED)
        self.assertEqual(git(self.project.project_path, "status", "--porcelain"), "")
        self.assertEqual(
            set(git(
                self.project.project_path, "diff", "--name-only",
                self.initial, published.merge_commit,
            ).splitlines()),
            {"modulus.py", "test_modulus.py"},
        )
        self.assertTrue((self.project.tasks_dir / submission.task_id).is_dir())
        self.assertFalse(self.project.tasks_dir.is_relative_to(self.project.project_path))
        restarted = ProjectStore.from_name(self.projects, "demo")
        self.assertEqual(TaskStore(restarted).get_task(submission.task_id).state.id, submission.task_id)
        self.assertEqual(
            PublishStore(restarted).get(submission.task_id, proposal.publish_id).status,
            PublishStatus.PUBLISHED,
        )

    def test_dirty_target_blocks_without_changing_user_file(self):
        submission, _, _, _ = self.accepted()
        proposal = self.service.create_publish_proposal(
            "demo", submission.task_id, principal=self.principal
        )
        source = self.project.project_path / "file.txt"
        source.write_text("user work\n", encoding="utf-8")
        untracked = self.project.project_path / "user-notes.txt"
        untracked.write_text("preserve me\n", encoding="utf-8")

        result = self.service.run_publish_preflight(
            "demo", submission.task_id, proposal.publish_id,
            principal=self.principal,
        )

        self.assertEqual(result.status, PublishStatus.FAILED)
        self.assertEqual(result.failure_reason, "publish_target_dirty")
        self.assertEqual(source.read_text(), "user work\n")
        self.assertEqual(untracked.read_text(), "preserve me\n")
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.initial)

    def test_conflict_is_visible_and_integration_workspace_is_preserved(self):
        submission, _, _, _ = self.accepted("file.txt", "task version\n")
        (self.project.project_path / "file.txt").write_text("target version\n")
        git(self.project.project_path, "add", "file.txt")
        git(self.project.project_path, "commit", "-m", "target divergence")
        target = git(self.project.project_path, "rev-parse", "HEAD")
        proposal = self.service.create_publish_proposal(
            "demo", submission.task_id, principal=self.principal
        )

        result = self.service.run_publish_preflight(
            "demo", submission.task_id, proposal.publish_id,
            principal=self.principal,
        )

        self.assertEqual(result.status, PublishStatus.CONFLICTED)
        self.assertIn("file.txt", result.integration_workspace.conflicts)
        self.assertTrue(self.publisher.integration_path(result.integration_workspace).exists())
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), target)
        self.assertEqual((self.project.project_path / "file.txt").read_text(), "target version\n")

    def test_stale_target_rejects_authorized_merge(self):
        submission, _, _, _, ready = self.proposal_ready()
        (self.project.project_path / "other.txt").write_text("advance\n")
        git(self.project.project_path, "add", "other.txt")
        git(self.project.project_path, "commit", "-m", "advance target")
        advanced = git(self.project.project_path, "rev-parse", "HEAD")

        result = self.service.publish(
            "demo", submission.task_id, ready.publish_id,
            principal=self.principal,
        )

        self.assertEqual(result.status, PublishStatus.FAILED)
        self.assertEqual(result.failure_reason, "publish_target_stale")
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), advanced)
        self.assertFalse((self.project.project_path / "feature.txt").exists())

    def test_integration_validation_failure_preserves_main_and_workspace(self):
        submission, _, _, _ = self.accepted()
        failing = ValidationPipeline(
            self.profile("fail", "raise SystemExit(3)"), self.worktrees
        )
        self.service.publish_service.validation_pipeline = failing
        proposal = self.service.create_publish_proposal(
            "demo", submission.task_id, principal=self.principal
        )

        result = self.service.run_publish_preflight(
            "demo", submission.task_id, proposal.publish_id,
            principal=self.principal,
        )

        self.assertEqual(result.status, PublishStatus.VALIDATION_FAILED)
        self.assertEqual(result.failure_reason, "integration_validation_failed")
        self.assertTrue(self.publisher.integration_path(result.integration_workspace).exists())
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.initial)

    def test_crash_after_merge_is_reconciled_without_second_merge(self):
        submission, _, _, _, ready = self.proposal_ready()
        authorized = self.service.authorize_publish(
            "demo", submission.task_id, ready.publish_id,
            principal=self.principal,
        )
        result = self.publisher.merge_snapshot(
            self.project.project_path,
            authorized.integration_workspace,
            authorized.preflight_result["integration_fingerprint"],
            authorized.publish_id,
            "alice",
        )
        self.assertTrue(result.success)
        self.assertEqual(PublishStore(self.project).get(submission.task_id, ready.publish_id).status, PublishStatus.AUTHORIZED)

        reconciled = self.service.reconcile_publishes("demo", submission.task_id)[0]
        again = self.service.publish(
            "demo", submission.task_id, ready.publish_id,
            principal=self.principal,
        )

        self.assertEqual(reconciled.status, PublishStatus.PUBLISHED)
        self.assertEqual(again.merge_commit, result.merge_commit)
        commits = git(self.project.project_path, "log", "--format=%H", "--merges").splitlines()
        self.assertEqual(commits.count(result.merge_commit), 1)

    def test_crash_after_commit_before_target_update_resumes_on_operator_action(self):
        submission, _, _, _, ready = self.proposal_ready()
        authorized = self.service.authorize_publish(
            "demo", submission.task_id, ready.publish_id,
            principal=self.principal,
        )
        integration = self.publisher.integration_path(
            authorized.integration_workspace
        )
        git(
            integration,
            "-c", "user.name=Virtuoso Publisher",
            "-c", "user.email=virtuoso@localhost",
            "commit", "-m", f"merge: Virtuoso publish {ready.publish_id} by alice",
        )
        candidate = git(integration, "rev-parse", "HEAD")
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.initial)

        published = self.service.publish(
            "demo", submission.task_id, ready.publish_id,
            principal=self.principal,
        )

        self.assertEqual(published.status, PublishStatus.PUBLISHED)
        self.assertEqual(published.merge_commit, candidate)
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), candidate)
        self.assertEqual(
            git(self.project.project_path, "log", "--format=%H", "--merges").splitlines().count(candidate),
            1,
        )

    def test_two_ready_publishes_serialize_and_second_becomes_stale(self):
        first = self.proposal_ready("one.txt", "one\n")
        second = self.proposal_ready("two.txt", "two\n")
        results = []

        def publish(bundle):
            submission, _, _, _, ready = bundle
            results.append(self.service.publish(
                "demo", submission.task_id, ready.publish_id,
                principal=self.principal,
            ))

        threads = [
            threading.Thread(target=publish, args=(first,)),
            threading.Thread(target=publish, args=(second,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        self.assertEqual(sorted(item.status.value for item in results), ["failed", "published"])
        failed = next(item for item in results if item.status == PublishStatus.FAILED)
        self.assertEqual(failed.failure_reason, "publish_target_stale")

    def test_manual_revalidation_preserves_history_and_review(self):
        failing = ValidationPipeline(
            self.profile("task-fail", "raise SystemExit(2)"), self.worktrees
        )
        self.service.validation_pipeline = failing
        self.writer.queue("fix.txt", "fix\n")
        submission = self.service.submit_task("change", project_name="demo")
        self.service.execute_task("demo", submission.task_id)
        before = self.service.get_task("demo", submission.task_id)
        workspace = before.workspaces[-1]
        review_id = before.reviews[-1].review_id
        old_validation_id = before.validations[-1].validation_id
        self.service.validation_pipeline = ValidationPipeline(self.pass_profile, self.worktrees)

        fresh = self.service.revalidate_workspace(
            "demo", workspace.workspace_id, principal=self.principal
        )
        after = self.service.get_task("demo", submission.task_id)

        self.assertNotEqual(fresh.validation_id, old_validation_id)
        self.assertEqual(len(after.validations), 2)
        self.assertEqual(len(after.reviews), 1)
        self.assertEqual(after.reviews[-1].review_id, review_id)
        self.assertEqual(after.reviews[-1].validation_id, fresh.validation_id)
        self.assertEqual(
            ValidationStore(self.project).get(submission.task_id, old_validation_id).status.value,
            "failed",
        )

    def test_role_separation_smoke_reviewer_accepts_publisher_merges(self):
        reviewer = Principal(
            "operator:reviewer", PrincipalType.OPERATOR, "Reviewer",
            PrincipalSource.CLI, True,
        )
        publisher = Principal(
            "operator:publisher", PrincipalType.OPERATOR, "Publisher",
            PrincipalSource.CLI, True,
        )
        authorization = AuthorizationService(StaticAuthorizationPolicy(
            schema_version=1,
            roles={
                "reviewer": frozenset({
                    Capability.WORKSPACE_SNAPSHOT,
                    Capability.REVIEW_DECIDE,
                }),
                "publisher": frozenset({
                    Capability.PUBLISH_PROPOSE,
                    Capability.PUBLISH_PREFLIGHT,
                    Capability.PUBLISH_EXECUTE,
                }),
            },
            grants={
                reviewer.principal_id: PrincipalGrant(
                    reviewer, ("reviewer",), frozenset({"demo"})
                ),
                publisher.principal_id: PrincipalGrant(
                    publisher, ("publisher",), frozenset({"demo"})
                ),
            },
            policy_id="role-separation-smoke-v1",
        ))
        self.service.authorization = authorization
        self.service.publish_service.authorization = authorization
        self.principal = reviewer

        submission, _, snapshot, review = self.accepted(
            "separated.txt", "separated\n"
        )
        self.assertEqual(review.reviewer, reviewer.principal_id)
        with self.assertRaises(AuthorizationDenied):
            self.service.review_task(
                "demo", submission.task_id, "accepted", principal=publisher
            )
        proposal = self.service.create_publish_proposal(
            "demo", submission.task_id, principal=publisher
        )
        ready = self.service.run_publish_preflight(
            "demo", submission.task_id, proposal.publish_id,
            principal=publisher,
        )
        self.assertEqual(ready.status, PublishStatus.READY)
        with self.assertRaises(AuthorizationDenied):
            self.service.publish(
                "demo", submission.task_id, ready.publish_id,
                principal=reviewer,
            )
        self.assertEqual(
            git(self.project.project_path, "rev-parse", "HEAD"), self.initial
        )

        published = self.service.publish(
            "demo", submission.task_id, ready.publish_id,
            principal=publisher,
        )
        self.assertEqual(published.status, PublishStatus.PUBLISHED)
        self.assertEqual(published.authorized_by, publisher.principal_id)
        self.assertEqual(published.snapshot_commit, snapshot.commit)
        events, _ = OutboxStore(self.project).scan()
        completed = next(
            item for item in events if item.event_name == "publish.completed"
        )
        self.assertEqual(
            completed.payload["principal_id"], publisher.principal_id
        )


if __name__ == "__main__":
    unittest.main()
