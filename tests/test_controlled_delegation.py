import json,unittest
from dataclasses import replace
from pathlib import Path
import test_planner_dag as dag
from virtuoso.agents.base import AgentCapability
from virtuoso.agents.claude import ClaudeAdapter
from virtuoso.core.artifacts import ARTIFACT_TITLE_MAX_CHARS,SCHEMAS,ArtifactLimits,ArtifactTransitionError,ArtifactValidationError,ArtifactValidator,ExecutionContextDelivery,artifact_manifest_instructions,canonical_fingerprint
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.agents.registry import AgentDefinition
from virtuoso.agents.roles import AgentRole
from virtuoso.core.authorization import AuthorizationDenied,Principal,PrincipalSource,PrincipalType
from virtuoso.core.delegation import DelegationTransitionError,DelegationValidationError
from virtuoso.core.models import ExecutionResult,ReviewStatus,TaskStatus
from virtuoso.core.routing import AgentRouter,RoutingRequest
from virtuoso.gateways.telegram import _format_task
from web_legacy_fixture import legacy_create_app as create_app
import virtuoso.gateways.web as web_module
from virtuoso.configuration import Settings
from virtuoso.storage.delegation_store import DelegationStore
from virtuoso.storage.operation_journal import FilesystemOperationJournal
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.task_store import TaskStore

def delegation_manifest(kind="research"):
    return {"schema_version":1,"delegations":[{"title":f"<{kind}> specialist help","description":f"Analyze {kind} constraints for the parent implementation.","reason":"A bounded specialist result would reduce uncertainty.","required_capabilities":["research.perform" if kind=="research" else "architecture.analyze"],"preferred_capabilities":[],"preferred_roles":["researcher" if kind=="research" else "architect"],"expected_artifact_types":["research_summary" if kind=="research" else "architecture_decision"]}]}
def artifact_manifest(kind):
    if kind=="research":payload={"question":"Compatibility?","findings":["Use stable contract"],"assumptions":["Local execution"],"open_questions":[]};typ="research_summary"
    else:payload={"problem":"Boundary","decision":"Use typed delegation","constraints":["No recursion"],"interfaces":["DelegationService"],"risks":[]};typ="architecture_decision"
    return {"schema_version":1,"artifacts":[{"type":typ,"title":f"{kind} result","summary":"Bounded specialist evidence","payload":payload}]}

class DelegatingAdapter(dag.DagAdapter):
    def __init__(self,key,kind=None,recursive=False):super().__init__(key,[]);self.kind=kind;self.recursive=recursive;self.contexts=[]
    def detect(self):return AgentCapability(True,"fake","1",True)
    def execute(self,task_path,project_path,*,control=None,execution_path=None):
        state=json.loads((Path(task_path).parent/"state.json").read_text());root=Path(execution_path);category=state.get("task_category","primary_task")
        context=(Path(task_path).parent/"execution-context"/f"attempt_{state['attempt']:03d}.md").read_text();self.contexts.append(context)
        if category=="support_task":
            kind=self.kind or ("research" if "research.perform" in state.get("required_capabilities",[]) else "architecture")
            (root/f"{kind}.txt").write_text("specialist result\n")
            (root/".virtuoso-artifacts.json").write_text(json.dumps(artifact_manifest(kind)))
            if self.recursive:(root/".virtuoso-delegations.json").write_text(json.dumps(delegation_manifest("research")))
        else:
            (root/f"parent-{state['attempt']}.txt").write_text("parent work\n")
            if state["attempt"]==1:(root/".virtuoso-delegations.json").write_text(json.dumps(delegation_manifest(self.kind or "research")))
        return ExecutionResult(True,self.key,0,stdout="done")

