import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fakes import FakeAdapter
from fastapi import HTTPException
from virtuoso.agents.base import AgentCapability
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.configuration import Settings
from virtuoso.core.advisory_review import (
    AdvisoryReviewContext,
    AdvisoryReviewExecutionError,
    AdvisoryReviewResultError,
    AdvisoryReviewer,
    parse_review_suggestion,
)
from virtuoso.core.analyzer import (
    AnalyzerContext,
    RequirementSuggestionDecision,
    SuggestionStatus,
    TaskKind,
    parse_structured_suggestion,
)
from virtuoso.core.authorization import (
    AuthorizationDenied,
    Principal,
    PrincipalSource,
    PrincipalType,
)
from virtuoso.core.models import ExecutionResult, ReviewStatus, TaskStatus
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.reviewer_routing import (
    ReviewerRouter,
    ReviewerSelectionRequest,
)
from virtuoso.core.validation import ValidationPipeline, ValidationProfile
from virtuoso.gateways.telegram import _format_task
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.reviewers.cli import ConfiguredCliAdvisoryReviewer
from virtuoso.reviewers.registry import (
    ReviewerConfigError,
    ReviewerDefinition,
    ReviewerRegistry,
)
from virtuoso.storage.advisory_review_store import AdvisoryReviewStore
from virtuoso.storage.reviewer_routing_store import ReviewerRoutingStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.review_store import InvalidReviewTransition
from virtuoso.storage.suggestion_store import SuggestionStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.vcs.worktree import GitWorktreeManager


def git(cwd, *args):
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


def reviewer_output(
    verdict="looks_good",
    confidence=0.9,
    findings=(),
    summary="The snapshot looks consistent with the task.",
):
    return json.dumps(
        {
            "schema_version": 1,
            "verdict": verdict,
            "confidence": confidence,
            "summary": summary,
            "findings": list(findings),
        }
    )


def finding(
    finding_id="finding_1",
    *,
    severity="high",
    category="testing",
    file="implemented.txt",
    line_start=1,
    line_end=1,
    title="Regression path is untested",
    message="The new behavior lacks a focused regression check.",
    suggested_action="Add a regression test.",
):
    return {
        "finding_id": finding_id,
        "severity": severity,
        "category": category,
        "file": file,
        "line_start": line_start,
        "line_end": line_end,
        "title": title,
        "message": message,
        "suggested_action": suggested_action,
    }


class AvailableAdapter(FakeAdapter):
    def detect(self):
        return AgentCapability(True, self.key, "fake-1", True)


class WritingAdapter(AvailableAdapter):
    def __init__(self, key):
        super().__init__(key, [])
        self.paths = []

    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        path = Path(execution_path)
        self.paths.append(path)
        (path / "implemented.txt").write_text(
            f"implemented by {self.key}\n", encoding="utf-8"
        )
        return ExecutionResult(True, self.key, 0, stdout="done")


class FakeReviewer(AdvisoryReviewer):
    name = "fake"
    version = "fake-1"

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = 0
        self.contexts = []

    def review(self, context):
        self.calls += 1
        self.contexts.append(context)
        selected = self.outputs.pop(0)
        if isinstance(selected, Exception):
            raise selected
        return parse_review_suggestion(
            selected,
            context,
            reviewer=self.name,
            reviewer_version=self.version,
        )


def agent_definition(key):
    return AgentDefinition(
        key=key,
        adapter_path="tests.fakes:FakeAdapter",
        display_name=key.title(),
        enabled=True,
        executable="fake",
        timeout_seconds=5,
        capabilities=(
            AgentTaskCapability.CODE_MODIFY,
            AgentTaskCapability.REVIEW_SUGGEST,
        ),
        priority=50,
    )


def review_definition(name, agent_key, priority=50):
    return ReviewerDefinition(
        name=name,
        agent_key=agent_key,
        adapter_path="virtuoso.reviewers.cli:ConfiguredCliAdvisoryReviewer",
        enabled=True,
        executable="fake",
        arguments=("{prompt}",),
        timeout_seconds=2,
        version="fake-1",
        priority=priority,
        max_findings=10,
        max_summary_chars=2000,
        max_finding_chars=2000,
        max_patch_bytes=32 * 1024,
    )


class AdvisoryReviewerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        (self.project.project_path / ".gitignore").write_text(".ai/\n")
        (self.project.project_path / "tracked.txt").write_text("original\n")
        git(self.project.project_path, "init")
        git(self.project.project_path, "config", "user.name", "Virtuoso Test")
        git(
            self.project.project_path,
            "config",
            "user.email",
            "virtuoso@example.invalid",
        )
        git(self.project.project_path, "add", ".")
        git(self.project.project_path, "commit", "-m", "initial")
        self.manager = GitWorktreeManager(
            self.projects, self.projects / ".virtuoso" / "worktrees"
        )
        profile = self.root / "validation.json"
        profile.write_text(
            json.dumps(
                {
                    "profiles": {
                        "default": {
                            "checks": [
                                {
                                    "name": "pass",
                                    "command": [
                                        sys.executable,
                                        "-c",
                                        "print('validated')",
                                    ],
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
        codex, claude = agent_definition("codex"), agent_definition("claude")
        self.agents = AgentRegistry([codex, claude], default_agent="codex")
        self.writer = WritingAdapter("codex")
        self.agents.register_instance(codex, self.writer)
        self.agents.register_instance(claude, AvailableAdapter("claude", []))
        self.cross = FakeReviewer([])
        self.self_reviewer = FakeReviewer([])
        cross_definition = review_definition("claude-reviewer", "claude")
        self_definition = review_definition("codex-reviewer", "codex")
        self.reviewers = ReviewerRegistry(
            [cross_definition, self_definition],
            default_reviewer="claude-reviewer",
        )
        self.reviewers.register_instance(cross_definition, self.cross)
        self.reviewers.register_instance(self_definition, self.self_reviewer)
        self.service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=self.agents,
            workspace_mode="worktree",
            workspace_manager=self.manager,
            validation_pipeline=ValidationPipeline(
                ValidationProfile.from_file(profile), self.manager
            ),
            reviewer_registry=self.reviewers,
            event_outbox_retry_seconds=0,
        )
        self.operator = Principal.local_operator()

    def tearDown(self):
        self.temporary.cleanup()

    def execute(self, description="Change the implementation"):
        submission = self.service.submit_task(
            description, project_name="demo", agent="codex"
        )
        outcome = self.service.execute_task("demo", submission.task_id)
        self.assertTrue(outcome.success)
        return submission, self.service.get_task("demo", submission.task_id)

    def snapshotted(self, description="Change the implementation"):
        submission, detail = self.execute(description)
        workspace = detail.workspaces[-1]
        snapshot = self.service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.operator
        )
        return submission, snapshot.commit

    @staticmethod
    def endpoint(app, path, method="GET"):
        for route in app.routes:
            if route.path == path and method in getattr(route, "methods", set()):
                return route.endpoint
        raise AssertionError(path)

    def test_strict_schema_taxonomy_paths_and_limits(self):
        context = AdvisoryReviewContext(
            "task_1",
            "demo",
            "workspace_1",
            "a" * 40,
            "b" * 40,
            "codex",
            "task",
            "patch",
            ("file.py",),
            {"status": "passed"},
            "conventions",
            "sha256:" + "c" * 64,
        )
        valid = parse_review_suggestion(
            reviewer_output(findings=(finding(),)),
            context,
            reviewer="claude",
            reviewer_version="1",
        )
        self.assertEqual(valid.verdict.value, "looks_good")
        invalid = [
            "not-json",
            reviewer_output(verdict="accepted"),
            reviewer_output(findings=(finding(severity="blocker"),)),
            reviewer_output(findings=(finding(category="style"),)),
            reviewer_output(findings=(finding(file="../secret"),)),
            reviewer_output(
                findings=(finding("finding_same"), finding("finding_same"))
            ),
            reviewer_output(findings=(finding(line_start=3, line_end=2),)),
            json.dumps(
                {
                    "schema_version": 1,
                    "verdict": "looks_good",
                    "confidence": 1,
                    "summary": "ok",
                    "findings": [],
                    "accepted": True,
                }
            ),
        ]
        for raw in invalid:
            with self.subTest(raw=raw[:60]):
                with self.assertRaises(AdvisoryReviewResultError):
                    parse_review_suggestion(
                        raw,
                        context,
                        reviewer="claude",
                        reviewer_version="1",
                        max_findings=1,
                    )

    def test_config_is_separate_strict_and_safe_default(self):
        path = self.root / "reviewers.json"
        path.write_text(
            json.dumps(
                {"schema_version": 1, "default_reviewer": None, "reviewers": {}}
            ),
            encoding="utf-8",
        )
        registry = ReviewerRegistry.from_file(path)
        self.assertEqual(registry.keys(), ())
        with self.assertRaises(ReviewerConfigError):
            registry.get()
        path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "default_reviewer": "bad",
                    "reviewers": {
                        "bad": {
                            "agent_key": "claude",
                            "adapter": "virtuoso.reviewers.cli:ConfiguredCliAdvisoryReviewer",
                            "enabled": True,
                            "executable": "tool",
                            "arguments": ["--json"],
                            "timeout_seconds": 1,
                            "version": "1",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ReviewerConfigError, "prompt placeholder"):
            ReviewerRegistry.from_file(path)

    def test_auto_selection_is_snapshot_bound_durable_and_self_review_safe(self):
        submission, snapshot = self.snapshotted()
        self.cross.outputs.append(reviewer_output(confidence=1.0))
        before = list(self.service.get_task("demo", submission.task_id).routings)

        suggestion = self.service.run_advisory_review(
            "demo", submission.task_id, principal=self.operator, reviewer_name="auto"
        )

        decisions, issues = ReviewerRoutingStore(self.project).scan(submission.task_id)
        self.assertEqual(issues, [])
        self.assertEqual(len(decisions), 1)
        decision = decisions[0]
        self.assertEqual(decision.mode, "automatic")
        self.assertEqual(decision.selected_reviewer, "claude-reviewer")
        self.assertEqual(decision.implementing_agent, "codex")
        self.assertEqual(decision.snapshot_commit, snapshot)
        codex = next(item for item in decision.candidate_scores if item.agent_key == "codex")
        self.assertFalse(codex.eligible)
        self.assertEqual(codex.reason, "self_review_forbidden")
        self.assertEqual(suggestion.reviewer_selection_id, decision.selection_id)
        self.assertEqual(suggestion.reviewer_context_version, 1)
        self.assertEqual(before, self.service.get_task("demo", submission.task_id).routings)
        self.assertEqual(
            self.service.get_task("demo", submission.task_id).reviews[-1].status,
            ReviewStatus.PENDING,
        )

    def test_project_preference_exclusion_tie_and_second_opinion_are_deterministic(self):
        gemini = agent_definition("gemini")
        self.agents.register_instance(gemini, AvailableAdapter("gemini", []))
        gemini_reviewer = FakeReviewer([])
        gemini_definition = review_definition("gemini-reviewer", "gemini", priority=50)
        self.reviewers.register_instance(gemini_definition, gemini_reviewer)
        policy_path = self.project.project_ai_dir / "review-routing.json"
        policy_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "preferred_reviewers": ["claude-reviewer"],
                    "excluded_reviewers": [],
                }
            ),
            encoding="utf-8",
        )
        submission, _ = self.snapshotted()
        self.cross.outputs.append(reviewer_output(summary="first"))
        gemini_reviewer.outputs.append(reviewer_output(summary="second"))
        first = self.service.run_advisory_review(
            "demo", submission.task_id, principal=self.operator, reviewer_name="auto"
        )
        second = self.service.run_advisory_review(
            "demo",
            submission.task_id,
            principal=self.operator,
            reviewer_name="auto",
            excluded_reviewers=("claude-reviewer",),
        )
        self.assertEqual(first.reviewer_selection_mode, "automatic")
        self.assertEqual(second.reviewer_selection_mode, "automatic")
        decisions, _ = ReviewerRoutingStore(self.project).scan(submission.task_id)
        self.assertEqual(
            [item.selected_reviewer for item in decisions],
            ["claude-reviewer", "gemini-reviewer"],
        )
        self.assertIsNotNone(decisions[0].policy_fingerprint)
        self.assertEqual(len(self.service.get_task("demo", submission.task_id).advisory_reviews), 2)

        request = ReviewerSelectionRequest(
            submission.task_id,
            "demo",
            "workspace_1",
            "a" * 40,
            "other-agent",
            "auto",
        )
        router = ReviewerRouter(self.reviewers, self.agents)
        selected = {router.route(request).selected_reviewer for _ in range(100)}
        self.assertEqual(selected, {"claude-reviewer"})

    def test_no_eligible_auto_review_is_advisory_failure_only(self):
        submission, _ = self.snapshotted()
        failed = self.service.run_advisory_review(
            "demo",
            submission.task_id,
            principal=self.operator,
            reviewer_name="auto",
            excluded_reviewers=("claude-reviewer",),
        )
        self.assertEqual(failed.status.value, "failed")
        self.assertEqual(failed.failure_reason, "no_eligible_reviewer")
        self.assertEqual(self.cross.calls, 0)
        self.assertEqual(self.self_reviewer.calls, 0)
        accepted = self.service.review_task(
            "demo", submission.task_id, "accepted", principal=self.operator
        )
        self.assertEqual(accepted.status, ReviewStatus.ACCEPTED)

    def test_fallback_actual_implementer_drives_separation(self):
        primary = replace(
            agent_definition("codex"),
            fallback=["claude"],
            fallback_on=["unavailable"],
        )
        fallback = agent_definition("claude")
        agents = AgentRegistry([primary, fallback], default_agent="codex")
        agents.register_instance(
            primary,
            FakeAdapter(
                "codex",
                [ExecutionResult(False, "codex", 1, error_type="unavailable")],
            ),
        )
        writer = WritingAdapter("claude")
        agents.register_instance(fallback, writer)
        codex_review = FakeReviewer([reviewer_output()])
        claude_review = FakeReviewer([])
        codex_reviewer = review_definition("codex-reviewer", "codex", priority=100)
        claude_reviewer = review_definition("claude-reviewer", "claude", priority=50)
        reviewers = ReviewerRegistry([codex_reviewer, claude_reviewer])
        reviewers.register_instance(codex_reviewer, codex_review)
        reviewers.register_instance(claude_reviewer, claude_review)
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=agents,
            workspace_mode="worktree",
            workspace_manager=self.manager,
            validation_pipeline=self.service.validation_pipeline,
            reviewer_registry=reviewers,
            event_outbox_retry_seconds=0,
        )
        submission = service.submit_task(
            "Fallback implementation", project_name="demo", agent="codex"
        )
        outcome = service.execute_task("demo", submission.task_id)
        self.assertEqual(outcome.completed_by, "claude")
        detail = service.get_task("demo", submission.task_id)
        self.assertEqual(detail.state.completed_by, "claude")
        service.snapshot_workspace(
            "demo", detail.workspaces[-1].workspace_id, principal=self.operator
        )
        service.run_advisory_review(
            "demo", submission.task_id, principal=self.operator, reviewer_name="auto"
        )
        decision = service.get_task("demo", submission.task_id).reviewer_routings[-1]
        self.assertEqual(decision.implementing_agent, "claude")
        self.assertEqual(decision.selected_reviewer, "codex-reviewer")
        self.assertEqual(codex_review.calls, 1)
        self.assertEqual(claude_review.calls, 0)

    def test_project_exclusion_blocks_explicit_and_provider_contract_is_visible(self):
        (self.project.project_ai_dir / "review-routing.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "preferred_reviewers": [],
                    "excluded_reviewers": ["claude-reviewer"],
                }
            ),
            encoding="utf-8",
        )
        submission, _ = self.snapshotted()
        with self.assertRaisesRegex(InvalidReviewTransition, "reviewer_excluded"):
            self.service.run_advisory_review(
                "demo",
                submission.task_id,
                principal=self.operator,
                reviewer_name="claude-reviewer",
            )
        decisions, _ = ReviewerRoutingStore(self.project).scan(submission.task_id)
        self.assertEqual(decisions[-1].reason, "reviewer_excluded")

        unverified = ReviewerRegistry(
            [
                ReviewerDefinition(
                    "missing-provider",
                    "claude",
                    "virtuoso.reviewers.cli:ConfiguredCliAdvisoryReviewer",
                    True,
                    "definitely-not-a-real-reviewer-command",
                    ("{prompt}",),
                    1,
                    "1",
                )
            ]
        )
        self.assertEqual(
            unverified.provider_status("missing-provider"),
            (False, "reviewer_executable_unavailable"),
        )

    def test_looks_good_is_advisory_even_at_full_confidence(self):
        submission, snapshot = self.snapshotted()
        self.cross.outputs.append(reviewer_output(confidence=1.0))
        suggestion = self.service.run_advisory_review(
            "demo", submission.task_id, principal=self.operator
        )
        detail = self.service.get_task("demo", submission.task_id)
        self.assertEqual(suggestion.snapshot_commit, snapshot)
        self.assertEqual(detail.reviews[-1].status, ReviewStatus.PENDING)
        self.assertEqual(detail.state.status, TaskStatus.SUCCEEDED)
        self.assertEqual(detail.publishes, [])
        records, _ = AdvisoryReviewStore(self.project).scan(submission.task_id)
        self.assertEqual([item.suggestion_id for item in records], [suggestion.suggestion_id])

    def test_needs_changes_and_high_risk_never_mutate_human_review(self):
        submission, _ = self.snapshotted()
        self.cross.outputs.extend(
            [
                reviewer_output("needs_changes", findings=(finding(),)),
                reviewer_output("high_risk", findings=(finding(severity="critical"),)),
            ]
        )
        first = self.service.run_advisory_review(
            "demo", submission.task_id, principal=self.operator
        )
        second = self.service.run_advisory_review(
            "demo", submission.task_id, principal=self.operator
        )
        detail = self.service.get_task("demo", submission.task_id)
        self.assertEqual(detail.reviews[-1].status, ReviewStatus.PENDING)
        self.assertEqual(len(detail.advisory_reviews), 2)
        self.assertNotEqual(first.suggestion_id, second.suggestion_id)

    def test_snapshot_self_review_and_cross_agent_preconditions(self):
        submission, detail = self.execute()
        with self.assertRaisesRegex(InvalidReviewTransition, "Snapshot"):
            self.service.run_advisory_review(
                "demo", submission.task_id, principal=self.operator
            )
        workspace = detail.workspaces[-1]
        self.service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.operator
        )
        with self.assertRaisesRegex(InvalidReviewTransition, "self_review_forbidden"):
            self.service.run_advisory_review(
                "demo",
                submission.task_id,
                principal=self.operator,
                reviewer_name="codex-reviewer",
            )
        self.assertEqual(self.self_reviewer.calls, 0)
        self.cross.outputs.append(reviewer_output())
        self.service.run_advisory_review(
            "demo",
            submission.task_id,
            principal=self.operator,
            reviewer_name="claude-reviewer",
        )
        self.assertEqual(self.cross.calls, 1)

    def test_failure_is_durable_and_human_review_remains_available(self):
        submission, _ = self.snapshotted()
        self.cross.outputs.append(AdvisoryReviewExecutionError("timeout"))
        failed = self.service.run_advisory_review(
            "demo", submission.task_id, principal=self.operator
        )
        self.assertEqual(failed.status.value, "failed")
        accepted = self.service.review_task(
            "demo", submission.task_id, "accepted", principal=self.operator
        )
        self.assertEqual(accepted.status, ReviewStatus.ACCEPTED)

    def test_human_decision_is_authoritative_and_links_fresh_evidence(self):
        first, _ = self.snapshotted()
        self.cross.outputs.append(
            reviewer_output("needs_changes", findings=(finding(),))
        )
        needs_changes = self.service.run_advisory_review(
            "demo", first.task_id, principal=self.operator
        )
        accepted = self.service.review_task(
            "demo",
            first.task_id,
            "accepted",
            principal=self.operator,
            advisory_suggestion_id=needs_changes.suggestion_id,
        )
        self.assertEqual(accepted.status, ReviewStatus.ACCEPTED)
        self.assertEqual(accepted.advisory_suggestion_id, needs_changes.suggestion_id)
        self.assertEqual(self.service.get_task("demo", first.task_id).publishes, [])

        second, _ = self.snapshotted()
        self.cross.outputs.append(reviewer_output("looks_good"))
        looks_good = self.service.run_advisory_review(
            "demo", second.task_id, principal=self.operator
        )
        rework = self.service.review_task(
            "demo",
            second.task_id,
            "rework_requested",
            principal=self.operator,
            reason="Human operator requests a different approach",
            advisory_suggestion_id=looks_good.suggestion_id,
        )
        self.assertEqual(rework.status, ReviewStatus.REWORK_REQUESTED)
        detail = self.service.get_task("demo", second.task_id).to_dict()
        self.assertEqual(detail["status"], "queued")
        self.assertEqual(detail["advisory_reviews"][-1]["effective_status"], "stale")

        outcome = self.service.execute_task("demo", second.task_id)
        self.assertTrue(outcome.success)
        regenerated = self.service.get_task("demo", second.task_id)
        self.assertEqual(len(regenerated.workspaces), 2)
        self.assertNotEqual(
            regenerated.workspaces[0].workspace_id,
            regenerated.workspaces[1].workspace_id,
        )
        self.assertEqual(len(regenerated.advisory_reviews), 1)
        newest_workspace = max(
            regenerated.workspaces, key=lambda item: (item.attempt, item.created_at)
        )
        self.service.snapshot_workspace(
            "demo", newest_workspace.workspace_id, principal=self.operator
        )
        refreshed = self.service.get_task("demo", second.task_id)
        self.assertIsNotNone(
            max(
                refreshed.workspaces,
                key=lambda item: (item.attempt, item.created_at),
            ).snapshot_commit
        )
        with self.assertRaisesRegex(InvalidReviewTransition, "advisory_review_stale"):
            self.service.review_task(
                "demo",
                second.task_id,
                "accepted",
                principal=self.operator,
                advisory_suggestion_id=looks_good.suggestion_id,
            )

    def shared_mode_service(self):
        # Same projects root, restarted without a workspace manager (the
        # default VIRTUOSO_WORKSPACE_MODE=shared). Workspaces created by the
        # earlier worktree run stay on disk.
        return CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=self.agents,
            reviewer_registry=self.reviewers,
            event_outbox_retry_seconds=0,
        )

    def test_shared_mode_accept_fails_closed_without_workspace_manager(self):
        submission, _ = self.snapshotted()
        shared = self.shared_mode_service()
        with self.assertRaisesRegex(
            InvalidReviewTransition, "Review requires worktree mode"
        ):
            shared.review_task(
                "demo", submission.task_id, "accepted", principal=self.operator
            )
        review = shared.get_task("demo", submission.task_id).reviews[-1]
        self.assertEqual(review.status, ReviewStatus.PENDING)

    def test_shared_mode_advisory_decision_fails_closed_without_workspace_manager(self):
        submission, _ = self.snapshotted()
        self.cross.outputs.append(reviewer_output("looks_good"))
        advisory = self.service.run_advisory_review(
            "demo", submission.task_id, principal=self.operator
        )
        shared = self.shared_mode_service()
        with self.assertRaisesRegex(
            InvalidReviewTransition, "Review requires worktree mode"
        ):
            shared.review_task(
                "demo",
                submission.task_id,
                "rework_requested",
                principal=self.operator,
                reason="Needs another approach",
                advisory_suggestion_id=advisory.suggestion_id,
            )

    def test_shared_mode_reject_without_advisory_is_unchanged(self):
        submission, _ = self.snapshotted()
        rejected = self.shared_mode_service().review_task(
            "demo",
            submission.task_id,
            "rejected",
            principal=self.operator,
            reason="Not needed",
        )
        self.assertEqual(rejected.status, ReviewStatus.REJECTED)

    def test_context_redaction_and_reviewer_output_limit(self):
        definition = review_definition("cli", "claude")
        definition = ReviewerDefinition(
            **{
                **definition.__dict__,
                "executable": sys.executable,
                "arguments": (
                    "-c",
                    "import sys,time; sys.stdout.write('x'*200000); sys.stdout.flush(); time.sleep(2)",
                    "{prompt}",
                ),
                "max_findings": 1,
                "max_summary_chars": 200,
                "max_finding_chars": 200,
            }
        )
        adapter = ConfiguredCliAdvisoryReviewer(definition)
        context = AdvisoryReviewContext(
            "task_1",
            "demo",
            "workspace_1",
            "a" * 40,
            "b" * 40,
            "codex",
            "API_KEY=alpha TOKEN=beta PASSWORD=gamma",
            "+ API_KEY=patchsecret",
            ("file.py",),
            {"status": "passed", "TOKEN": "validation-secret"},
            "PASSWORD=convention-secret",
            "sha256:" + "c" * 64,
        )
        prompt = adapter.build_prompt(context)
        for secret in ("alpha", "beta", "gamma", "patchsecret", "validation-secret", "convention-secret"):
            self.assertNotIn(secret, prompt)
        self.assertIn("[REDACTED]", prompt)
        with self.assertRaisesRegex(AdvisoryReviewExecutionError, "output_limit"):
            adapter.review(context)

    def test_agent_cannot_decide_and_advisory_never_changes_routing(self):
        submission, _ = self.snapshotted()
        before = self.service.get_task("demo", submission.task_id).to_dict()
        self.cross.outputs.append(reviewer_output("high_risk", findings=(finding(),)))
        self.service.run_advisory_review(
            "demo", submission.task_id, principal=self.operator
        )
        after = self.service.get_task("demo", submission.task_id).to_dict()
        self.assertEqual(before["routings"], after["routings"])
        self.assertEqual(before["required_capabilities"], after["required_capabilities"])
        agent = Principal(
            "agent:claude",
            PrincipalType.AGENT,
            "Claude reviewer",
            PrincipalSource.AGENT,
            True,
        )
        with self.assertRaises(AuthorizationDenied):
            self.service.review_task(
                "demo", submission.task_id, "accepted", principal=agent
            )
        with self.assertRaises(AuthorizationDenied):
            self.service.run_advisory_review(
                "demo", submission.task_id, principal=agent
            )

    def test_web_evidence_is_escaped_and_telegram_is_read_only(self):
        submission, _ = self.snapshotted()
        self.cross.outputs.append(
            reviewer_output(
                "needs_changes",
                findings=(finding(title="<script>x</script>", message="<b>risk</b>"),),
                summary="<img src=x onerror=alert(1)>",
            )
        )
        suggestion = self.service.run_advisory_review(
            "demo", submission.task_id, principal=self.operator
        )
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "unused-agents.json",
            plugin_root=self.root / "plugins",
        )
        app = create_app(settings=settings, service=self.service)
        dashboard = self.endpoint(app, "/")()
        self.assertIn("AI Review Suggestions", dashboard)
        self.assertIn("&lt;script&gt;x&lt;/script&gt;", dashboard)
        self.assertNotIn("<script>x</script>", dashboard)
        detail = self.endpoint(app, "/tasks/{project}/{task_id}")(
            "demo", submission.task_id
        )
        self.assertEqual(
            detail["advisory_reviews"][-1]["suggestion_id"], suggestion.suggestion_id
        )
        telegram = _format_task(detail)
        self.assertIn("AI review: generated · needs_changes", telegram)

    def test_advisory_json_gate_run_and_redacted_evidence(self):
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "unused-agents.json",
            plugin_root=self.root / "plugins",
        )
        app = create_app(settings=settings, service=self.service)
        state = self.endpoint(app, "/tasks/{project}/{task_id}/advisory-reviews.json")
        run = self.endpoint(app, "/tasks/{project}/{task_id}/advisory-reviews", "POST")

        submission, _ = self.execute()
        view = state("demo", submission.task_id)
        self.assertFalse(view["can_run"])
        self.assertEqual(view["blocked_reason"], "snapshot_required")
        self.assertEqual(view["suggestions"], [])

        submission, _ = self.snapshotted()
        view = state("demo", submission.task_id)
        self.assertTrue(view["can_run"])
        self.assertIsNone(view["blocked_reason"])
        self.assertEqual(view["reviewers"], list(self.reviewers.keys()))

        secret = "ghp_" + "A" * 36
        self.cross.outputs.append(
            reviewer_output(
                "needs_changes",
                findings=(finding(message=f"leaked {secret}"),),
                summary=f"Token {secret} in config",
            )
        )
        result = run(
            "demo", submission.task_id,
            reviewer_name="claude-reviewer", excluded_reviewers="",
        )
        view = state("demo", submission.task_id)
        self.assertEqual(view["suggestion_count"], 1)
        item = view["suggestions"][-1]
        self.assertEqual(item["suggestion_id"], result["suggestion_id"])
        self.assertEqual(item["reviewer"], result["reviewer"])
        self.assertEqual(item["verdict"], "needs_changes")
        self.assertTrue(item["fresh"])
        self.assertEqual(item["finding_count"], 1)
        self.assertEqual(item["findings"][0]["line_start"], 1)
        self.assertNotIn(secret, json.dumps(view))

        with self.assertRaises(HTTPException) as missing:
            state("demo", "task_missing")
        self.assertEqual(missing.exception.status_code, 404)

    def test_orphan_decision_and_missing_review_link_are_visible_issues(self):
        submission = self.service.submit_task("queued", project_name="demo", agent="codex")
        TaskStore(self.project).get_task(submission.task_id)
        context = AnalyzerContext(
            submission.task_id,
            "demo",
            "queued",
            {},
            tuple(AgentTaskCapability),
            TaskStore(self.project).source_fingerprint(submission.task_id),
        )
        suggestion = parse_structured_suggestion(
            json.dumps(
                {
                    "schema_version": 1,
                    "required_capabilities": [],
                    "preferred_capabilities": [],
                    "task_kind": TaskKind.UNKNOWN.value,
                    "confidence": 0.5,
                    "reason": "No additional requirements suggested.",
                }
            ),
            context,
            analyzer="fake",
            analyzer_version="1",
        )
        store = SuggestionStore(self.project)
        store.create(suggestion)
        store.decide(
            RequirementSuggestionDecision(
                1,
                "decision_orphan",
                suggestion.suggestion_id,
                submission.task_id,
                "demo",
                SuggestionStatus.ACCEPTED,
                (),
                (),
                self.operator.principal_id,
                suggestion.created_at,
            )
        )
        self.service.get_task("demo", submission.task_id)
        reviewed, detail = self.execute("Create a review link crash window")
        review = detail.reviews[-1]
        review_path = (
            self.project.tasks_dir
            / reviewed.task_id
            / "reviews"
            / f"{review.review_id}.json"
        )
        payload = json.loads(review_path.read_text(encoding="utf-8"))
        payload["advisory_suggestion_id"] = "review_suggestion_missing"
        review_path.write_text(json.dumps(payload), encoding="utf-8")
        self.service.get_task("demo", reviewed.task_id)
        issues = self.service.list_issues()
        self.assertTrue(
            any(item["record_type"] == "advisory_orphan_decision" for item in issues)
        )
        self.assertTrue(
            any(item["record_type"] == "advisory_review_link" for item in issues)
        )


if __name__ == "__main__":
    unittest.main()
