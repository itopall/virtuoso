import json
import subprocess
import sys
import tempfile
from pathlib import Path

from test_plan_publish import PlanPublishTests
from test_planner_dag import DagAdapter, git
from virtuoso.core.models import ExecutionResult, ReviewStatus, TaskStatus
from virtuoso.core.plan_critic import PlanCritic, PlanCriticStatus, parse_plan_critic_output
from virtuoso.core.planning import PlanIntegrationStatus, PlanPublishStatus
from virtuoso.critics.registry import CriticDefinition, CriticRegistry
from virtuoso.storage.outbox import OutboxStore
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.task_store import TaskStore


def acceptance_plan_json():
    return json.dumps(
        {
            "schema_version": 2,
            "summary": "Build and document a runnable command-line application.",
            "confidence": 1.0,
            "epics": [
                {
                    "epic_key": "delivery",
                    "title": "Runnable delivery",
                    "description": "Produce and document a runnable output.",
                    "display_order": 1,
                    "metadata": {},
                }
            ],
            "nodes": [
                {
                    "node_key": "build_app",
                    "epic_key": "delivery",
                    "title": "Build runnable app",
                    "description": "Create a deterministic Python application.",
                    "execution_kind": "task",
                    "required_capabilities": ["code.modify"],
                    "preferred_capabilities": [],
                    "requested_agent": "auto",
                    "validation_expectations": ["pass"],
                    "priority": 80,
                    "metadata": {},
                },
                {
                    "node_key": "document_run",
                    "epic_key": "delivery",
                    "title": "Document runnable app",
                    "description": "Document the exact application command.",
                    "execution_kind": "task",
                    "required_capabilities": ["code.modify"],
                    "preferred_capabilities": [],
                    "requested_agent": "auto",
                    "validation_expectations": ["pass"],
                    "priority": 70,
                    "metadata": {},
                },
            ],
            "edges": [
                {
                    "from": "build_app",
                    "to": "document_run",
                }
            ],
        }
    )


class AcceptanceAdapter(DagAdapter):
    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        text = Path(task_path).read_text(encoding="utf-8")
        root = Path(execution_path)
        if "# Build runnable app" in text:
            (root / "app.py").write_text(
                "if __name__ == '__main__':\n    print('virtuoso-e2e-ok')\n",
                encoding="utf-8",
            )
        elif "# Document runnable app" in text:
            if not (root / "app.py").is_file():
                return ExecutionResult(
                    False,
                    self.key,
                    2,
                    stderr="accepted dependency is missing",
                    error_type="dependency_missing",
                )
            (root / "README.md").write_text(
                "# Demo\n\nRun from a clean checkout:\n\n"
                "```sh\npython3 app.py\n```\n",
                encoding="utf-8",
            )
        else:
            return super().execute(
                task_path,
                project_path,
                control=control,
                execution_path=execution_path,
            )
        return ExecutionResult(True, self.key, 0, stdout="done")


class AcceptanceCritic(PlanCritic):
    def __init__(self, definition):
        self.definition = definition

    def review(self, context):
        return parse_plan_critic_output(
            json.dumps(
                {
                    "schema_version": 1,
                    "summary": "The bounded two-node delivery plan is coherent.",
                    "overall_risk": "info",
                    "findings": [],
                }
            ),
            context,
            provider_identity=self.definition.name,
            provider_version=self.definition.version,
        )


