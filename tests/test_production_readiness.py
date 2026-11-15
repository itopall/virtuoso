import ast
import inspect
import json
import tempfile
import unittest
from pathlib import Path

from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.configuration import Settings
from virtuoso.core.artifact_service import ArtifactService
from virtuoso.core.authorization import (
    AuthorizationDenied,
    AuthorizationService,
    Capability,
    Principal,
    PrincipalGrant,
    PrincipalSource,
    PrincipalType,
    StaticAuthorizationPolicy,
    development_authorization,
)
from virtuoso.core.cleanup import CleanupService
from virtuoso.core.delegation_service import DelegationService
from virtuoso.core.invariants import CRITICAL_INVARIANTS
from virtuoso.core.observability import canonical_fingerprint
from virtuoso.core.observability_service import ObservabilityService
from virtuoso.core.plan_publish import PlanPublishService
from virtuoso.core.plan_service import PlanService
from virtuoso.core.project_policy_service import ProjectPolicyService
from virtuoso.core.publish import PublishService
from virtuoso.core.remote_delivery_service import RemoteDeliveryError, RemoteDeliveryService
from virtuoso.core.task_service import CoordinationService
from virtuoso.gateways.web import _operations_page
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.runtime import RuntimeStore


def registry():
    definition = AgentDefinition(
        key="fake", adapter_path="tests.fakes:FakeAdapter", display_name="Fake",
        enabled=True, executable="fake", timeout_seconds=1,
    )
    return AgentRegistry([definition], default_agent="fake")


class ProductionReadinessInvariantTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=registry(),
            system_config_summary={
                "schema_version": 1,
                "supervisor_enabled": False,
                "remote_delivery_enabled": False,
                "github_pr_enabled": False,
                "workspace_mode": "shared",
            },
        )
        self.operator = Principal.local_operator()

    def tearDown(self):
        self.temporary.cleanup()

    def test_inv_matrix_is_complete_unique_and_has_positive_negative_evidence(self):
        expected = {f"INV-{value:03d}" for value in range(1, 20)}
        self.assertEqual({item.invariant_id for item in CRITICAL_INVARIANTS}, expected)
        self.assertEqual(len(CRITICAL_INVARIANTS), len(expected))
        for item in CRITICAL_INVARIANTS:
            with self.subTest(invariant=item.invariant_id):
                self.assertTrue(item.enforced_at)
                self.assertTrue(item.positive_tests)
                self.assertTrue(item.negative_tests)
                self.assertTrue(item.failure_mode)
                for reference in (*item.positive_tests, *item.negative_tests):
                    path, _, test_name = reference.partition("::")
                    self.assertTrue(Path(path).is_file(), reference)
                    self.assertIn(f"def {test_name}(", Path(path).read_text(encoding="utf-8"))

    def test_inv_service_contracts_require_explicit_principal(self):
        methods = (
            (PublishService, "create_publish_proposal"),
            (PublishService, "authorize_publish"),
            (PublishService, "publish"),
            (PublishService, "cancel"),
            (PlanPublishService, "create_publish_proposal"),
            (PlanPublishService, "publish"),
            (PlanService, "decide"),
            (PlanService, "activate"),
            (ArtifactService, "decide"),
            (ArtifactService, "handoff"),
            (DelegationService, "decide"),
            (DelegationService, "continue_parent"),
            (ProjectPolicyService, "activate"),
            (RemoteDeliveryService, "push"),
            (RemoteDeliveryService, "create_pull_request"),
            (RemoteDeliveryService, "cancel_delivery"),
            (CleanupService, "execute_plan"),
            (ObservabilityService, "retry_quarantined_operation"),
            (ObservabilityService, "export_support_bundle"),
        )
        for service_type, method_name in methods:
            with self.subTest(service=service_type.__name__, method=method_name):
                parameter = inspect.signature(getattr(service_type, method_name)).parameters["principal"]
                self.assertIs(parameter.default, inspect.Parameter.empty)

    def test_inv_dependency_direction_has_no_gateway_or_provider_implementation_in_core(self):
        for path in sorted(Path("virtuoso/core").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            imports = []
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module)
                elif isinstance(node, ast.Import):
                    imports.extend(alias.name for alias in node.names)
            self.assertFalse(
                any(name.startswith("virtuoso.gateways") for name in imports), path
            )
        task_source = Path("virtuoso/core/task_service.py").read_text(encoding="utf-8")
        self.assertNotIn("virtuoso.remote.git", task_source)
        self.assertNotIn("virtuoso.remote.github", task_source)

    def test_inv_git_and_shell_boundaries_have_no_unsafe_argv_or_shell_true(self):
        process_tree = ast.parse(Path("virtuoso/process.py").read_text(encoding="utf-8"))
        for node in ast.walk(process_tree):
            if isinstance(node, ast.Call):
                self.assertFalse(any(key.arg == "shell" and isinstance(key.value, ast.Constant)
                                     and key.value.value is True for key in node.keywords))
        source = inspect.getsource(__import__(
            "virtuoso.remote.git", fromlist=["GitRemoteDeliveryProvider"]
        ).GitRemoteDeliveryProvider.push_branch)
        for unsafe in ("--force", "--force-with-lease", "--delete", "refs/heads/{target_branch}"):
            self.assertNotIn(unsafe, source)
        self.assertIn("refs/heads/{remote_branch}", source)

    def test_inv_system_health_is_read_only_bounded_and_local(self):
        report = self.service.get_system_health_report(principal=self.operator)
        self.assertIn(report["status"], {"healthy", "degraded", "operator_attention"})
        self.assertEqual(report["schema_version"], 1)
        self.assertLessEqual(len(report["checks"]), 12)
        providers = next(item for item in report["checks"] if item["name"] == "providers")
        self.assertFalse(providers["details"]["network_probe_performed"])
        self.assertEqual(self.service.list_projects(), [])

    def test_inv_support_bundle_is_sanitized_bounded_fingerprinted_and_has_no_source(self):
        submission = self.service.submit_task(
            "PRIVATE_SOURCE_MARKER should never enter support evidence",
            project_name="demo", agent="fake", principal=self.operator,
        )
        self.service.runtime.record_issue(
            project="demo", path=f"task:{submission.task_id}",
            record_type="provider_error",
            error="https://user:password@host/repo token=ghp_abcdefghijklmnopqrstuvwxyz",
        )
        self.service.runtime.append_event(
            "provider.failed", owner_id="operator:local",
            payload={"authorization": "Bearer abcdefghijklmnop", "password": "unsafe"},
        )
        bundle = self.service.export_support_bundle(principal=self.operator, limit=5)
        fingerprint = bundle.pop("content_fingerprint")
        self.assertEqual(fingerprint, canonical_fingerprint(bundle))
        rendered = json.dumps(bundle, sort_keys=True)
        self.assertNotIn("PRIVATE_SOURCE_MARKER", rendered)
        self.assertNotIn("ghp_", rendered)
        self.assertNotIn("abcdefghijklmnop", rendered)
        self.assertNotIn("user:password", rendered)
        self.assertNotIn('"unsafe"', rendered)
        self.assertLessEqual(len(bundle["issue_summaries"]), 5)
        self.assertLessEqual(len(bundle["journal_summaries"]), 5)
        self.assertLessEqual(len(bundle["recent_events"]), 5)
        self.assertIn("health", bundle)
        self.assertIn("architecture_versions", bundle)

    def test_inv_agent_support_export_is_hard_denied_even_if_role_grants_it(self):
        agent = Principal(
            "agent:overreach", PrincipalType.AGENT, "Overreach",
            PrincipalSource.AGENT, True,
        )
        policy = StaticAuthorizationPolicy(
            schema_version=1,
            roles={"bad-role": frozenset({Capability.OBSERVABILITY_EXPORT, Capability.OBSERVABILITY_READ})},
            grants={agent.principal_id: PrincipalGrant(agent, ("bad-role",), frozenset({"*"}))},
            policy_id="bad-role-v1",
        )
        service = CoordinationService(
            repository_root=self.root, projects_root=self.root / "agent-projects",
            agent_registry=registry(), authorization=AuthorizationService(policy),
        )
        with self.assertRaises(AuthorizationDenied):
            service.export_support_bundle(principal=agent)

    def test_inv_corrupt_runtime_event_is_isolated_and_reported(self):
        self.service.runtime.root.mkdir(parents=True, exist_ok=True)
        self.service.runtime.audit_path.write_text(
            '{"schema_version":1,"event":"valid"}\nnot-json\n', encoding="utf-8"
        )
        records, issues = self.service.runtime.scan_events()
        self.assertEqual(len(records), 1)
        self.assertEqual(len(issues), 1)
        report = self.service.get_system_health_report(principal=self.operator)
        check = next(item for item in report["checks"] if item["name"] == "runtime_event_log")
        self.assertEqual(check["status"], "attention")

    def test_inv_provider_absence_fails_closed_without_network(self):
        ProjectStore.from_name(self.projects, "demo")
        remote = RemoteDeliveryService(
            projects_root=self.projects,
            authorization=development_authorization(),
            git_provider=None, pr_provider=None,
            dispatcher_factory=lambda _: None,
            runtime=RuntimeStore(self.projects), enabled=True,
            github_pr_enabled=True, allowed_remotes=("origin",),
        )
        with self.assertRaisesRegex(RemoteDeliveryError, "provider_unavailable"):
            remote.discover_remotes("demo", self.operator)

    def test_inv_publish_policy_is_enforced_inside_application_services(self):
        class DenyPolicy:
            def __init__(self):
                self.calls = []

            def require(self, project, rule):
                self.calls.append((project, rule))
                raise ValueError("project_policy_denied")

        task_policy = DenyPolicy()
        task_publish = PublishService(
            projects_root=self.projects, integration_root=self.root / "integration",
            vcs=None, validation_pipeline=None, workspace_manager=None,
            authorization=development_authorization(), policy_service=task_policy,
        )
        with self.assertRaisesRegex(ValueError, "project_policy_denied"):
            task_publish.create_publish_proposal(
                "missing", "task_missing", principal=self.operator
            )
        self.assertEqual(task_policy.calls, [("missing", "publish.task_publish_enabled")])

        plan_policy = DenyPolicy()
        plan_publish = PlanPublishService(
            projects_root=self.projects, integration_root=self.root / "plan-integration",
            vcs=None, validation_pipeline=None,
            authorization=development_authorization(), dispatcher_factory=lambda _: None,
            policy_service=plan_policy,
        )
        with self.assertRaisesRegex(ValueError, "project_policy_denied"):
            plan_publish.create_publish_proposal(
                "missing", "goal_missing", "integration_missing",
                principal=self.operator,
            )
        self.assertEqual(plan_policy.calls, [("missing", "publish.plan_publish_enabled")])

    def test_inv_safe_fresh_install_defaults_and_health_html_escape(self):
        settings = Settings.from_environment({
            "VIRTUOSO_REPOSITORY_ROOT": str(self.root),
            "VIRTUOSO_PROJECTS_ROOT": str(self.projects),
        })
        self.assertFalse(settings.remote_delivery_enabled)
        self.assertFalse(settings.github_pr_enabled)
        self.assertEqual(settings.review_mode, "operator")
        summary = settings.sanitized_summary()
        self.assertNotIn("telegram_token", summary)
        page = _operations_page({
            "cards": {}, "projects": [],
            "health": {"status": "degraded<script>", "checks": [{
                "name": "x<script>", "status": "warning", "summary": "<script>alert(1)</script>"
            }]},
        }, True)
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;", page)
        app = create_app(settings=settings, service=self.service)
        routes = {
            (route.path, method): route.endpoint
            for route in app.routes for method in getattr(route, "methods", set())
        }
        self.assertIn(("/operations/support-bundle.json", "GET"), routes)
        payload = routes[("/operations/support-bundle.json", "GET")](limit=3)
        self.assertEqual(payload["schema_version"], 1)
        self.assertIn("content_fingerprint", payload)


if __name__ == "__main__":
    unittest.main()
