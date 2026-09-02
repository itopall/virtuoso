import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fakes import FakeAdapter
from virtuoso.agents.base import AgentCapability
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.authorization import Principal
from virtuoso.core.models import ExecutionResult, ReviewStatus, TaskStatus
from virtuoso.core.plan_service import PlanService
from virtuoso.core.planning import AdvisoryPlanner, parse_plan_output
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.supervisor import TaskSupervisor
from virtuoso.core.validation import ValidationPipeline, ValidationProfile
from virtuoso.planners.registry import PlannerDefinition, PlannerRegistry
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.vcs.worktree import GitWorktreeManager


def git(cwd, *args):
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


class PhaseDPlanner(AdvisoryPlanner):
    name = "phase-d"
    version = "1"

    def __init__(self):
        self.outputs = []

    def plan(self, context):
        return parse_plan_output(
            self.outputs.pop(0), context, planner=self.name, planner_version=self.version,
        )


class PhaseDAdapter(FakeAdapter):
    def __init__(self, key):
        super().__init__(key, [])
        self.calls = []

    def detect(self):
        return AgentCapability(True, "fake", "1", True)

    def execute(self, task_path, project_path, *, control=None, execution_path=None):
        title = Path(task_path).read_text().splitlines()[0].removeprefix("# ")
        self.calls.append(title)
        filename = title.lower().replace(" ", "-") + ".txt"
        Path(execution_path, filename).write_text(f"{title}\n")
        return ExecutionResult(True, self.key, 0, stdout="done")


def schema_v2_plan(nodes, edges=()):
    epic_order = []
    for _, epic, _, _ in nodes:
        if epic not in epic_order:
            epic_order.append(epic)
    return json.dumps({
        "schema_version": 2,
        "summary": "Dependency-aware project implementation plan",
        "confidence": 0.95,
        "epics": [
            {
                "epic_key": epic,
                "title": epic.replace("-", " ").title(),
                "description": f"{epic} work",
                "display_order": index,
                "metadata": {},
            }
            for index, epic in enumerate(epic_order)
        ],
        "nodes": [
            {
                "node_key": key,
                "epic_key": epic,
                "title": key.replace("-", " ").title(),
                "description": f"Implement {key}",
                "execution_kind": "task",
                "required_capabilities": ["code.modify"],
                "preferred_capabilities": [],
                "requested_agent": "auto",
                "validation_expectations": ["pass"],
                "priority": priority,
                "metadata": {},
            }
            for key, epic, priority, _ in nodes
        ],
        "edges": [{"from": source, "to": target} for source, target in edges],
    })


class PlanSchedulerPhaseDTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.projects = self.root / "projects"
        self.project = ProjectStore.from_name(self.projects, "demo")
        (self.project.project_path / ".gitignore").write_text(".ai/\n")
        git(self.project.project_path, "init")
        git(self.project.project_path, "config", "user.name", "Test")
        git(self.project.project_path, "config", "user.email", "test@example.invalid")
        git(self.project.project_path, "add", ".")
        git(self.project.project_path, "commit", "-m", "initial")

        definition = AgentDefinition(
            "worker", "tests.fakes:FakeAdapter", "Worker", True, "fake", 5,
            capabilities=(AgentTaskCapability.CODE_MODIFY,),
        )
        agents = AgentRegistry([definition], default_agent="worker")
        self.adapter = PhaseDAdapter("worker")
        agents.register_instance(definition, self.adapter)
        planner_definition = PlannerDefinition(
            "phase-d", "virtuoso.planners.cli:ConfiguredCliAdvisoryPlanner", True,
            "fake", ("{prompt}",), 2, "1",
        )
        self.planner = PhaseDPlanner()
        planners = PlannerRegistry([planner_definition], default_planner="phase-d")
        planners.register_instance(planner_definition, self.planner)
        manager = GitWorktreeManager(self.projects, self.projects / ".virtuoso" / "worktrees")
        profile_path = self.root / "validation.json"
        profile_path.write_text(json.dumps({"profiles": {"default": {"checks": [{
            "name": "pass",
            "command": [sys.executable, "-c", "print('ok')"],
            "timeout_seconds": 5,
            "required": True,
            "working_directory": "task_workspace",
        }]}}}))
        self.service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=agents,
            planner_registry=planners,
            workspace_mode="worktree",
            workspace_manager=manager,
            validation_pipeline=ValidationPipeline(
                ValidationProfile.from_file(profile_path), manager,
            ),
            event_outbox_retry_seconds=0,
        )
        self.operator = Principal.local_operator()

    def tearDown(self):
        self.temp.cleanup()

    def approve(self, raw):
        goal = self.service.create_goal(
            "demo", "Warehouse platform", "Build the approved project safely",
            principal=self.operator,
        )
        self.planner.outputs.append(raw)
        proposal = self.service.generate_plan("demo", goal.goal_id, principal=self.operator)
        _, version = self.service.decide_plan(
            "demo", goal.goal_id, proposal.plan_id, "approved", principal=self.operator,
        )
        return goal, version

    def activate(self, raw):
        goal, version = self.approve(raw)
        self.service.activate_plan(
            "demo", goal.goal_id, version.version_id, principal=self.operator,
        )
        return goal, version

    def node_tasks(self, goal, version):
        details = self.service.get_plan_details("demo", goal.goal_id)
        selected = next(item for item in details["versions"] if item["version_id"] == version.version_id)
        return {
            item["node_key"]: TaskStore(self.project).get_task(item["task_id"])
            for item in selected["nodes"]
        }

    def execute_and_snapshot(self, task):
        outcome = self.service.execute_task("demo", task.state.id)
        self.assertTrue(outcome.success, outcome.result.stderr)
        details = self.service.get_task("demo", task.state.id)
        workspace = max(details.workspaces, key=lambda item: (item.attempt, item.created_at))
        self.service.snapshot_workspace(
            "demo", workspace.workspace_id, principal=self.operator,
        )
        return workspace

    def accept(self, task):
        workspace = self.execute_and_snapshot(task)
        review = self.service.review_task(
            "demo", task.state.id, "accepted", principal=self.operator,
        )
        self.assertEqual(review.status, ReviewStatus.ACCEPTED)
        return workspace, review

    def set_parallel_policy(self, *, allow_parallel, maximum):
        current = self.service.policy_service.resolve("demo")
        rules = replace(
            current.rules,
            planning=replace(current.rules.planning, allow_parallel_nodes=allow_parallel),
            execution=replace(current.rules.execution, max_parallel_tasks=maximum),
        )
        selected = replace(current, rules=rules)
        self.service.policy_service.resolve = lambda project_name: selected

    def test_activation_materializes_deterministic_tasks_and_reconciliation_is_idempotent(self):
        raw = schema_v2_plan([
            ("root", "foundation", 50, None),
            ("dependent", "feature", 50, None),
        ], [("root", "dependent")])
        goal, version = self.activate(raw)
        tasks = self.node_tasks(goal, version)
        expected = {
            node.node_key: "task_plan_" + hashlib.sha256(
                f"{version.version_id}:{node.node_id}".encode()
            ).hexdigest()[:24]
            for node in version.nodes
        }
        self.assertEqual({key: item.state.id for key, item in tasks.items()}, expected)
        self.assertEqual(tasks["root"].state.status, TaskStatus.QUEUED)
        self.assertEqual(tasks["dependent"].state.status, TaskStatus.BLOCKED)
        self.service.activate_plan("demo", goal.goal_id, version.version_id, principal=self.operator)
        self.service.reconcile_plans("demo")
        self.assertEqual(len(TaskStore(self.project).scan_tasks()[0]), 2)
        self.assertEqual(len(PlanStore(self.project).links(goal.goal_id, version.version_id)[0]), 2)
        restarted = PlanService(
            projects_root=self.projects,
            agent_registry=self.service.agent_registry,
            planner_registry=self.service.plan_service.planner_registry,
            authorization=self.service.authorization,
            dispatcher_factory=self.service._dispatcher,
            event_retry_seconds=0,
            policy_service=self.service.policy_service,
            validation_profile=self.service.validation_pipeline.profile,
        )
        restarted.reconcile_project("demo")
        self.assertEqual(len(TaskStore(self.project).scan_tasks()[0]), 2)
        self.assertEqual(
            PlanStore(self.project).get_execution(goal.goal_id, version.version_id).status.value,
            "active",
        )
        node = next(item for item in self.service.get_plan_graph("demo", goal.goal_id)["nodes"] if item["task_key"] == "dependent")
        self.assertTrue(node["waiting_for_dependencies"])
        self.assertEqual(node["blocking_dependency_task_keys"], ["root"])

    def test_process_success_does_not_unlock_but_valid_accepted_snapshot_does(self):
        goal, version = self.activate(schema_v2_plan([
            ("root", "foundation", 50, None),
            ("dependent", "feature", 50, None),
        ], [("root", "dependent")]))
        tasks = self.node_tasks(goal, version)
        workspace = self.execute_and_snapshot(tasks["root"])
        self.service.reconcile_plans("demo")
        self.assertEqual(TaskStore(self.project).get_task(tasks["dependent"].state.id).state.status, TaskStatus.BLOCKED)
        self.service.review_task("demo", tasks["root"].state.id, "accepted", principal=self.operator)
        dependent = TaskStore(self.project).get_task(tasks["dependent"].state.id)
        self.assertEqual(dependent.state.status, TaskStatus.QUEUED)
        self.assertEqual(dependent.state.dependency_state, "ready")
        self.assertIsNotNone(workspace.validation_id)

    def test_join_requires_both_dependencies_and_failure_or_rejection_blocks(self):
        goal, version = self.activate(schema_v2_plan([
            ("left", "foundation", 50, None),
            ("right", "foundation", 50, None),
            ("join", "feature", 50, None),
        ], [("left", "join"), ("right", "join")]))
        tasks = self.node_tasks(goal, version)
        self.accept(tasks["left"])
        self.assertEqual(TaskStore(self.project).get_task(tasks["join"].state.id).state.status, TaskStatus.BLOCKED)
        self.accept(tasks["right"])
        self.assertEqual(TaskStore(self.project).get_task(tasks["join"].state.id).state.status, TaskStatus.QUEUED)

        failed_goal, failed_version = self.activate(schema_v2_plan([
            ("root", "foundation", 50, None), ("child", "feature", 50, None),
        ], [("root", "child")]))
        failed = self.node_tasks(failed_goal, failed_version)
        store = TaskStore(self.project)
        store.claim_for_execution(failed["root"].state.id)
        store.mark_failed(failed["root"].state.id, "agent failure")
        self.service.reconcile_plans("demo")
        child = store.get_task(failed["child"].state.id).state
        self.assertEqual((child.status, child.dependency_state), (TaskStatus.BLOCKED, "blocked"))

        rejected_goal, rejected_version = self.activate(schema_v2_plan([
            ("root", "foundation", 50, None), ("child", "feature", 50, None),
        ], [("root", "child")]))
        rejected = self.node_tasks(rejected_goal, rejected_version)
        self.execute_and_snapshot(rejected["root"])
        self.service.review_task(
            "demo", rejected["root"].state.id, "rejected",
            principal=self.operator, reason="not acceptable",
        )
        child = store.get_task(rejected["child"].state.id).state
        self.assertEqual((child.status, child.dependency_state), (TaskStatus.BLOCKED, "blocked"))

        cancelled_goal, cancelled_version = self.activate(schema_v2_plan([
            ("root", "foundation", 50, None), ("child", "feature", 50, None),
        ], [("root", "child")]))
        cancelled = self.node_tasks(cancelled_goal, cancelled_version)
        store.claim_for_execution(cancelled["root"].state.id)
        store.request_cancel(cancelled["root"].state.id)
        store.complete_cancel(cancelled["root"].state.id)
        self.service.reconcile_plans("demo")
        child = store.get_task(cancelled["child"].state.id).state
        self.assertEqual((child.status, child.dependency_state), (TaskStatus.BLOCKED, "blocked"))
        root = next(
            item for item in self.service.get_plan_graph("demo", cancelled_goal.goal_id)["nodes"]
            if item["task_key"] == "root"
        )
        self.assertTrue(root["cancelled"])

    def test_rework_keeps_identity_and_blocks_until_new_acceptance(self):
        goal, version = self.activate(schema_v2_plan([
            ("root", "foundation", 50, None), ("child", "feature", 50, None),
        ], [("root", "child")]))
        tasks = self.node_tasks(goal, version)
        first_workspace = self.execute_and_snapshot(tasks["root"])
        self.service.review_task(
            "demo", tasks["root"].state.id, "rework_requested",
            principal=self.operator, reason="revise",
        )
        self.service.reconcile_plans("demo")
        self.assertEqual(TaskStore(self.project).get_task(tasks["child"].state.id).state.status, TaskStatus.BLOCKED)
        second_workspace, _ = self.accept(TaskStore(self.project).get_task(tasks["root"].state.id))
        self.assertEqual(tasks["root"].state.id, TaskStore(self.project).get_task(tasks["root"].state.id).state.id)
        self.assertNotEqual(first_workspace.workspace_id, second_workspace.workspace_id)
        self.assertEqual(TaskStore(self.project).get_task(tasks["child"].state.id).state.status, TaskStatus.QUEUED)

    def test_ready_release_uses_priority_and_plan_parallel_limit(self):
        raw = schema_v2_plan([
            ("low", "foundation", 10, None),
            ("high", "foundation", 90, None),
            ("middle", "foundation", 50, None),
        ])
        goal, version = self.approve(raw)
        self.set_parallel_policy(allow_parallel=False, maximum=8)
        self.service.activate_plan("demo", goal.goal_id, version.version_id, principal=self.operator)
        tasks = self.node_tasks(goal, version)
        self.assertEqual(tasks["high"].state.status, TaskStatus.QUEUED)
        self.assertEqual(tasks["middle"].state.status, TaskStatus.BLOCKED)
        self.assertEqual(tasks["low"].state.status, TaskStatus.BLOCKED)

        goal, version = self.approve(raw)
        self.set_parallel_policy(allow_parallel=True, maximum=2)
        self.service.activate_plan("demo", goal.goal_id, version.version_id, principal=self.operator)
        tasks = self.node_tasks(goal, version)
        self.assertEqual(
            {key for key, task in tasks.items() if task.state.status == TaskStatus.QUEUED},
            {"high", "middle"},
        )
        TaskStore(self.project).claim_for_execution(tasks["high"].state.id)
        self.set_parallel_policy(allow_parallel=True, maximum=1)
        outcome = self.service.execute_task("demo", tasks["middle"].state.id)
        self.assertFalse(outcome.success)
        self.assertEqual(
            TaskStore(self.project).get_task(tasks["middle"].state.id).state.status,
            TaskStatus.QUEUED,
        )

    def test_supervisor_global_limit_and_priority_order_remain_authoritative(self):
        goal, version = self.activate(schema_v2_plan([
            ("low", "foundation", 10, None),
            ("high", "foundation", 90, None),
            ("middle", "foundation", 50, None),
        ]))
        self.assertEqual(TaskSupervisor(self.service, max_parallel_tasks=1).run_once(), 1)
        self.assertEqual(self.adapter.calls, ["High"])
        tasks = self.node_tasks(goal, version)
        self.assertEqual(tasks["high"].state.status, TaskStatus.SUCCEEDED)
        self.assertEqual(tasks["middle"].state.status, TaskStatus.QUEUED)
        self.assertEqual(tasks["low"].state.status, TaskStatus.QUEUED)

    def test_missing_current_validation_evidence_revokes_dependency_readiness(self):
        goal, version = self.activate(schema_v2_plan([
            ("root", "foundation", 50, None), ("child", "feature", 50, None),
        ], [("root", "child")]))
        tasks = self.node_tasks(goal, version)
        workspace, review = self.accept(tasks["root"])
        store = TaskStore(self.project)
        store.mark_dependency_blocked(tasks["child"].state.id, "evidence_recheck")
        validation_path = self.project.tasks_dir / tasks["root"].state.id / "validations" / f"{review.validation_id}.json"
        validation_path.rename(self.project.ai_dir / "missing-validation.json")
        self.service.reconcile_plans("demo")
        child = store.get_task(tasks["child"].state.id).state
        self.assertEqual(child.status, TaskStatus.BLOCKED)
        details = self.service.get_plan_details("demo", goal.goal_id)
        root = next(item for item in details["graph"]["nodes"] if item["task_key"] == "root")
        self.assertFalse(root["accepted"])
        self.assertEqual(root["derived_status"], "review_pending")
        self.assertEqual(workspace.workspace_id, review.workspace_id)

    def test_plan_linked_direct_execution_retry_and_resume_fail_closed(self):
        goal, version = self.activate(schema_v2_plan([
            ("root", "foundation", 50, None), ("child", "feature", 50, None),
        ], [("root", "child")]))
        tasks = self.node_tasks(goal, version)
        store = TaskStore(self.project)
        store.release_dependency_task(tasks["child"].state.id)
        outcome = self.service.execute_task("demo", tasks["child"].state.id)
        self.assertFalse(outcome.success)
        blocked = store.get_task(tasks["child"].state.id).state
        self.assertEqual((blocked.status, blocked.dependency_state), (TaskStatus.BLOCKED, "blocked"))
        with self.assertRaisesRegex(ValueError, "dependency"):
            self.service.resume_task("demo", blocked.id, principal=self.operator)

        store.release_dependency_task(blocked.id)
        store.claim_for_execution(blocked.id)
        store.mark_failed(blocked.id, "forced")
        self.service.max_retries = 1
        self.assertFalse(
            self.service.schedule_automatic_retry("demo", blocked.id, "timeout")
        )
        with self.assertRaisesRegex(ValueError, "dependency"):
            self.service.retry_task("demo", blocked.id, principal=self.operator)

        standalone = self.service.submit_task("standalone", project_name="demo")
        standalone_outcome = self.service.execute_task("demo", standalone.task_id)
        self.assertTrue(standalone_outcome.success)

    def test_partial_materialization_and_identity_collisions_fail_closed(self):
        raw = schema_v2_plan([("root", "foundation", 50, None)])
        goal, version = self.activate(raw)
        store = PlanStore(self.project)
        task = self.node_tasks(goal, version)["root"]
        store._link_path(goal.goal_id, version.version_id, version.nodes[0].node_id).unlink()
        self.service.reconcile_plans("demo")
        links, issues = store.links(goal.goal_id, version.version_id)
        self.assertFalse(issues)
        self.assertEqual([(item.node_id, item.task_id) for item in links], [(version.nodes[0].node_id, task.state.id)])
        self.assertEqual(len(TaskStore(self.project).scan_tasks()[0]), 1)

        missing_goal, missing_version = self.activate(raw)
        missing_task = self.node_tasks(missing_goal, missing_version)["root"]
        missing_task.state_path.parent.rename(self.project.ai_dir / "missing-linked-task")
        execution = self.service.reconcile_plans("demo")
        selected = PlanStore(self.project).get_execution(missing_goal.goal_id, missing_version.version_id)
        self.assertEqual(selected.status.value, "blocked")
        self.assertEqual(selected.failure_reason, "plan_node_linked_task_missing")
        self.assertNotIn(missing_task.state.id, {item.state.id for item in TaskStore(self.project).scan_tasks()[0]})
        self.assertTrue(execution)

        collision_goal, collision_version = self.approve(raw)
        node = collision_version.nodes[0]
        task_id = "task_plan_" + hashlib.sha256(
            f"{collision_version.version_id}:{node.node_id}".encode()
        ).hexdigest()[:24]
        TaskStore(self.project).create_task("collision", "worker", task_id)
        with self.assertRaisesRegex(ValueError, "reconciliation_uncertain"):
            self.service.activate_plan(
                "demo", collision_goal.goal_id, collision_version.version_id,
                principal=self.operator,
            )
        self.assertEqual(PlanStore(self.project).links(collision_goal.goal_id, collision_version.version_id)[0], [])

    def test_representative_schema_v2_dag_unlocks_only_on_all_human_acceptances(self):
        nodes = [
            ("backend-skeleton", "foundation", 90, None),
            ("user-model", "authentication", 70, None),
            ("auth-api", "authentication", 60, None),
            ("product-model", "products", 70, None),
            ("product-api", "products", 60, None),
            ("inventory-service", "inventory", 60, None),
            ("integration-tests", "tests", 50, None),
        ]
        edges = [
            ("backend-skeleton", "user-model"),
            ("user-model", "auth-api"),
            ("backend-skeleton", "product-model"),
            ("product-model", "product-api"),
            ("product-model", "inventory-service"),
            ("auth-api", "integration-tests"),
            ("product-api", "integration-tests"),
            ("inventory-service", "integration-tests"),
        ]
        goal, version = self.activate(schema_v2_plan(nodes, edges))
        tasks = self.node_tasks(goal, version)
        self.assertEqual(len(tasks), 7)
        self.assertEqual(
            {key for key, value in tasks.items() if value.state.status == TaskStatus.QUEUED},
            {"backend-skeleton"},
        )
        self.accept(tasks["backend-skeleton"])
        tasks = self.node_tasks(goal, version)
        self.assertEqual(
            {key for key, value in tasks.items() if value.state.status == TaskStatus.QUEUED},
            {"user-model", "product-model"},
        )
        self.accept(tasks["user-model"])
        self.accept(tasks["product-model"])
        tasks = self.node_tasks(goal, version)
        self.assertEqual(
            {key for key, value in tasks.items() if value.state.status == TaskStatus.QUEUED},
            {"auth-api", "product-api", "inventory-service"},
        )
        self.accept(tasks["auth-api"])
        self.accept(tasks["product-api"])
        self.assertEqual(TaskStore(self.project).get_task(tasks["integration-tests"].state.id).state.status, TaskStatus.BLOCKED)
        self.accept(tasks["inventory-service"])
        integration = TaskStore(self.project).get_task(tasks["integration-tests"].state.id)
        self.assertEqual(integration.state.status, TaskStatus.QUEUED)
        self.accept(integration)
        details = self.service.get_plan_details("demo", goal.goal_id)
        self.assertEqual(details["derived_status"], "completed")
        self.assertTrue(all(item["accepted"] for item in details["graph"]["nodes"]))
        self.assertEqual(details.get("plan_publishes", []), [])


if __name__ == "__main__":
    unittest.main()
