import json, subprocess, sys, tempfile, unittest
from dataclasses import replace
from pathlib import Path
from fakes import FakeAdapter
from virtuoso.agents.base import AgentCapability
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.configuration import Settings
from virtuoso.core.authorization import AuthorizationDenied, Principal, PrincipalSource, PrincipalType
from virtuoso.core.models import ExecutionResult, ReviewStatus, TaskStatus
from virtuoso.core.advisory_review import AdvisoryReviewer, parse_review_suggestion
from virtuoso.core.planning import (
    AdvisoryPlanner,
    PlanEdge,
    PlanProposalStatus,
    PlannerResultError,
    parse_plan_output,
)
from virtuoso.core.task_service import CoordinationService
from virtuoso.gateways.telegram import build_application, _format_task
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.core.validation import ValidationPipeline, ValidationProfile
from virtuoso.planners.registry import PlannerDefinition, PlannerRegistry
from virtuoso.reviewers.registry import ReviewerDefinition, ReviewerRegistry
from virtuoso.storage.outbox import OutboxStore
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.vcs.worktree import GitWorktreeManager

def git(cwd,*args):
    result=subprocess.run(["git",*args],cwd=cwd,capture_output=True,text=True)
    if result.returncode: raise AssertionError(result.stderr)
    return result.stdout.strip()

def plan_json(nodes,edges=(),confidence=1.0):
    return json.dumps({"schema_version":1,"summary":"A bounded implementation plan.","confidence":confidence,"nodes":[{"node_key":key,"title":title,"description":description,"required_capabilities":["code.modify"],"preferred_capabilities":[],"requested_agent":"auto"} for key,title,description in nodes],"edges":[{"from":a,"to":b} for a,b in edges]})

class FakePlanner(AdvisoryPlanner):
    name="fake"; version="1"
    def __init__(self,outputs): self.outputs=list(outputs); self.calls=0
    def plan(self,context):
        self.calls+=1; value=self.outputs.pop(0)
        return parse_plan_output(value,context,planner=self.name,planner_version=self.version)

class ConstructedPlanner(AdvisoryPlanner):
    """Planner double that bypasses the CLI parser and returns typed state directly."""
    name="fake"; version="1"
    def __init__(self,mutator): self.mutator=mutator
    def plan(self,context):
        proposal=parse_plan_output(
            plan_json([("a","A","a"),("b","B","b")]),context,
            planner=self.name,planner_version=self.version,
        )
        return self.mutator(proposal)

class DagReviewer(AdvisoryReviewer):
    name="dag-reviewer"; version="1"
    def __init__(self): self.calls=0
    def review(self,context):
        self.calls+=1
        return parse_review_suggestion(json.dumps({"schema_version":1,"verdict":"looks_good","confidence":1.0,"summary":"DAG node looks good.","findings":[]}),context,reviewer=self.name,reviewer_version=self.version)

class DagAdapter(FakeAdapter):
    def detect(self): return AgentCapability(True,"fake","1",True)
    def execute(self,task_path,project_path,*,control=None,execution_path=None):
        text=Path(task_path).read_text(); root=Path(execution_path)
        if "# A" in text: (root/"a.py").write_text("A=1\n")
        elif "# B" in text:
            if "Requires A" in text and not (root/"a.py").exists(): return ExecutionResult(False,self.key,2,stderr="missing A",error_type="dependency_missing")
            (root/"b.py").write_text("B=1\n")
        elif "# C" in text:
            if not (root/"a.py").exists() or not (root/"b.py").exists(): return ExecutionResult(False,self.key,2,stderr="missing dependencies",error_type="dependency_missing")
            (root/"c.py").write_text("C=1\n")
        elif "# Left" in text: (root/"shared.txt").write_text("left\n")
        elif "# Right" in text: (root/"shared.txt").write_text("right\n")
        else: (root/"node.txt").write_text("done\n")
        return ExecutionResult(True,self.key,0,stdout="done")

class PlannerDagTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.root=Path(self.temp.name); self.projects=self.root/"projects"
        self.project=ProjectStore.from_name(self.projects,"demo"); (self.project.project_path/".gitignore").write_text(".ai/\n"); (self.project.project_path/"shared.txt").write_text("base\n")
        git(self.project.project_path,"init"); git(self.project.project_path,"config","user.name","Test"); git(self.project.project_path,"config","user.email","test@example.invalid"); git(self.project.project_path,"add","."); git(self.project.project_path,"commit","-m","initial")
        self.main=git(self.project.project_path,"rev-parse","HEAD")
        definition=AgentDefinition("worker","tests.fakes:FakeAdapter","Worker",True,"fake",5,capabilities=(AgentTaskCapability.CODE_MODIFY,AgentTaskCapability.TEST_WRITE,AgentTaskCapability.ARCHITECTURE_ANALYZE))
        reviewer_agent=AgentDefinition("reviewer","tests.fakes:FakeAdapter","Reviewer",True,"fake",5,capabilities=(AgentTaskCapability.REVIEW_SUGGEST,))
        agents=AgentRegistry([definition,reviewer_agent],default_agent="worker"); agents.register_instance(definition,DagAdapter("worker",[])); agents.register_instance(reviewer_agent,FakeAdapter("reviewer",[]))
        self.fake=FakePlanner([]); planner_def=PlannerDefinition("fake","virtuoso.planners.cli:ConfiguredCliAdvisoryPlanner",True,"fake",("{prompt}",),2,"1")
        planners=PlannerRegistry([planner_def],default_planner="fake"); planners.register_instance(planner_def,self.fake)
        self.dag_reviewer=DagReviewer(); reviewer_def=ReviewerDefinition("dag-reviewer","reviewer","virtuoso.reviewers.cli:ConfiguredCliAdvisoryReviewer",True,"fake",("{prompt}",),2,"1")
        reviewers=ReviewerRegistry([reviewer_def]); reviewers.register_instance(reviewer_def,self.dag_reviewer)
        manager=GitWorktreeManager(self.projects,self.projects/".virtuoso"/"worktrees")
        profile=self.root/"validation.json"; profile.write_text(json.dumps({"profiles":{"default":{"checks":[{"name":"pass","command":[sys.executable,"-c","print('ok')"],"timeout_seconds":5,"required":True,"working_directory":"task_workspace"}]}}}))
        self.service=CoordinationService(repository_root=self.root,projects_root=self.projects,agent_registry=agents,planner_registry=planners,reviewer_registry=reviewers,workspace_mode="worktree",workspace_manager=manager,validation_pipeline=ValidationPipeline(ValidationProfile.from_file(profile),manager),event_outbox_retry_seconds=0)
        self.operator=Principal.local_operator()
    def tearDown(self): self.temp.cleanup()
    def proposal(self,raw):
        goal=self.service.create_goal("demo","Build feature", "Implement the approved DAG safely",principal=self.operator); self.fake.outputs.append(raw)
        return goal,self.service.generate_plan("demo",goal.goal_id,principal=self.operator)
    def constructed_proposal(self,mutator):
        goal=self.service.create_goal("demo","Build feature", "Implement the approved DAG safely",principal=self.operator)
        definition=self.service.plan_service.planner_registry.definition("fake")
        self.service.plan_service.planner_registry.register_instance(definition,ConstructedPlanner(mutator))
        return goal,self.service.generate_plan("demo",goal.goal_id,principal=self.operator)
    def approve_activate(self,raw,decision="approved",modified_output=None):
        goal,proposal=self.proposal(raw); record,version=self.service.decide_plan("demo",goal.goal_id,proposal.plan_id,decision,principal=self.operator,modified_output=modified_output)
        self.service.activate_plan("demo",goal.goal_id,version.version_id,principal=self.operator); return goal,proposal,version
    def node_tasks(self,goal,version):
        details=self.service.get_plan_details("demo",goal.goal_id); selected=next(x for x in details["versions"] if x["version_id"]==version.version_id)
        return {x["node_key"]:TaskStore(self.project).get_task(x["task_id"]) for x in selected["nodes"]}
    def execute_accept(self,task):
        outcome=self.service.execute_task("demo",task.state.id); self.assertTrue(outcome.success,outcome.result.stderr)
        detail=self.service.get_task("demo",task.state.id); workspace=max(detail.workspaces,key=lambda x:x.attempt)
        self.service.snapshot_workspace("demo",workspace.workspace_id,principal=self.operator)
        review=self.service.review_task("demo",task.state.id,"accepted",principal=self.operator); self.assertEqual(review.status,ReviewStatus.ACCEPTED)
        return self.service.get_task("demo",task.state.id)
    @staticmethod
    def endpoint(app,path,method="GET"):
        for route in app.routes:
            if route.path==path and method in getattr(route,"methods",set()): return route.endpoint
        raise AssertionError(f"Route not found: {method} {path}")

    def test_strict_output_rejects_cycle_unknowns_and_oversize(self):
        goal=self.service.create_goal("demo","Goal","Description",principal=self.operator); context=self.service.plan_service._context(self.project,goal)
        invalid=["not json",plan_json([("a","A","a"),("b","B","b")],[('a','b'),('b','a')]),plan_json([("a","A","a")],[('a','missing')]),json.dumps({"schema_version":1,"summary":"x","confidence":2,"nodes":[],"edges":[]})]
        for raw in invalid:
            with self.assertRaises(PlannerResultError): parse_plan_output(raw,context,planner="fake",planner_version="1")
    def test_service_boundary_rejects_constructed_cyclic_proposal(self):
        def cyclic(proposal):
            a,b=proposal.nodes
            return replace(proposal,edges=(PlanEdge(a.node_id,b.node_id),PlanEdge(b.node_id,a.node_id)))
        _,proposal=self.constructed_proposal(cyclic)
        self.assertEqual(proposal.status,PlanProposalStatus.FAILED)
        self.assertIn("acyclic",proposal.failure_reason)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0],[])
    def test_service_boundary_rejects_missing_dependency_endpoint(self):
        def missing(proposal):
            return replace(proposal,edges=(PlanEdge(proposal.nodes[0].node_id,"node_missing"),))
        _,proposal=self.constructed_proposal(missing)
        self.assertEqual(proposal.status,PlanProposalStatus.FAILED)
        self.assertIn("edge",proposal.failure_reason.lower())
    def test_service_boundary_rejects_duplicate_node_key(self):
        def duplicate(proposal):
            a,b=proposal.nodes
            return replace(proposal,nodes=(a,replace(b,node_key=a.node_key)))
        _,proposal=self.constructed_proposal(duplicate)
        self.assertEqual(proposal.status,PlanProposalStatus.FAILED)
        self.assertIn("duplicate",proposal.failure_reason.lower())
    def test_service_boundary_rejects_unknown_capability(self):
        def unknown(proposal):
            a,b=proposal.nodes
            return replace(proposal,nodes=(replace(a,required_capabilities=("unknown.capability",)),b))
        _,proposal=self.constructed_proposal(unknown)
        self.assertEqual(proposal.status,PlanProposalStatus.FAILED)
        self.assertIn("capabil",proposal.failure_reason.lower())
    def test_service_boundary_rejects_other_schema_v1_contract_violations(self):
        def duplicate_edge(proposal):
            a,b=proposal.nodes; edge=PlanEdge(a.node_id,b.node_id)
            return replace(proposal,edges=(edge,edge))
        def self_edge(proposal):
            return replace(proposal,edges=(PlanEdge(proposal.nodes[0].node_id,proposal.nodes[0].node_id),))
        def unknown_preferred(proposal):
            a,b=proposal.nodes
            return replace(proposal,nodes=(replace(a,preferred_capabilities=("unknown.capability",)),b))
        def overlap(proposal):
            a,b=proposal.nodes
            return replace(proposal,nodes=(replace(a,preferred_capabilities=a.required_capabilities),b))
        def unknown_agent(proposal):
            a,b=proposal.nodes
            return replace(proposal,nodes=(replace(a,requested_agent="missing-agent"),b))
        def too_many_nodes(proposal):
            source=proposal.nodes[0]
            nodes=tuple(replace(source,node_id=f"node_extra_{index}",node_key=f"extra_{index}") for index in range(21))
            return replace(proposal,nodes=nodes,edges=())
        cases={
            "duplicate edge":duplicate_edge,
            "self edge":self_edge,
            "unknown preferred capability":unknown_preferred,
            "capability overlap":overlap,
            "unknown requested agent":unknown_agent,
            "schema identity":lambda proposal:replace(proposal,schema_version=2),
            "planner identity":lambda proposal:replace(proposal,planner="other"),
            "empty plan":lambda proposal:replace(proposal,nodes=(),edges=()),
            "node limit":too_many_nodes,
        }
        for label,mutator in cases.items():
            with self.subTest(label=label):
                _,proposal=self.constructed_proposal(mutator)
                self.assertEqual(proposal.status,PlanProposalStatus.FAILED)
    def test_service_boundary_accepts_valid_constructed_proposal_without_tasks(self):
        _,proposal=self.constructed_proposal(lambda proposal:proposal)
        self.assertEqual(proposal.status,PlanProposalStatus.GENERATED)
        self.assertEqual(len(proposal.nodes),2)
        self.assertEqual(TaskStore(self.project).scan_tasks()[0],[])
    def test_confidence_one_is_advisory_and_reject_creates_no_task(self):
        goal,proposal=self.proposal(plan_json([("a","A","a")],confidence=1.0))
        self.assertEqual(TaskStore(self.project).scan_tasks()[0],[])
        decision,version=self.service.decide_plan("demo",goal.goal_id,proposal.plan_id,"rejected",principal=self.operator)
        self.assertIsNone(version); self.assertEqual(TaskStore(self.project).scan_tasks()[0],[])
    def test_modify_approve_is_immutable_and_activation_idempotent(self):
        raw=plan_json([("a","A","a"),("b","B","b")],[('a','b')]); modified=plan_json([("a","A","a"),("c","C","c"),("b","B","b")],[('a','b'),('c','b')])
        goal,proposal=self.proposal(raw); _,version=self.service.decide_plan("demo",goal.goal_id,proposal.plan_id,"modified",principal=self.operator,modified_output=modified)
        self.assertEqual(len(proposal.nodes),2); self.assertEqual(len(version.nodes),3)
        self.service.activate_plan("demo",goal.goal_id,version.version_id,principal=self.operator); self.service.activate_plan("demo",goal.goal_id,version.version_id,principal=self.operator)
        tasks=self.node_tasks(goal,version); self.assertEqual(len(tasks),3); self.assertEqual(len({x.state.id for x in tasks.values()}),3)
    def test_review_gate_simple_dag_and_no_auto_publish(self):
        goal,_,version=self.approve_activate(plan_json([("a","A","architecture"),("b","B","Requires A")],[('a','b')]))
        tasks=self.node_tasks(goal,version); self.assertEqual(tasks["a"].state.status,TaskStatus.QUEUED); self.assertEqual(tasks["b"].state.status,TaskStatus.BLOCKED)
        outcome=self.service.execute_task("demo",tasks["a"].state.id); self.assertTrue(outcome.success)
        self.assertEqual(TaskStore(self.project).get_task(tasks["b"].state.id).state.status,TaskStatus.BLOCKED)
        detail=self.service.get_task("demo",tasks["a"].state.id); workspace=detail.workspaces[-1]; self.service.snapshot_workspace("demo",workspace.workspace_id,principal=self.operator)
        self.assertEqual(TaskStore(self.project).get_task(tasks["b"].state.id).state.status,TaskStatus.BLOCKED)
        self.service.review_task("demo",tasks["a"].state.id,"accepted",principal=self.operator)
        self.assertEqual(TaskStore(self.project).get_task(tasks["b"].state.id).state.status,TaskStatus.QUEUED)
        b=self.execute_accept(TaskStore(self.project).get_task(tasks["b"].state.id)); self.assertTrue(Path(b.workspaces[-1].path).name)
        execution=PlanStore(self.project).get_execution(goal.goal_id,version.version_id); self.assertEqual(execution.status.value,"completed")
        self.assertEqual(git(self.project.project_path,"rev-parse","HEAD"),self.main); self.assertEqual(self.service.get_task("demo",tasks["b"].state.id).publishes,[])
    def test_parallel_roots_compose_for_join(self):
        goal,_,version=self.approve_activate(plan_json([("a","A","root A"),("b","B","root B"),("c","C","join")],[('a','c'),('b','c')]))
        tasks=self.node_tasks(goal,version); self.assertEqual({tasks['a'].state.status,tasks['b'].state.status},{TaskStatus.QUEUED}); self.assertEqual(tasks['c'].state.status,TaskStatus.BLOCKED)
        self.execute_accept(tasks['a']); self.assertEqual(TaskStore(self.project).get_task(tasks['c'].state.id).state.status,TaskStatus.BLOCKED)
        self.execute_accept(tasks['b']); ctask=TaskStore(self.project).get_task(tasks['c'].state.id); self.assertEqual(ctask.state.status,TaskStatus.QUEUED)
        c=self.execute_accept(ctask); workspace=max(c.workspaces,key=lambda x:x.attempt); path=self.service.workspace_manager.workspace_path(workspace)
        self.assertTrue((path/'a.py').exists()); self.assertTrue((path/'b.py').exists()); self.assertEqual(len(workspace.dependency_snapshots),2); self.assertIsNotNone(workspace.composed_base_commit); self.assertEqual(git(self.project.project_path,"rev-parse","HEAD"),self.main)
    def test_dependency_conflict_blocks_join_and_preserves_canonical(self):
        goal,_,version=self.approve_activate(plan_json([("l","Left","left"),("r","Right","right"),("c","C","join")],[('l','c'),('r','c')]))
        tasks=self.node_tasks(goal,version); self.execute_accept(tasks['l']); self.execute_accept(tasks['r']); c=TaskStore(self.project).get_task(tasks['c'].state.id)
        outcome=self.service.execute_task("demo",c.state.id); self.assertFalse(outcome.success); self.assertEqual(outcome.result.error_type,"dependency_conflict")
        self.service.reconcile_plans("demo"); execution=PlanStore(self.project).get_execution(goal.goal_id,version.version_id); self.assertEqual(execution.status.value,"blocked"); self.assertEqual(git(self.project.project_path,"rev-parse","HEAD"),self.main)
    def test_rework_and_reject_gate_downstream(self):
        goal,_,version=self.approve_activate(plan_json([("a","A","root"),("b","B","Requires A")],[('a','b')]))
        tasks=self.node_tasks(goal,version); outcome=self.service.execute_task("demo",tasks['a'].state.id); self.assertTrue(outcome.success); detail=self.service.get_task("demo",tasks['a'].state.id); ws=detail.workspaces[-1]; self.service.snapshot_workspace("demo",ws.workspace_id,principal=self.operator)
        self.service.review_task("demo",tasks['a'].state.id,"rework_requested",principal=self.operator,reason="revise"); self.assertEqual(TaskStore(self.project).get_task(tasks['b'].state.id).state.status,TaskStatus.BLOCKED)
        self.execute_accept(TaskStore(self.project).get_task(tasks['a'].state.id)); self.assertEqual(TaskStore(self.project).get_task(tasks['b'].state.id).state.status,TaskStatus.QUEUED)
    def test_reject_blocks_downstream_without_replan(self):
        goal,_,version=self.approve_activate(plan_json([("a","A","root"),("b","B","Requires A")],[('a','b')]))
        tasks=self.node_tasks(goal,version); outcome=self.service.execute_task("demo",tasks['a'].state.id); self.assertTrue(outcome.success)
        detail=self.service.get_task("demo",tasks['a'].state.id); ws=detail.workspaces[-1]; self.service.snapshot_workspace("demo",ws.workspace_id,principal=self.operator)
        self.service.review_task("demo",tasks['a'].state.id,"rejected",principal=self.operator,reason="not acceptable")
        downstream=TaskStore(self.project).get_task(tasks['b'].state.id)
        self.assertEqual(downstream.state.status,TaskStatus.BLOCKED); self.assertEqual(downstream.state.dependency_state,"blocked")
        self.assertEqual(PlanStore(self.project).get_execution(goal.goal_id,version.version_id).status.value,"blocked")
    def test_dependency_blocked_plan_task_cannot_be_directly_retried(self):
        goal,_,version=self.approve_activate(plan_json([("a","A","root"),("b","B","Requires A")],[('a','b')]))
        node_tasks=self.node_tasks(goal,version); tasks=TaskStore(self.project)
        tasks.claim_for_execution(node_tasks["a"].state.id); tasks.mark_failed(node_tasks["a"].state.id,"failed")
        self.service.reconcile_plans("demo"); blocked=tasks.get_task(node_tasks["b"].state.id)
        self.assertEqual(blocked.state.status,TaskStatus.BLOCKED)
        self.assertEqual(blocked.state.dependency_state,"blocked")
        with self.assertRaisesRegex(ValueError,"dependency"):
            self.service.retry_task("demo",blocked.state.id,principal=self.operator)
        self.assertEqual(TaskStore(self.project).get_task(blocked.state.id).state.status,TaskStatus.BLOCKED)
    def test_dependency_blocked_plan_task_cannot_be_directly_resumed(self):
        goal,_,version=self.approve_activate(plan_json([("a","A","root"),("b","B","Requires A")],[('a','b')]))
        node_tasks=self.node_tasks(goal,version); tasks=TaskStore(self.project)
        tasks.claim_for_execution(node_tasks["a"].state.id); tasks.mark_failed(node_tasks["a"].state.id,"failed")
        self.service.reconcile_plans("demo"); blocked=tasks.get_task(node_tasks["b"].state.id)
        self.assertEqual(blocked.state.status,TaskStatus.BLOCKED)
        self.assertEqual(blocked.state.dependency_state,"blocked")
        with self.assertRaisesRegex(ValueError,"dependency"):
            self.service.resume_task("demo",blocked.state.id,principal=self.operator)
        self.assertEqual(TaskStore(self.project).get_task(blocked.state.id).state.status,TaskStatus.BLOCKED)
    def test_dependency_ready_failed_plan_task_can_be_retried(self):
        goal,_,version=self.approve_activate(plan_json([("a","A","root")]))
        task=self.node_tasks(goal,version)["a"]
        tasks=TaskStore(self.project); tasks.claim_for_execution(task.state.id); tasks.mark_failed(task.state.id,"failed")
        self.service.reconcile_plans("demo")
        retried=self.service.retry_task("demo",task.state.id,principal=self.operator)
        self.assertEqual(retried.state.status,TaskStatus.QUEUED)
    def test_standalone_task_retry_and_resume_behavior_is_unchanged(self):
        submission=self.service.submit_task("standalone",project_name="demo")
        tasks=TaskStore(self.project)
        tasks.claim_for_execution(submission.task_id)
        tasks.mark_failed(submission.task_id,"failed")
        retried=self.service.retry_task("demo",submission.task_id,principal=self.operator)
        self.assertEqual(retried.state.status,TaskStatus.QUEUED)
        tasks.mark_blocked(submission.task_id,"operator review")
        resumed=self.service.resume_task("demo",submission.task_id,principal=self.operator)
        self.assertEqual(resumed.state.status,TaskStatus.QUEUED)
    def test_activation_reconciles_task_created_before_link_without_duplicate(self):
        goal,_,version=self.approve_activate(plan_json([("a","A","root")]))
        task=self.node_tasks(goal,version)['a']; store=PlanStore(self.project)
        store._link_path(goal.goal_id,version.version_id,version.nodes[0].node_id).unlink()
        self.service.activate_plan("demo",goal.goal_id,version.version_id,principal=self.operator)
        links,_=store.links(goal.goal_id,version.version_id); self.assertEqual(len(links),1); self.assertEqual(links[0].task_id,task.state.id)
        self.assertEqual(len(TaskStore(self.project).scan_tasks()[0]),1)
    def test_agent_cannot_approve_or_activate(self):
        goal,proposal=self.proposal(plan_json([("a","A","a")]))
        agent=Principal("agent:planner",PrincipalType.AGENT,"Planner",PrincipalSource.AGENT,True)
        with self.assertRaises(AuthorizationDenied): self.service.decide_plan("demo",goal.goal_id,proposal.plan_id,"approved",principal=agent)
        _,version=self.service.decide_plan("demo",goal.goal_id,proposal.plan_id,"approved",principal=self.operator)
        with self.assertRaises(AuthorizationDenied): self.service.activate_plan("demo",goal.goal_id,version.version_id,principal=agent)
    def test_approved_completed_events_are_durable(self):
        goal,_,version=self.approve_activate(plan_json([("a","A","a")]))
        self.execute_accept(self.node_tasks(goal,version)['a']); records,_=OutboxStore(self.project).scan(); names=[x.event_name for x in records]
        self.assertIn("plan.approved",names); self.assertIn("plan.completed",names); self.assertTrue(all(x.delivery_status=="delivered" for x in records if x.event_name.startswith('plan.')))
        completed=next(x for x in records if x.event_name=="plan.completed")
        (OutboxStore(self.project).root/f"{completed.event_id}.json").unlink()
        self.service.reconcile_events("demo",force=True)
        rebuilt=OutboxStore(self.project).get(completed.event_id); self.assertEqual(rebuilt.event_name,"plan.completed"); self.assertEqual(rebuilt.delivery_status,"delivered")
    def test_web_and_telegram_expose_read_only_plan_visibility(self):
        goal,_,version=self.approve_activate(plan_json([("a","<script>A</script>","root")]))
        settings=Settings(repository_root=self.root,projects_root=self.projects,agent_config=self.root/"agents.json",plugin_root=self.root/"plugins",telegram_token="token",allowed_user_id=123)
        app=create_app(settings=settings,service=self.service); paths={route.path for route in app.routes}
        self.assertIn("/goals",paths); self.assertIn("/goals/{project}/{goal_id}",paths); self.assertIn("/goals/{project}/{goal_id}/versions/{version_id}/activate",paths)
        dashboard=self.endpoint(app,"/")(); self.assertIn("Human-approved Task DAGs",dashboard); self.assertIn("&lt;script&gt;A&lt;/script&gt;",dashboard); self.assertNotIn("<script>A</script>",dashboard)
        task=self.node_tasks(goal,version)['a']; formatted=_format_task(self.service.get_task("demo",task.state.id).to_dict()); self.assertIn(goal.goal_id,formatted); self.assertIn("Dependency state",formatted)
        telegram=build_application(settings=settings,service=self.service)
        commands={command for group in telegram.handlers.values() for handler in group for command in getattr(handler,"commands",())}
        self.assertIn("planstatus",commands)
    def test_reviewer_context_contract_is_versioned(self):
        from virtuoso.core.advisory_review import ReviewSuggestion
        fields=ReviewSuggestion.__dataclass_fields__
        self.assertIn("reviewer_context_version",fields); self.assertEqual(fields["reviewer_context_version"].default,1)

    def test_dag_node_auto_reviewer_is_separated_and_human_gate_remains_authoritative(self):
        goal,_,version=self.approve_activate(plan_json([("a","A","root")]))
        task=self.node_tasks(goal,version)["a"]
        outcome=self.service.execute_task("demo",task.state.id); self.assertTrue(outcome.success)
        detail=self.service.get_task("demo",task.state.id); workspace=detail.workspaces[-1]
        self.service.snapshot_workspace("demo",workspace.workspace_id,principal=self.operator)
        suggestion=self.service.run_advisory_review("demo",task.state.id,principal=self.operator,reviewer_name="auto")
        pending=self.service.get_task("demo",task.state.id)
        self.assertEqual(pending.reviews[-1].status,ReviewStatus.PENDING)
        self.assertEqual(pending.reviewer_routings[-1].selected_reviewer,"dag-reviewer")
        self.assertEqual(pending.reviewer_routings[-1].implementing_agent,"worker")
        self.assertEqual(suggestion.confidence,1.0); self.assertEqual(self.dag_reviewer.calls,1)
        self.service.review_task("demo",task.state.id,"accepted",principal=self.operator,advisory_suggestion_id=suggestion.suggestion_id)
        execution=PlanStore(self.project).get_execution(goal.goal_id,version.version_id)
        self.assertEqual(execution.status.value,"completed")
        self.assertEqual(self.service.get_task("demo",task.state.id).publishes,[])

if __name__=='__main__': unittest.main()