class VirtuosoAcceptanceE2ETests(PlanPublishTests):
    def setUp(self):
        super().setUp()
        worker = self.service.agent_registry.get_definition("worker")
        self.service.agent_registry.register_instance(
            worker, AcceptanceAdapter("worker", [])
        )
        definition = CriticDefinition(
            "acceptance-critic",
            "tests.test_acceptance_e2e:AcceptanceCritic",
            True,
            "deterministic",
            5,
            "1",
            ("plan.review", "dependency.analyze", "risk.analyze"),
        )
        critic = AcceptanceCritic(definition)
        registry = CriticRegistry([definition])
        registry.register_instance(definition, critic)
        self.service.critic_registry = registry
        self.service.plan_service.critic_registry = registry

    def test_goal_to_explicit_publish_produces_runnable_clean_checkout(self):
        goal = self.service.create_goal(
            "demo",
            "Runnable demo",
            "Build a runnable application and document its command.",
            principal=self.operator,
        )
        self.fake.outputs.append(acceptance_plan_json())
        proposal = self.service.generate_plan(
            "demo", goal.goal_id, principal=self.operator
        )

        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])
        critic = self.service.review_plan(
            "demo",
            goal.goal_id,
            proposal.plan_id,
            principal=self.operator,
            critic_name="acceptance-critic",
        )
        self.assertEqual(critic.status, PlanCriticStatus.SUCCEEDED)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])

        _, version = self.service.decide_plan(
            "demo",
            goal.goal_id,
            proposal.plan_id,
            "approved",
            principal=self.operator,
        )
        self.assertEqual(TaskStore(self.project).scan_tasks()[0], [])
        self.service.activate_plan(
            "demo", goal.goal_id, version.version_id, principal=self.operator
        )
        self.service.activate_plan(
            "demo", goal.goal_id, version.version_id, principal=self.operator
        )
        tasks = self.node_tasks(goal, version)
        self.assertEqual(len(tasks), 2)
        self.assertEqual(len({item.state.id for item in tasks.values()}), 2)
        self.assertEqual(tasks["build_app"].state.status, TaskStatus.QUEUED)
        self.assertEqual(tasks["document_run"].state.status, TaskStatus.BLOCKED)

        build = self.service.execute_task("demo", tasks["build_app"].state.id)
        self.assertTrue(build.success, build.result.stderr)
        build_details = self.service.get_task("demo", tasks["build_app"].state.id)
        self.assertTrue(build_details.validations[-1].allows_progression)
        self.assertEqual(build_details.reviews[-1].status, ReviewStatus.PENDING)
        self.assertEqual(
            TaskStore(self.project).get_task(tasks["document_run"].state.id).state.status,
            TaskStatus.BLOCKED,
        )
        build_workspace = build_details.workspaces[-1]
        self.service.snapshot_workspace(
            "demo", build_workspace.workspace_id, principal=self.operator
        )
        self.assertEqual(
            TaskStore(self.project).get_task(tasks["document_run"].state.id).state.status,
            TaskStatus.BLOCKED,
        )
        self.service.review_task(
            "demo", tasks["build_app"].state.id, "accepted", principal=self.operator
        )
        document_task = TaskStore(self.project).get_task(
            tasks["document_run"].state.id
        )
        self.assertEqual(document_task.state.status, TaskStatus.QUEUED)
        document_details = self.execute_accept(document_task)
        self.assertEqual(len(document_details.workspaces[-1].dependency_snapshots), 1)
        self.assertEqual(
            PlanStore(self.project).get_execution(goal.goal_id, version.version_id).status.value,
            "completed",
        )
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.main)

        integration = self.service.create_plan_integration(
            "demo", goal.goal_id, version.version_id, principal=self.operator
        )
        integration = self.service.validate_plan_integration(
            "demo", goal.goal_id, integration.integration_id, principal=self.operator
        )
        self.assertEqual(integration.status, PlanIntegrationStatus.READY)
        publish = self.service.create_plan_publish_proposal(
            "demo", goal.goal_id, integration.integration_id, principal=self.operator
        )
        publish = self.service.preflight_plan_publish(
            "demo", goal.goal_id, publish.publish_id, principal=self.operator
        )
        self.assertEqual(publish.status, PlanPublishStatus.READY)
        self.assertEqual(git(self.project.project_path, "rev-parse", "HEAD"), self.main)

        published = self.service.publish_plan(
            "demo", goal.goal_id, publish.publish_id, principal=self.operator
        )
        repeated = self.service.publish_plan(
            "demo", goal.goal_id, publish.publish_id, principal=self.operator
        )
        self.assertEqual(published.status, PlanPublishStatus.PUBLISHED)
        self.assertEqual(repeated.merge_commit, published.merge_commit)
        self.assertEqual(
            git(
                self.project.project_path,
                "log",
                "--format=%H",
                "--merges",
            ).splitlines().count(published.merge_commit),
            1,
        )

        with tempfile.TemporaryDirectory() as clean_root:
            checkout = Path(clean_root) / "checkout"
            cloned = subprocess.run(
                ["git", "clone", "--quiet", str(self.project.project_path), str(checkout)],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(cloned.returncode, 0, cloned.stderr)
            readme = (checkout / "README.md").read_text(encoding="utf-8")
            self.assertIn("python3 app.py", readme)
            demo = subprocess.run(
                [sys.executable, "app.py"],
                cwd=checkout,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(demo.returncode, 0, demo.stderr)
            self.assertEqual(demo.stdout.strip(), "virtuoso-e2e-ok")

        outbox, issues = OutboxStore(self.project).scan()
        self.assertFalse(issues)
        self.assertTrue(outbox)
        self.assertTrue(all(item.delivery_status == "delivered" for item in outbox))


def load_tests(loader, tests, pattern):
    """Expose only the cross-layer acceptance scenario, not inherited unit cases."""
    return loader.loadTestsFromName(
        "VirtuosoAcceptanceE2ETests."
        "test_goal_to_explicit_publish_produces_runnable_clean_checkout",
        module=sys.modules[__name__],
    )