class ControlledDelegationTests(unittest.TestCase):
    setUp=dag.PlannerDagTests.setUp;tearDown=dag.PlannerDagTests.tearDown;endpoint=staticmethod(dag.PlannerDagTests.endpoint);proposal=dag.PlannerDagTests.proposal;approve_activate=dag.PlannerDagTests.approve_activate;node_tasks=dag.PlannerDagTests.node_tasks
    def _install(self,kind="research",recursive=False,only_parent=False):
        worker=replace(self.service.agent_registry.get_definition("worker"),roles=(AgentRole.IMPLEMENTER,AgentRole.GENERALIST))
        parent=DelegatingAdapter("worker",kind);self.service.agent_registry.register_instance(worker,parent)
        if not only_parent:
            role=AgentRole.RESEARCHER if kind=="research" else AgentRole.ARCHITECT;cap=AgentTaskCapability.RESEARCH_PERFORM if kind=="research" else AgentTaskCapability.ARCHITECTURE_ANALYZE;key="gemini" if kind=="research" else "claude"
            definition=AgentDefinition(key,"tests.fakes:FakeAdapter",key.title(),True,"fake",5,capabilities=(cap,),priority=20,roles=(role,))
            specialist=DelegatingAdapter(key,kind,recursive);self.service.agent_registry.register_instance(definition,specialist)
        return parent
    def _parent(self):return self.service.submit_task("Parent implementation requiring bounded specialist support",principal=self.operator,agent="worker",project_name="demo")
    def _execute_parent_proposal(self):
        parent=self._parent();out=self.service.execute_task("demo",parent.task_id);self.assertTrue(out.success,out.result.stderr);details=self.service.get_delegations("demo",parent.task_id,principal=self.operator);self.assertEqual(len(details["delegations"]),1);return parent,details["delegations"][0]
    def _approve(self,parent,p,**kw):return self.service.decide_delegation("demo",parent.task_id,p["delegation_id"],"approved",principal=self.operator,**kw)
    def _accept_task(self,task_id):
        details=self.service.get_task("demo",task_id);ws=details.workspaces[-1];self.service.snapshot_workspace("demo",ws.workspace_id,principal=self.operator);review=self.service.review_task("demo",task_id,"accepted",principal=self.operator);self.assertEqual(review.status,ReviewStatus.ACCEPTED)
    def _run_specialist(self,link):
        out=self.service.execute_task("demo",link.delegated_task_id);self.assertTrue(out.success,out.result.stderr);return self.service.get_task("demo",link.delegated_task_id)

    def test_roles_bonus_never_bypasses_capability(self):
        self._install("research")
        incapable=AgentDefinition("role-only","tests.fakes:FakeAdapter","Role only",True,"fake",5,capabilities=(AgentTaskCapability.CODE_MODIFY,),priority=100,roles=(AgentRole.RESEARCHER,));self.service.agent_registry.register_instance(incapable,DelegatingAdapter("role-only","research"))
        request=RoutingRequest("x","demo","auto",(AgentTaskCapability.RESEARCH_PERFORM,),(),(),(),None,(AgentRole.RESEARCHER,));decision=AgentRouter(self.service.agent_registry).route(request,attempt=1)
        self.assertEqual(decision.selected_agent,"gemini");scores={x.agent:x for x in decision.candidate_scores};self.assertFalse(scores["role-only"].eligible);self.assertIn("researcher",scores["gemini"].matched_roles)

    def test_proposal_is_strict_advisory_and_requires_human(self):
        self._install();parent,p=self._execute_parent_proposal();tasks=TaskStore(self.project).scan_tasks()[0];self.assertEqual(len(tasks),1);self.assertEqual(p["source_context_id"],self.service.get_task("demo",parent.task_id).execution_contexts[-1]["context_id"])
        self.assertEqual(p["source_fingerprint"],self.service.get_task("demo",parent.task_id).execution_contexts[-1]["content_fingerprint"])
        bad=delegation_manifest();bad["delegations"][0]["preferred_roles"]=["wizard"]
        with self.assertRaises(DelegationValidationError):self.service.delegation_service.validator.parse(bad,project="demo",parent_task_id=parent.task_id,parent_attempt=1,agent="worker",context_id=p["source_context_id"],context_fingerprint=p["source_fingerprint"],depth=0)
        agent=Principal("agent:worker",PrincipalType.AGENT,"Worker",PrincipalSource.AGENT,True)
        with self.assertRaises(AuthorizationDenied):self.service.decide_delegation("demo",parent.task_id,p["delegation_id"],"approved",principal=agent)

    def test_modify_approval_materializes_once_and_routes_specialist(self):
        self._install("research");parent,p=self._execute_parent_proposal();original=dict(p);modified={"title":"Human research scope","required_capabilities":["research.perform"],"preferred_roles":["researcher"],"expected_artifact_types":["research_summary"]}
        decision,link=self._approve(parent,p,modified=modified);self.assertEqual(link.delegated_task_id,self.service.delegation_service._task_id(p["delegation_id"]));decision2,link2=self._approve(parent,p,modified=modified);self.assertEqual(link2,link)
        current=self.service.get_delegations("demo",parent.task_id,principal=self.operator)["delegations"][0];self.assertEqual(current["title"],original["title"]);self.assertEqual(current["approved_spec"]["title"],"Human research scope")
        support=TaskStore(self.project).get_task(link.delegated_task_id).state;self.assertEqual(support.task_category,"support_task");self.assertIsNone(support.plan_node_id);self.assertIn("worker",support.excluded_agents)
        result=self._run_specialist(link);self.assertEqual(result.state.selected_agent,"gemini");self.assertEqual(result.state.routing_mode,"automatic")

    def test_parent_agent_exclusion_fails_closed_without_alternative(self):
        self._install("research",only_parent=True);worker=replace(self.service.agent_registry.get_definition("worker"),capabilities=(*self.service.agent_registry.get_definition("worker").capabilities,AgentTaskCapability.RESEARCH_PERFORM),roles=(AgentRole.IMPLEMENTER,AgentRole.RESEARCHER));self.service.agent_registry.register_instance(worker,DelegatingAdapter("worker","research"))
        parent,p=self._execute_parent_proposal();_,link=self._approve(parent,p);out=self.service.execute_task("demo",link.delegated_task_id);self.assertFalse(out.success);self.assertEqual(out.result.error_type,"no_eligible_agent")

    def test_depth_budget_and_recursion_are_inert(self):
        self._install("research",recursive=True);parent,p=self._execute_parent_proposal();_,link=self._approve(parent,p);self._run_specialist(link)
        self.assertEqual(self.service.get_delegations("demo",link.delegated_task_id,principal=self.operator)["delegations"],[]);issues=[x for x in self.service.list_issues() if x["record_type"]=="delegation_manifest"];self.assertTrue(any("depth" in x["error"] for x in issues))
        self.service.delegation_service.limits=replace(self.service.delegation_service.limits,max_delegations_per_task=1)
        # A second valid proposal is preserved as proposal but cannot materialize over budget.
        context=self.service.get_task("demo",parent.task_id).execution_contexts[-1];extra=self.service.delegation_service.validator.parse(delegation_manifest(),project="demo",parent_task_id=parent.task_id,parent_attempt=1,agent="worker",context_id=context["context_id"],context_fingerprint=context["content_fingerprint"],depth=0)[0];DelegationStore(self.project).create_proposal(extra)
        with self.assertRaisesRegex(DelegationTransitionError,"budget"):self.service.decide_delegation("demo",parent.task_id,extra.delegation_id,"approved",principal=self.operator)

    def test_research_delegation_continuation_smoke(self):
        parent_adapter=self._install("research");parent,p=self._execute_parent_proposal();_,link=self._approve(parent,p);self._run_specialist(link);artifacts=self.service.get_task_artifacts("demo",link.delegated_task_id,principal=self.operator)["artifacts"]
        self.assertIsNone(artifacts[0]["decision"]);self.assertEqual(self.service.get_task("demo",parent.task_id).incoming_artifact_handoffs,[])
        self._accept_task(link.delegated_task_id);self.service.decide_artifact("demo",link.delegated_task_id,artifacts[0]["artifact_id"],"accepted",principal=self.operator)
        self.assertEqual(self.service.get_task("demo",parent.task_id).incoming_artifact_handoffs,[])
        continuation=self.service.continue_parent_with_delegation("demo",parent.task_id,p["delegation_id"],[artifacts[0]["artifact_id"]],principal=self.operator);self.assertEqual(continuation.source_attempt,1)
        out=self.service.execute_task("demo",parent.task_id);self.assertTrue(out.success);details=self.service.get_task("demo",parent.task_id);self.assertEqual(details.state.attempt,2);context=details.execution_contexts[-1];self.assertEqual(context["artifact_handoffs"][0]["content_fingerprint"],artifacts[0]["content_fingerprint"]);self.assertIn("research result",parent_adapter.contexts[-1]);self.assertEqual(details.publishes,[])

    def test_architecture_modify_and_continue_smoke(self):
        self._install("architecture");parent,p=self._execute_parent_proposal();_,link=self._approve(parent,p,modified={"description":"Human-bounded architecture analysis","required_capabilities":["architecture.analyze"],"expected_artifact_types":["architecture_decision"]});specialist=self._run_specialist(link);self.assertEqual(specialist.state.selected_agent,"claude");artifact=self.service.get_task_artifacts("demo",link.delegated_task_id,principal=self.operator)["artifacts"][0];self._accept_task(link.delegated_task_id);self.service.decide_artifact("demo",link.delegated_task_id,artifact["artifact_id"],"accepted",principal=self.operator);self.service.continue_parent_with_delegation("demo",parent.task_id,p["delegation_id"],[artifact["artifact_id"]],principal=self.operator);self.assertTrue(self.service.execute_task("demo",parent.task_id).success)

    def test_accepted_parent_and_review_decisions_remain_independent(self):
        self._install();parent,p=self._execute_parent_proposal();self._accept_task(parent.task_id)
        with self.assertRaisesRegex(DelegationTransitionError,"accepted_parent"):self._approve(parent,p)
        # A separate parent can reject delegation while its human review remains independently acceptable.
        parent2,p2=self._execute_parent_proposal();self.service.decide_delegation("demo",parent2.task_id,p2["delegation_id"],"rejected",principal=self.operator);self._accept_task(parent2.task_id)

    def test_support_task_is_not_dag_node_and_superseded_plan_blocks_it(self):
        self._install();goal,_,v1=self.approve_activate(dag.plan_json([("a","Parent","work")])) ;task=self.node_tasks(goal,v1)["a"];self.assertTrue(self.service.execute_task("demo",task.state.id).success);p=self.service.get_delegations("demo",task.state.id,principal=self.operator)["delegations"][0];_,link=self.service.decide_delegation("demo",task.state.id,p["delegation_id"],"approved",principal=self.operator)
        self._accept_task(task.state.id);request=self.service.request_plan_replan("demo",goal.goal_id,v1.version_id,"new version",principal=self.operator);self.fake.outputs.append(dag.plan_json([("b","B","new")])) ;proposal=self.service.generate_replan("demo",goal.goal_id,request.request_id,principal=self.operator);_,v2=self.service.decide_plan("demo",goal.goal_id,proposal.plan_id,"approved",principal=self.operator,high_impact_acknowledged=True);self.service.activate_plan("demo",goal.goal_id,v2.version_id,principal=self.operator)
        support=TaskStore(self.project).get_task(link.delegated_task_id).state;self.assertEqual((support.plan_version_id,support.plan_node_id),(v1.version_id,task.state.plan_node_id));self.assertNotIn(link.delegated_task_id,[x.task_id for x in PlanStore(self.project).links(goal.goal_id,v1.version_id)[0]]);out=self.service.execute_task("demo",link.delegated_task_id);self.assertFalse(out.success);self.assertEqual(TaskStore(self.project).get_task(link.delegated_task_id).state.status,TaskStatus.BLOCKED)

    def test_journal_recovers_exact_task_and_quarantines_conflict(self):
        self._install();parent,p=self._execute_parent_proposal();_,link=self._approve(parent,p);journal=FilesystemOperationJournal(self.project);op=next(x for x in journal.scan()[0] if x.subject_id==p["delegation_id"]);(journal.root/op.operation_id/"commit.json").unlink();store=DelegationStore(self.project);(self.project.tasks_dir/parent.task_id/"delegation-links"/f"{p['delegation_id']}.json").unlink();task_root=self.project.tasks_dir/link.delegated_task_id
        for child in task_root.iterdir():child.unlink()
        task_root.rmdir();self.service.reconcile_delegations("demo");self.assertEqual(store.get_link(parent.task_id,p["delegation_id"]).delegated_task_id,link.delegated_task_id);self.assertTrue(TaskStore(self.project).get_task(link.delegated_task_id))
        # Conflicting deterministic task identity is preserved and quarantined.
        (journal.root/op.operation_id/"commit.json").unlink();state=TaskStore(self.project).get_task(link.delegated_task_id).state;state.delegation_id="delegation_conflict";(task_root/"state.json").write_text(json.dumps(state.to_dict()));self.service.reconcile_delegations("demo");self.assertTrue(any(x["record_type"]=="filesystem_operation_ambiguous" for x in self.service.list_issues()))

    def test_journal_reconcile_skips_other_services_in_flight_operations(self):
        # Remote delivery and policy activation write to the same journal and
        # reconcile themselves; an in-flight one is not a delegation conflict (#180).
        from virtuoso.storage.operation_journal import FilesystemOperation
        journal=FilesystemOperationJournal(self.project)
        for kind in ("remote_delivery_push","remote_pr_create","policy_activation"):
            journal.start(FilesystemOperation(1,f"operation_{kind}",kind,f"subject_{kind}",{"kind":kind},"2026-01-01T00:00:00+00:00"))
        self.assertEqual(self.service.reconcile_delegations("demo"),[])
        self.assertFalse([x for x in self.service.list_issues() if x["record_type"]=="filesystem_operation_ambiguous"])
        self.assertTrue(all(x.status=="started" for x in journal.scan()[0]))

    def test_continuation_journal_forward_recovers_exact_handoff(self):
        self._install();parent,p=self._execute_parent_proposal();_,link=self._approve(parent,p);self._run_specialist(link);artifact=self.service.get_task_artifacts("demo",link.delegated_task_id,principal=self.operator)["artifacts"][0];self._accept_task(link.delegated_task_id);self.service.decide_artifact("demo",link.delegated_task_id,artifact["artifact_id"],"accepted",principal=self.operator)
        continuation=self.service.continue_parent_with_delegation("demo",parent.task_id,p["delegation_id"],[artifact["artifact_id"]],principal=self.operator);journal=FilesystemOperationJournal(self.project);operation=next(x for x in journal.scan()[0] if x.subject_id==continuation.continuation_id);(journal.root/operation.operation_id/"commit.json").unlink();handoff_dir=self.project.tasks_dir/parent.task_id/"artifact-handoffs";handoff_path=next(handoff_dir.glob("handoff_*.json"));handoff_id=handoff_path.stem;handoff_path.unlink()
        recovered=self.service.reconcile_delegations("demo");self.assertIn(operation.operation_id,recovered);handoffs=self.service.get_task("demo",parent.task_id).incoming_artifact_handoffs;self.assertEqual([x["handoff_id"] for x in handoffs],[handoff_id]);self.assertEqual(TaskStore(self.project).get_task(parent.task_id).state.attempt,1)

    def test_artifact_quarantine_remediation_web_trace_and_telegram(self):
        self._install();parent,p=self._execute_parent_proposal();issue=self.service.runtime.record_issue(project="demo",path="demo/.ai/tasks/x/artifacts/bad.json",record_type="artifact_metadata",error="<script>bad</script>")
        settings=Settings(repository_root=self.root,projects_root=self.projects,agent_config=self.root/"agents.json",plugin_root=self.root/"plugins",telegram_token="x",allowed_user_id=1);app=create_app(settings=settings,service=self.service);page=self.endpoint(app,"/tasks/{project}/{task_id}/delegations")("demo",parent.task_id);self.assertIn("&lt;research&gt;",page);self.assertNotIn("<research>",page)
        q=self.endpoint(app,"/issues/artifacts")();self.assertIn("&lt;script&gt;bad&lt;/script&gt;",q);before=dict(next(x for x in self.service.list_issues() if x["issue_id"]==issue["issue_id"]));self.endpoint(app,"/issues/artifacts/{issue_id}/acknowledge","POST")(issue["issue_id"],"seen");export=self.endpoint(app,"/issues/artifacts/{issue_id}/export")(issue["issue_id"]);self.assertFalse(export["source_record_mutated"]);after=next(x for x in self.service.list_issues() if x["issue_id"]==issue["issue_id"]);self.assertEqual(before["error"],after["error"])
        text=_format_task(self.service.get_task("demo",parent.task_id).to_dict());self.assertIn("Delegations: 1",text)

    # --- Delegation JSON summary for the desktop (#88 P1-2) ---------------
    def test_delegation_json_summary_tracks_lifecycle_without_raw_state(self):
        self._install();parent,p=self._execute_parent_proposal()
        settings=Settings(repository_root=self.root,projects_root=self.projects,agent_config=self.root/"agents.json",plugin_root=self.root/"plugins",telegram_token="x",allowed_user_id=1)
        app=create_app(settings=settings,service=self.service);view=self.endpoint(app,"/tasks/{project}/{task_id}/delegations.json")
        summary=view("demo",parent.task_id)
        # The desktop asks for this summary only when the task detail counts proposals.
        self.assertEqual(self.endpoint(app,"/tasks/{project}/{task_id}")("demo",parent.task_id)["delegation_proposal_count"],1)
        self.assertTrue(summary["can_decide"]);self.assertTrue(summary["can_continue"]);self.assertEqual(summary["issue_count"],0)
        item=summary["delegations"][0]
        self.assertEqual((item["delegation_id"],item["derived_status"]),(p["delegation_id"],"proposed"))
        self.assertIsNone(item["decision"]);self.assertIsNone(item["specialist_task"]);self.assertEqual(item["artifacts"],[])
        # A deciding operator gets the proposal's editable fields for modify-and-approve (#88).
        editable=item["editable"]
        self.assertEqual((editable["title"],editable["description"],editable["reason"]),(p["title"],p["description"],p["reason"]))
        self.assertEqual(editable["required_capabilities"],p["required_capabilities"]);self.assertEqual(editable["preferred_roles"],p["preferred_roles"])
        self.assertEqual(editable["altered_fields"],[])
        _,link=self._approve(parent,p);self._run_specialist(link)
        item=view("demo",parent.task_id)["delegations"][0]
        self.assertEqual(item["decision"]["decision"],"approved")
        self.assertEqual(item["specialist_task"]["id"],link.delegated_task_id)
        self.assertEqual(item["derived_status"],"awaiting_artifact")
        self.assertEqual(len(item["artifacts"]),1);self.assertTrue(item["artifacts"][0]["fresh"])
        # Only selected fields leave the daemon: no raw task state, contexts or reviews.
        encoded=json.dumps(item)
        for raw in ("execution_contexts","human_reviews","execution_runs","routing_decisions","description","source_fingerprint"):
            self.assertNotIn(raw,encoded)

    def test_delegation_json_editable_fields_are_redacted_bounded_and_gated(self):
        from virtuoso.gateways.web import _delegation_summary_view
        secret="ghp_"+"A"*36
        proposal={"delegation_id":"d1","derived_status":"proposed","title":"T"*400,"description":f"use {secret} here","reason":"ok",
                  "required_capabilities":["research.perform"],"preferred_capabilities":[],"preferred_roles":["researcher"],"expected_artifact_types":["research_summary"]}
        decided=dict(proposal,delegation_id="d2",derived_status="awaiting_artifact")
        view=_delegation_summary_view({"delegations":[proposal,decided]},can_decide=True,can_continue=False)
        editable=view["delegations"][0]["editable"]
        self.assertEqual(len(editable["title"]),300);self.assertNotIn(secret,json.dumps(view))
        self.assertEqual(editable["altered_fields"],["title","description"]);self.assertEqual(editable["reason"],"ok")
        self.assertEqual(editable["preferred_capabilities"],[]);self.assertEqual(editable["expected_artifact_types"],["research_summary"])
        # Decided proposals and operators without the decide right get no editable text.
        self.assertNotIn("editable",view["delegations"][1])
        hidden=_delegation_summary_view({"delegations":[proposal]},can_decide=False,can_continue=False)
        self.assertNotIn("editable",hidden["delegations"][0]);self.assertNotIn("description",json.dumps(hidden))

    def test_delegation_json_maps_refusals_to_http_status(self):
        from unittest.mock import MagicMock,patch
        from fastapi import HTTPException
        from virtuoso.storage.task_store import TaskNotFoundError
        self._install()
        settings=Settings(repository_root=self.root,projects_root=self.projects,agent_config=self.root/"agents.json",plugin_root=self.root/"plugins",telegram_token="x",allowed_user_id=1)
        app=create_app(settings=settings,service=self.service);view=self.endpoint(app,"/tasks/{project}/{task_id}/delegations.json")
        for error,status in ((AuthorizationDenied(MagicMock()),403),(TaskNotFoundError("task_missing"),404),(ValueError("Invalid project name"),400)):
            with self.subTest(status=status):
                with patch.object(self.service,"get_delegations",side_effect=error):
                    with self.assertRaises(HTTPException) as raised:view("demo","task_x")
                self.assertEqual(raised.exception.status_code,status)
                if status==404:self.assertEqual(raised.exception.detail,"Task not found")

    def test_artifacts_json_shows_content_and_decision_state(self):
        self._install();parent,p=self._execute_parent_proposal();_,link=self._approve(parent,p);self._run_specialist(link)
        settings=Settings(repository_root=self.root,projects_root=self.projects,agent_config=self.root/"agents.json",plugin_root=self.root/"plugins",telegram_token="x",allowed_user_id=1)
        app=create_app(settings=settings,service=self.service);view=self.endpoint(app,"/tasks/{project}/{task_id}/artifacts.json")
        result=view("demo",link.delegated_task_id);self.assertTrue(result["can_decide"])
        item=result["artifacts"][0]
        # Before the specialist's review is accepted the artifact is only a draft.
        self.assertEqual((item["derived_status"],item["fresh"],item["decision"]),("draft",True,None))
        self.assertTrue(item["summary"]);self.assertIsInstance(item["payload"],dict)
        encoded=json.dumps(item)
        for raw in ("provenance","content_fingerprint","source_workspace_id","current_validation"):self.assertNotIn(raw,encoded)
        self._accept_task(link.delegated_task_id)
        self.assertEqual(view("demo",link.delegated_task_id)["artifacts"][0]["derived_status"],"validated")
        self.service.decide_artifact("demo",link.delegated_task_id,item["artifact_id"],"accepted",principal=self.operator,reason="tamam")
        item=view("demo",link.delegated_task_id)["artifacts"][0]
        self.assertEqual((item["derived_status"],item["decision"]["decision"],item["decision"]["reason"]),("accepted","accepted","tamam"))

    def test_artifacts_json_maps_refusals_and_bounds_content(self):
        from unittest.mock import MagicMock,patch
        from fastapi import HTTPException
        from virtuoso.storage.task_store import TaskNotFoundError
        self._install()
        settings=Settings(repository_root=self.root,projects_root=self.projects,agent_config=self.root/"agents.json",plugin_root=self.root/"plugins",telegram_token="x",allowed_user_id=1)
        app=create_app(settings=settings,service=self.service);view=self.endpoint(app,"/tasks/{project}/{task_id}/artifacts.json")
        for error,status in ((AuthorizationDenied(MagicMock()),403),(TaskNotFoundError("task_missing"),404),(ValueError("Invalid project name"),400)):
            with self.subTest(status=status):
                with patch.object(self.service,"get_task_artifacts",side_effect=error):
                    with self.assertRaises(HTTPException) as raised:view("demo","task_x")
                self.assertEqual(raised.exception.status_code,status)
        secret="ghp_"+"G"*36
        details={"artifacts":[{"artifact_id":"a1","artifact_type":"generic_note","title":secret,"summary":"s"*9000,"payload":{"body":f"x {secret}","tags":["t"*5000]*80},"derived_status":"validated","fresh":True,"provenance":{"path":"/home/x"},"decision":{"decision":"rejected","principal":"op","reason":secret}}]*30}
        result=web_module._artifact_list_view(details,can_decide=False)
        self.assertNotIn(secret,json.dumps(result));self.assertEqual(len(result["artifacts"]),web_module.ARTIFACT_LIST_LIMIT)
        item=result["artifacts"][0]
        self.assertEqual(len(item["summary"]),web_module.ARTIFACT_SUMMARY_LIMIT)
        self.assertEqual(len(item["payload"]["tags"]),web_module.DELEGATION_LIST_LIMIT)
        self.assertEqual(len(item["payload"]["tags"][0]),web_module.ARTIFACT_ITEM_LIMIT)
        self.assertNotIn("provenance",item);self.assertFalse(result["can_decide"])

    def test_desktop_continuation_choices_match_what_the_daemon_accepts(self):
        # The desktop offers a continuation from the real summary only once it can succeed.
        try:from virtuoso.ui.desktop.main_window import continuation_choices
        except ImportError:self.skipTest("PySide6 is not installed")
        self._install();parent,p=self._execute_parent_proposal();_,link=self._approve(parent,p);self._run_specialist(link)
        settings=Settings(repository_root=self.root,projects_root=self.projects,agent_config=self.root/"agents.json",plugin_root=self.root/"plugins",telegram_token="x",allowed_user_id=1)
        app=create_app(settings=settings,service=self.service);summary=self.endpoint(app,"/tasks/{project}/{task_id}/delegations.json")
        self.assertEqual(continuation_choices(summary("demo",parent.task_id)),[])
        artifact=self.endpoint(app,"/tasks/{project}/{task_id}/artifacts.json")("demo",link.delegated_task_id)["artifacts"][0]
        self._accept_task(link.delegated_task_id)
        self.assertEqual(continuation_choices(summary("demo",parent.task_id)),[])
        self.service.decide_artifact("demo",link.delegated_task_id,artifact["artifact_id"],"accepted",principal=self.operator)
        choices=continuation_choices(summary("demo",parent.task_id))
        self.assertEqual([(c[0],[a[0] for a in c[2]]) for c in choices],[(p["delegation_id"],[artifact["artifact_id"]])])
        # The same form fields the desktop client sends are accepted by the route.
        result=self.endpoint(app,"/tasks/{project}/{task_id}/delegations/{delegation_id}/continuations","POST")("demo",parent.task_id,p["delegation_id"],artifact["artifact_id"],"Bulguları uygula",None)
        self.assertEqual(result["instruction"],"Bulguları uygula")
        self.assertEqual(summary("demo",parent.task_id)["delegations"][0]["continuation_count"],1)

    def test_delegation_summary_view_redacts_and_bounds_agent_text(self):
        secret="ghp_"+"E"*36
        details={"delegations":[{"delegation_id":"d1","derived_status":"proposed","title":"x"*5000,"reason":f"token {secret}","proposed_by_agent":"codex","depth":1,"required_capabilities":["research.perform"]*80,"expected_artifact_types":["research_summary"],"decision":{"decision":"rejected","principal":"op","reason":f"see {secret}","created_at":"t"},"specialist_task":{"id":"t2","status":"succeeded","selected_agent":"claude-code","last_error":secret,"artifacts":[{"artifact_id":"a1","artifact_type":"research_summary","title":secret,"derived_status":"validated","fresh":True,"payload":{"body":secret}}]}}],"continuations":[{"delegation_id":"d1"},{"delegation_id":"other"}],"issues":["bad"]}
        view=web_module._delegation_summary_view(details,can_decide=False,can_continue=False)
        encoded=json.dumps(view);self.assertNotIn(secret,encoded)
        item=view["delegations"][0]
        self.assertEqual(len(item["title"]),web_module.DELEGATION_TEXT_LIMIT)
        self.assertEqual(len(item["required_capabilities"]),web_module.DELEGATION_LIST_LIMIT)
        self.assertEqual(item["specialist_task"]["agent"],"claude-code");self.assertEqual(item["continuation_count"],1)
        self.assertEqual((view["issue_count"],view["can_decide"]),(1,False))
        self.assertNotIn("payload",item["artifacts"][0])

    # --- Artifact manifest contract in the agent prompt (#88) -------------
    def _capture_deliveries(self):
        captured=[];original=self.service.artifact_service.create_execution_context_delivery
        def spy(*args,**kwargs):
            delivery=original(*args,**kwargs);captured.append(delivery);return delivery
        self.service.artifact_service.create_execution_context_delivery=spy
        self.addCleanup(setattr,self.service.artifact_service,"create_execution_context_delivery",original)
        return captured

    def test_support_task_delivery_carries_expected_artifact_types(self):
        self._install("architecture");captured=self._capture_deliveries();parent,p=self._execute_parent_proposal();_,link=self._approve(parent,p);self._run_specialist(link)
        by_task={d.task_id:d for d in captured}
        self.assertEqual(by_task[parent.task_id].expected_artifact_types,())
        self.assertEqual(by_task[link.delegated_task_id].expected_artifact_types,("architecture_decision",))
        self.assertEqual(by_task[link.delegated_task_id].to_dict()["expected_artifact_types"],["architecture_decision"])
        # A delivery without expected types keeps the pre-existing fingerprint formula.
        plain=by_task[parent.task_id]
        self.assertEqual(plain.delivery_fingerprint,canonical_fingerprint({"context_id":plain.context_id,"content_fingerprint":plain.content_fingerprint,"rendered":plain.rendered}))
        support=by_task[link.delegated_task_id]
        self.assertEqual(support.delivery_fingerprint,canonical_fingerprint({"context_id":support.context_id,"content_fingerprint":support.content_fingerprint,"rendered":support.rendered,"expected_artifact_types":["architecture_decision"]}))

    def test_support_task_delivery_fails_closed_without_its_approved_spec(self):
        self._install("architecture");parent,p=self._execute_parent_proposal();_,link=self._approve(parent,p)
        state_path=TaskStore(self.project).get_task(link.delegated_task_id).task_path.parent/"state.json"
        raw=json.loads(state_path.read_text());raw["approved_delegation_spec_id"]="spec_missing";state_path.write_text(json.dumps(raw))
        with self.assertRaises(ArtifactTransitionError) as caught:self.service.artifact_service._expected_artifact_types(self.project,link.delegated_task_id)
        self.assertEqual(str(caught.exception),"delegation_spec_missing")

    def test_prompt_describes_strict_artifact_manifest_only_when_expected(self):
        adapter=ClaudeAdapter("claude","Claude","claude",5);base=dict(schema_version=1,context_id="context_x",task_id="task_x",attempt=1,content_fingerprint="sha256:c",delivery_fingerprint="sha256:d",rendered="Frozen.\n")
        plain=adapter.build_prompt(Path("task.md"),execution_root=Path("."),execution_context=ExecutionContextDelivery(**base))
        self.assertNotIn(".virtuoso-artifacts.json",plain);self.assertIn(".virtuoso-delegations.json",plain)
        prompt=adapter.build_prompt(Path("task.md"),execution_root=Path("."),execution_context=ExecutionContextDelivery(**base,expected_artifact_types=("interface_contract","research_summary")))
        self.assertIn(".virtuoso-artifacts.json",prompt);self.assertIn('{"schema_version":1,"artifacts":[{"type":str,"title":str,"summary":str,"payload":object}]}',prompt)
        self.assertIn('interface_contract: {"interface":str,"inputs":[str],"outputs":[str],"constraints":[str]}',prompt);self.assertIn('research_summary: {"question":str,"findings":[str],"assumptions":[str],"open_questions":[str]}',prompt)
        self.assertLess(prompt.index(".virtuoso-artifacts.json"),prompt.index("--- BEGIN FROZEN EXECUTION CONTEXT ---"))

    def test_artifact_instructions_match_validator_for_every_type(self):
        limits=ArtifactLimits()
        for kind,schema in SCHEMAS.items():
            text=artifact_manifest_instructions([kind.value]);sample={key:("value" if typ is str else ["item"]) for key,typ in schema.items()}
            for key,typ in schema.items():self.assertIn(f'"{key}":{"str" if typ is str else "[str]"}',text)
            parsed=ArtifactValidator().parse_manifest({"schema_version":1,"artifacts":[{"type":kind.value,"title":"t","summary":"s","payload":sample}]},project="demo",task_id="task_x",workspace_id=None,snapshot_commit=None,source_agent="a",provenance={})
            self.assertEqual(parsed[0].artifact_type,kind)
        text=artifact_manifest_instructions(["generic_note"])
        for number in (limits.max_artifacts_per_task,ARTIFACT_TITLE_MAX_CHARS,limits.max_summary_chars,limits.max_item_chars,limits.max_list_items):self.assertIn(str(number),text)
        # The stated title limit is the validator's limit.
        sample={"body":"b","tags":[]}
        ArtifactValidator().parse_manifest({"schema_version":1,"artifacts":[{"type":"generic_note","title":"t"*ARTIFACT_TITLE_MAX_CHARS,"summary":"s","payload":sample}]},project="demo",task_id="task_x",workspace_id=None,snapshot_commit=None,source_agent="a",provenance={})
        with self.assertRaises(ArtifactValidationError):ArtifactValidator().parse_manifest({"schema_version":1,"artifacts":[{"type":"generic_note","title":"t"*(ARTIFACT_TITLE_MAX_CHARS+1),"summary":"s","payload":sample}]},project="demo",task_id="task_x",workspace_id=None,snapshot_commit=None,source_agent="a",provenance={})
        self.assertEqual(artifact_manifest_instructions([]),"");self.assertEqual(artifact_manifest_instructions(["unknown"]),"")
        self.assertEqual(artifact_manifest_instructions(["generic_note","generic_note"]).count("generic_note:"),1)

if __name__=="__main__":unittest.main()
