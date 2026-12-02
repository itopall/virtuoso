import inspect
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from virtuoso.core.authorization import (
    AuthorizationService, Capability, Principal,
    PrincipalGrant, PrincipalSource, PrincipalType, StaticAuthorizationPolicy,
    development_authorization,
)
from virtuoso.core.events import EventDispatcher
from virtuoso.core.models import PublishRecord, PublishStatus
from virtuoso.core.planning import Goal, GoalStatus, PlanPublishRecord, PlanPublishStatus
from virtuoso.core.remote_delivery import (
    ProviderPullRequestResult, PullRequestRecord, RemoteCheck, RemotePreflight,
    RemotePullRequest, RemotePullRequestState, RemotePushResult, checks_from_dicts,
    redact_remote_url,
)
from virtuoso.core.remote_delivery_service import (
    REMOTE_DELIVERY_EVENTS, RemoteDeliveryError, RemoteDeliveryService,
)
from virtuoso.gateways.web import _remote_delivery_page
from virtuoso.remote.base import PullRequestProvider
from virtuoso.remote.git import GitRemoteDeliveryProvider, github_repository_identity
from virtuoso.storage.operation_journal import FilesystemOperationJournal
from virtuoso.storage.operation_journal import FilesystemOperation
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.publish_store import PublishStore
from virtuoso.storage.remote_delivery_store import RemoteDeliveryStore
from virtuoso.storage.runtime import RuntimeStore


def git(cwd, *arguments):
    result = subprocess.run(
        ["git", *arguments], cwd=cwd, text=True, capture_output=True, check=False
    )
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout.strip()


class FakeGitProvider:
    def __init__(self, *, source, target=None, branch=None, repository="github.com/acme/demo"):
        self.source = source
        self.target = target or source
        self.branch = branch
        self.repository = repository
        self.push_calls = []
        self.inspect_calls = 0

    def discover_remotes(self, repository):
        return ({"name": "origin", "redacted_url": "https://github.com/acme/demo.git",
                 "repository_identity": self.repository},)

    def inspect(self, repository, remote_name, remote_branch, target_branch,
                source_commit, local_target_head):
        self.inspect_calls += 1
        state = "missing" if self.branch is None else "same" if self.branch == source_commit else "collision"
        return RemotePreflight(
            state != "collision", remote_name, "https://github.com/acme/demo.git",
            self.repository, "available", self.target, self.branch,
            "synchronized" if self.target == local_target_head else "remote_target_behind",
            state, "remote_branch_collision" if state == "collision" else None, 1,
        )

    def push_branch(self, repository, remote_name, remote_branch, source_commit):
        self.push_calls.append((remote_name, remote_branch, source_commit))
        self.branch = source_commit
        return RemotePushResult(True, source_commit, False, duration_ms=2)


class FakePullRequestProvider(PullRequestProvider):
    name = "fake-github"

    def __init__(self):
        self.items = []
        self.create_calls = 0
        self.available = True

    def verify_contract(self, host):
        return ProviderPullRequestResult(
            self.available,
            reason=None if self.available else "github_provider_unavailable",
            credential_state="available" if self.available else "unavailable",
        )

    def find_pull_requests(self, repository, source_branch, target_branch):
        return ProviderPullRequestResult(
            True, tuple(item for item in self.items
                        if item.source_branch == source_branch and item.target_branch == target_branch),
            credential_state="available",
        )

    def create_pull_request(self, repository, source_branch, target_branch, title, body):
        self.create_calls += 1
        item = RemotePullRequest(
            7, "https://github.com/acme/demo/pull/7", RemotePullRequestState.OPEN,
            source_branch, target_branch, "pending", "unknown", "unknown",
        )
        self.items.append(item)
        return ProviderPullRequestResult(True, (item,), credential_state="available")

    def get_pull_request_status(self, repository, number):
        return ProviderPullRequestResult(True, tuple(item for item in self.items if item.number == number), credential_state="available")


class RemoteDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        self.commit = "a" * 40
        self.operator = Principal.local_operator()
        self.git = FakeGitProvider(source=self.commit)
        self.pr = FakePullRequestProvider()
        self.service = self.make_service(self.git, self.pr)
        self.publish = self.task_publish(status=PublishStatus.PUBLISHED)

    def tearDown(self):
        self.temporary.cleanup()

    def dispatcher(self, project):
        dispatcher = EventDispatcher()
        for name in REMOTE_DELIVERY_EVENTS:
            dispatcher.subscribe(name, lambda event: None, name="audit-jsonl")
        return dispatcher

    def make_service(self, git_provider, pr_provider, *, enabled=True,
                     github=True, authorization=None):
        return RemoteDeliveryService(
            projects_root=self.projects,
            authorization=authorization or development_authorization(),
            git_provider=git_provider, pr_provider=pr_provider,
            dispatcher_factory=self.dispatcher,
            runtime=RuntimeStore(self.projects), enabled=enabled,
            github_pr_enabled=github, allowed_remotes=("origin",),
            default_remote="origin",
        )

    def task_publish(self, *, status):
        record = PublishRecord(
            1, "publish_task", "task_1", "workspace_1", "review_1",
            "b" * 40, "task/source", "main", "c" * 40, status,
            "2026-01-01T00:00:00+00:00", merge_commit=self.commit,
            integration_validation_id="validation_1",
            target_head_after=self.commit, published_at="2026-01-01T00:01:00+00:00",
        )
        PublishStore(self.project).create(record)
        return record

    def proposal(self):
        return self.service.create_delivery(
            "demo", "task_publish", self.publish.publish_id, self.operator
        )

    def pushed(self):
        proposal = self.proposal()
        ready = self.service.preflight_delivery("demo", proposal.delivery_id, self.operator)
        return self.service.push("demo", ready.delivery_id, self.operator)

    def test_proposal_requires_published_source_and_does_not_push(self):
        unpublished = replace(self.publish, publish_id="publish_unpublished", status=PublishStatus.READY)
        PublishStore(self.project).create(unpublished)
        with self.assertRaisesRegex(RemoteDeliveryError, "published_task_source_required"):
            self.service.create_delivery("demo", "task_publish", unpublished.publish_id, self.operator)
        proposal = self.proposal()
        self.assertEqual(proposal.source_commit, self.commit)
        self.assertEqual(proposal.status.value, "proposed")
        self.assertEqual(self.git.push_calls, [])

    def test_disabled_feature_allowlist_and_ref_validation_fail_closed(self):
        disabled = self.make_service(self.git, self.pr, enabled=False)
        with self.assertRaisesRegex(RemoteDeliveryError, "disabled"):
            disabled.create_delivery("demo", "task_publish", self.publish.publish_id, self.operator)
        with self.assertRaisesRegex(RemoteDeliveryError, "not_allowed"):
            self.service.create_delivery("demo", "task_publish", self.publish.publish_id,
                                         self.operator, remote_name="upstream")
        for branch in ("main", "HEAD", "refs/heads/x", "virtuoso/../main", "virtuoso/a b"):
            with self.assertRaises(ValueError, msg=branch):
                self.service.create_delivery("demo", "task_publish", self.publish.publish_id,
                                             self.operator, remote_branch=branch)

    def test_preflight_collision_and_target_staleness_do_not_mutate_remote(self):
        proposal = self.proposal()
        self.git.branch = "d" * 40
        failed = self.service.preflight_delivery("demo", proposal.delivery_id, self.operator)
        self.assertEqual(failed.failure_reason, "remote_branch_collision")
        self.assertEqual(self.git.push_calls, [])
        self.git.branch = None
        ready = self.service.preflight_delivery("demo", proposal.delivery_id, self.operator)
        self.git.target = "e" * 40
        stale = self.service.push("demo", ready.delivery_id, self.operator)
        self.assertEqual(stale.failure_reason, "remote_state_stale")
        self.assertEqual(self.git.push_calls, [])

    def test_push_is_exact_explicit_idempotent_and_journaled(self):
        pushed = self.pushed()
        self.assertEqual(self.git.push_calls, [("origin", pushed.remote_branch, self.commit)])
        again = self.service.push("demo", pushed.delivery_id, self.operator)
        self.assertEqual(again.status.value, "pushed")
        self.assertEqual(len(self.git.push_calls), 1)
        operations, issues = FilesystemOperationJournal(self.project).scan()
        self.assertFalse(issues)
        self.assertEqual(operations[0].status, "committed")
        self.assertEqual(operations[0].intent["source_commit"], self.commit)

    def test_push_crash_reconciliation_observes_without_second_push(self):
        proposal = self.proposal()
        ready = self.service.preflight_delivery("demo", proposal.delivery_id, self.operator)
        store = RemoteDeliveryStore(self.project)
        store.update_delivery(replace(
            ready, status=ready.status.AUTHORIZED,
            authorized_by=self.operator.principal_id,
            authorized_at="2026-01-01T00:02:00+00:00",
        ))
        self.git.branch = self.commit
        from virtuoso.core.remote_delivery import stable_remote_id
        operation_id = stable_remote_id("operation_", {
            "type": "remote_delivery_push", "delivery": ready.delivery_id,
            "commit": ready.source_commit,
        })
        FilesystemOperationJournal(self.project).start(FilesystemOperation(
            1, operation_id, "remote_delivery_push", ready.delivery_id,
            {"delivery_id": ready.delivery_id, "source_commit": ready.source_commit},
            "2026-01-01T00:02:00+00:00",
        ))
        # Reconciliation proves the remote state; it never calls push_branch.
        result = self.service.reconcile("demo", self.operator)
        self.assertIn(ready.delivery_id, result["reconciled"])
        self.assertEqual(self.git.push_calls, [])

    def test_agent_push_is_hard_denied_even_if_granted(self):
        agent = Principal("agent:evil", PrincipalType.AGENT, "Agent", PrincipalSource.AGENT, True)
        policy = StaticAuthorizationPolicy(
            schema_version=1,
            roles={"bad": frozenset({Capability.REMOTE_READ, Capability.REMOTE_DELIVERY_PUSH})},
            grants={agent.principal_id: PrincipalGrant(agent, ("bad",), frozenset({"*"}))},
            policy_id="test",
        )
        service = self.make_service(self.git, self.pr, authorization=AuthorizationService(policy))
        with self.assertRaises(RemoteDeliveryError):
            service.push("demo", "delivery_missing", agent)
        decision = service.authorization.authorize(agent, Capability.REMOTE_DELIVERY_PUSH, "demo")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "agent_capability_forbidden")

    def test_plan_publish_source_preserves_integration_provenance(self):
        plans = PlanStore(self.project)
        plans.create_goal(Goal(1, "goal_1", "demo", "Goal", "Plan", self.operator.principal_id,
                               "2026-01-01T00:00:00+00:00", GoalStatus.COMPLETED))
        plans.create_publish(PlanPublishRecord(
            1, "plan_publish_1", "goal_1", "plan_version_1", "integration_1",
            "demo", "f" * 40, "main", PlanPublishStatus.PUBLISHED,
            "2026-01-01T00:00:00+00:00", merge_commit=self.commit,
            target_head_after=self.commit, published_at="2026-01-01T00:01:00+00:00",
        ))
        delivery = self.service.create_delivery(
            "demo", "plan_publish", "plan_publish_1", self.operator
        )
        self.assertEqual(delivery.source_commit, self.commit)
        self.assertEqual(delivery.source_provenance["goal_id"], "goal_1")
        self.assertEqual(delivery.source_provenance["integration_id"], "integration_1")

    def test_pr_proposal_creation_idempotence_and_merged_observation(self):
        delivery = self.pushed()
        proposal = self.service.propose_pull_request("demo", delivery.delivery_id, self.operator)
        self.assertEqual(self.pr.create_calls, 0)
        ready = self.service.preflight_pull_request("demo", proposal.pr_record_id, self.operator)
        created = self.service.create_pull_request("demo", ready.pr_record_id, self.operator)
        self.assertEqual(created.remote_pr_number, 7)
        self.assertEqual(self.pr.create_calls, 1)
        again = self.service.create_pull_request("demo", ready.pr_record_id, self.operator)
        self.assertEqual(again.remote_pr_number, 7)
        self.assertEqual(self.pr.create_calls, 1)
        self.pr.items[0] = replace(self.pr.items[0], state=RemotePullRequestState.MERGED)
        observed = self.service.refresh_pull_request("demo", created.pr_record_id, self.operator)
        self.assertEqual(observed.remote_state, RemotePullRequestState.MERGED)
        self.assertFalse(hasattr(PullRequestProvider, "merge_pull_request"))
        self.assertNotIn("merge", inspect.getsource(RemoteDeliveryService.create_pull_request).lower())

    def test_refresh_stores_single_checks_and_round_trips(self):
        delivery = self.pushed()
        proposal = self.service.propose_pull_request("demo", delivery.delivery_id, self.operator)
        ready = self.service.preflight_pull_request("demo", proposal.pr_record_id, self.operator)
        created = self.service.create_pull_request("demo", ready.pr_record_id, self.operator)
        self.assertEqual(created.checks, ())
        checks = (
            RemoteCheck("unit", "failure", "failure", "CI", "https://github.com/acme/demo/actions/runs/1"),
            RemoteCheck("lint", "success", "success"),
        )
        self.pr.items[0] = replace(self.pr.items[0], checks_state="failure", checks=checks)
        observed = self.service.refresh_pull_request("demo", created.pr_record_id, self.operator)
        self.assertEqual(observed.checks, checks)
        stored = RemoteDeliveryStore(self.project).get_pr(created.pr_record_id)
        self.assertEqual(stored.checks, checks)
        self.assertEqual(stored.to_dict()["checks"][1], {
            "name": "lint", "outcome": "success", "state": "success", "workflow": "", "url": None,
        })
        records = self.service.records("demo", self.operator)
        self.assertEqual(records["pull_requests"][0]["checks"][0]["name"], "unit")

    def test_pr_record_without_checks_loads_and_invalid_checks_fail(self):
        delivery = self.pushed()
        proposal = self.service.propose_pull_request("demo", delivery.delivery_id, self.operator)
        legacy = proposal.to_dict()
        legacy.pop("checks")
        self.assertEqual(PullRequestRecord.from_dict(legacy).checks, ())
        self.assertEqual(checks_from_dicts(None), ())
        for bad in (
            "x", [{"name": "a"}], [{"name": "a", "outcome": "weird"}],
            [{"name": "a", "outcome": "success", "state": "BAD STATE"}],
            [{"name": "a" * 500, "outcome": "success"}], ["not-a-dict"],
            [{"name": "a", "outcome": "success", "url": 5}],
            [{"name": "a", "outcome": "success"}] * 51,
        ):
            with self.assertRaises(ValueError, msg=repr(bad)[:60]):
                checks_from_dicts(bad)

    def test_pr_crash_reconciliation_binds_exact_existing_pr(self):
        delivery = self.pushed()
        proposal = self.service.propose_pull_request("demo", delivery.delivery_id, self.operator)
        ready = self.service.preflight_pull_request("demo", proposal.pr_record_id, self.operator)
        store = RemoteDeliveryStore(self.project)
        store.update_pr(replace(ready, status=ready.status.AUTHORIZED,
                                authorized_by=self.operator.principal_id,
                                authorized_at="2026-01-01T00:03:00+00:00"))
        from virtuoso.core.remote_delivery import stable_remote_id
        operation_id = stable_remote_id("operation_", {
            "type": "remote_pr_create", "pr": ready.pr_record_id,
            "source": ready.source_branch, "target": ready.target_branch,
        })
        FilesystemOperationJournal(self.project).start(FilesystemOperation(
            1, operation_id, "remote_pr_create", ready.pr_record_id,
            {"expected_source_commit": ready.expected_source_commit},
            "2026-01-01T00:03:00+00:00",
        ))
        self.pr.create_pull_request(ready.repository, ready.source_branch,
                                    ready.target_branch, ready.title, ready.body_summary)
        before = self.pr.create_calls
        result = self.service.reconcile("demo", self.operator)
        self.assertIn(ready.pr_record_id, result["reconciled"])
        self.assertEqual(self.pr.create_calls, before)
        self.assertEqual(store.get_pr(ready.pr_record_id).remote_pr_number, 7)

    def test_pr_target_change_after_preflight_is_stale(self):
        delivery = self.pushed()
        proposal = self.service.propose_pull_request(
            "demo", delivery.delivery_id, self.operator
        )
        ready = self.service.preflight_pull_request(
            "demo", proposal.pr_record_id, self.operator
        )
        self.git.target = "8" * 40
        failed = self.service.create_pull_request(
            "demo", ready.pr_record_id, self.operator
        )
        self.assertEqual(failed.failure_reason, "remote_state_stale")
        self.assertEqual(self.pr.create_calls, 0)

    def pr_base_delivery(self, remote_branch, target_branch):
        proposal = self.service.create_delivery(
            "demo", "task_publish", self.publish.publish_id, self.operator,
            remote_branch=remote_branch, target_branch=target_branch,
        )
        ready = self.service.preflight_delivery("demo", proposal.delivery_id, self.operator)
        return self.service.push("demo", ready.delivery_id, self.operator)

    def test_pull_request_base_is_never_a_push_destination(self):
        # 25F.3C: refused before the provider is called.
        result = self.pr_base_delivery("virtuoso/base", "virtuoso/base")
        self.assertEqual(result.failure_reason, "remote_branch_protected")
        self.assertEqual(self.git.push_calls, [])

    def test_pull_request_base_compared_case_insensitively(self):
        result = self.pr_base_delivery("virtuoso/Base", "virtuoso/base")
        self.assertEqual(result.failure_reason, "remote_branch_protected")
        self.assertEqual(self.git.push_calls, [])

    def test_other_dedicated_branch_with_dedicated_base_is_pushed(self):
        result = self.pr_base_delivery("virtuoso/feature", "virtuoso/base")
        self.assertEqual(result.status.value, "pushed")
        self.assertEqual(len(self.git.push_calls), 1)

    def test_git_provider_has_no_force_or_target_push_path(self):
        source = inspect.getsource(GitRemoteDeliveryProvider.push_branch)
        self.assertNotIn("--force", source)
        self.assertNotIn("--force-with-lease", source)
        self.assertIn("source_commit", source)
        self.assertIn("refs/heads/{remote_branch}", source)
        self.assertNotIn("target_branch", source)

    def test_remote_url_redaction_identity_and_unsafe_pr_url(self):
        self.assertEqual(
            redact_remote_url("https://token:secret@github.com/acme/demo.git?x=secret"),
            "https://github.com/acme/demo.git",
        )
        self.assertEqual(
            github_repository_identity("https://github.com/acme/demo.git"),
            github_repository_identity("git@github.com:acme/demo.git"),
        )
        delivery = self.pushed()
        proposal = self.service.propose_pull_request("demo", delivery.delivery_id, self.operator)
        ready = self.service.preflight_pull_request("demo", proposal.pr_record_id, self.operator)
        self.pr.items.append(RemotePullRequest(
            8, "javascript:alert(1)", RemotePullRequestState.OPEN,
            ready.source_branch, ready.target_branch,
        ))
        # A provider URL with an unsafe scheme is never persisted or rendered.
        failed = self.service.create_pull_request("demo", ready.pr_record_id, self.operator)
        self.assertEqual(failed.failure_reason, "remote_pr_url_unsafe")
        self.assertIsNone(failed.remote_pr_url)

    def test_offline_provider_is_local_failure_only(self):
        proposal = self.proposal()
        self.git.repository = None
        self.git.branch = None
        # Local records remain readable even if PR identity/provider is unavailable.
        self.assertEqual(self.service.records("demo", self.operator)["deliveries"][0]["delivery_id"], proposal.delivery_id)
        self.pr.available = False
        self.git.branch = self.commit
        pushed = self.service.preflight_delivery("demo", proposal.delivery_id, self.operator)
        pushed = self.service.push("demo", pushed.delivery_id, self.operator)
        pr = self.service.propose_pull_request("demo", pushed.delivery_id, self.operator)
        unavailable = self.service.preflight_pull_request(
            "demo", pr.pr_record_id, self.operator
        )
        self.assertEqual(unavailable.failure_reason, "github_provider_unavailable")

    def test_web_page_escapes_remote_fields_and_has_confirmation_only_actions(self):
        self.proposal()
        payload = self.service.records("demo", self.operator)
        payload["deliveries"][0]["failure_reason"] = '<script>alert("x")</script>'
        page = _remote_delivery_page("demo", payload, frozenset(
            item.value for item in Capability
        ))
        self.assertNotIn('<script>alert("x")</script>', page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("Create proposal only", page)
        self.assertNotIn("merge_pull_request", page)

    def test_task_remote_delivery_smoke_real_bare_repository(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            projects = root / "projects"
            project = ProjectStore.from_name(projects, "real")
            (project.project_path / ".gitignore").write_text(".ai/\n", encoding="utf-8")
            (project.project_path / "feature.txt").write_text("accepted\n", encoding="utf-8")
            git(project.project_path, "init", "-b", "trunk")
            git(project.project_path, "config", "user.name", "Virtuoso Test")
            git(project.project_path, "config", "user.email", "test@example.invalid")
            git(project.project_path, "add", ".gitignore", "feature.txt")
            git(project.project_path, "commit", "-m", "published")
            commit = git(project.project_path, "rev-parse", "HEAD")
            bare = root / "remote.git"
            git(root, "clone", "--bare", str(project.project_path), str(bare))
            git(project.project_path, "remote", "add", "origin", str(bare))
            PublishStore(project).create(PublishRecord(
                1, "publish_real", "task_real", "workspace_real", "review_real",
                commit, "task/source", "trunk", commit, PublishStatus.PUBLISHED,
                "2026-01-01T00:00:00+00:00", merge_commit=commit,
                target_head_after=commit, published_at="2026-01-01T00:01:00+00:00",
            ))
            class GitWithIdentity(GitRemoteDeliveryProvider):
                def discover_remotes(self, repository):
                    return tuple({**item, "repository_identity": "github.com/acme/demo"}
                                 for item in super().discover_remotes(repository))
            service = RemoteDeliveryService(
                projects_root=projects, authorization=development_authorization(),
                git_provider=GitWithIdentity(protocols=("file",)),
                pr_provider=FakePullRequestProvider(),
                dispatcher_factory=self.dispatcher, runtime=RuntimeStore(projects),
                enabled=True, github_pr_enabled=True, allowed_remotes=("origin",),
                default_remote="origin",
            )
            delivery = service.create_delivery("real", "task_publish", "publish_real", self.operator)
            self.assertEqual(git(bare, "show-ref", "--heads"), f"{commit} refs/heads/trunk")
            ready = service.preflight_delivery("real", delivery.delivery_id, self.operator)
            pushed = service.push("real", ready.delivery_id, self.operator)
            self.assertEqual(git(bare, "rev-parse", pushed.remote_branch), commit)
            self.assertEqual(git(bare, "rev-parse", "trunk"), commit)
            pr = service.propose_pull_request("real", pushed.delivery_id, self.operator)
            self.assertEqual(pr.status.value, "proposed")
            self.assertEqual(service.pr_provider.create_calls, 0)

    def test_plan_remote_delivery_smoke(self):
        self.test_plan_publish_source_preserves_integration_provenance()
        delivery = next(item for item in RemoteDeliveryStore(self.project).deliveries()[0]
                        if item.subject_type.value == "plan_publish")
        ready = self.service.preflight_delivery("demo", delivery.delivery_id, self.operator)
        pushed = self.service.push("demo", ready.delivery_id, self.operator)
        pr = self.service.propose_pull_request("demo", pushed.delivery_id, self.operator)
        self.assertEqual(pr.delivery_id, pushed.delivery_id)
        self.assertEqual(self.pr.create_calls, 0)

    def test_collision_negative_smoke(self):
        proposal = self.proposal()
        self.git.branch = "9" * 40
        failed = self.service.preflight_delivery("demo", proposal.delivery_id, self.operator)
        self.assertEqual(failed.status.value, "failed")
        self.assertEqual(self.git.push_calls, [])


if __name__ == "__main__":
    unittest.main()
