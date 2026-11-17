"""Human-approved advisory plan and deterministic DAG scheduler boundary."""
import copy
import hashlib
import uuid
from dataclasses import replace
from pathlib import Path
from virtuoso.core.authorization import AuthorizationService, Capability, PrincipalType
from virtuoso.agents.capabilities import requires_workspace_mutation
from virtuoso.core.events import Event
from virtuoso.core.models import ReviewStatus, TaskStatus
from virtuoso.core.outbox import EventOutboxReconciler
from virtuoso.core.redaction import ConservativeContextRedactor
from virtuoso.core.plan_evolution import (
    accepted_snapshot,
    accepted_lineages,
    align_proposal_to_source,
    build_node_actions,
    compare_plans,
    version_fingerprint,
)
from virtuoso.core.plan_critic import (
    PlanCriticContext,
    PlanCriticError,
    PlanCriticResult,
    PlanCriticStatus,
    validate_plan_critic_result,
)
from virtuoso.core.planning import (
    ApprovedPlanVersion,
    Goal,
    GoalStatus,
    PlanDecision,
    PlanDecisionStatus,
    PlanExecutionStatus,
    PlanEdge,
    PlanNodeActionType,
    PlanNodeTaskLink,
    PlanProposal,
    PlanProposalStatus,
    PlannerContext,
    PlannerExecutionError,
    PlannerResultError,
    PlanReplanRequest,
    PlanTransition,
    PlanTransitionStatus,
    canonical_fingerprint,
    parse_plan_output,
    goal_fingerprint,
    epic_id_for,
    node_id_for,
    objective_fingerprint,
    source_request_fingerprint,
    utc_now,
    validate_dag,
    validate_plan_proposal,
)
from virtuoso.planners.registry import PlannerConfigError, PlannerRegistry
from virtuoso.critics.registry import CriticRegistry
from virtuoso.storage.outbox import OutboxRecord, OutboxStore
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.review_store import ReviewStore
from virtuoso.storage.routing_policy import ProjectRoutingPolicyLoader
from virtuoso.storage.task_store import TaskStore

PLAN_GENERATED="plan.generated"; PLAN_FAILED="plan.failed"; PLAN_APPROVED="plan.approved"
PLAN_MODIFIED="plan.modified"; PLAN_REJECTED="plan.rejected"; PLAN_ACTIVATED="plan.activated"
PLAN_COMPLETED="plan.completed"; PLAN_BLOCKED="plan.blocked"
PLAN_CANCELLED="plan.cancelled"
PLAN_CRITIC_SUCCEEDED="plan.critic_succeeded"; PLAN_CRITIC_FAILED="plan.critic_failed"
PLAN_REPLAN_REQUESTED="plan.replan_requested"; PLAN_COMPARISON_CREATED="plan.comparison_created"
PLAN_TRANSITION_APPROVED="plan.transition_approved"; PLAN_TRANSITION_ACTIVATED="plan.transition_activated"; PLAN_TRANSITION_BLOCKED="plan.transition_blocked"
PLAN_EVENTS=(PLAN_GENERATED,PLAN_FAILED,PLAN_APPROVED,PLAN_MODIFIED,PLAN_REJECTED,PLAN_ACTIVATED,PLAN_COMPLETED,PLAN_BLOCKED,PLAN_CANCELLED,PLAN_REPLAN_REQUESTED,PLAN_COMPARISON_CREATED,PLAN_TRANSITION_APPROVED,PLAN_TRANSITION_ACTIVATED,PLAN_TRANSITION_BLOCKED,PLAN_CRITIC_SUCCEEDED,PLAN_CRITIC_FAILED)

class InvalidPlanTransition(ValueError): pass


def _rebind_schema_v2_ids(proposal,plan_id,context):
    epic_ids={item.epic_id:epic_id_for(plan_id,item.epic_key) for item in proposal.epics}
    replan_ids=dict(context.replan_node_ids)
    node_ids={item.node_id:replan_ids.get(item.node_key) or node_id_for(plan_id,item.node_key) for item in proposal.nodes}
    if len(set(epic_ids.values()))!=len(epic_ids) or len(set(node_ids.values()))!=len(node_ids):
        raise PlannerResultError("Plan identity derivation collision")
    return replace(
        proposal,plan_id=plan_id,
        epics=tuple(replace(item,epic_id=epic_ids[item.epic_id]) for item in proposal.epics),
        nodes=tuple(replace(item,node_id=node_ids[item.node_id],epic_id=epic_ids[item.epic_id]) for item in proposal.nodes),
        edges=tuple(PlanEdge(node_ids[item.from_node],node_ids[item.to_node],item.edge_type) for item in proposal.edges),
    )


class PlanService:
    def __init__(self,*,projects_root:Path,agent_registry,planner_registry:PlannerRegistry,
                 authorization:AuthorizationService,dispatcher_factory,event_retry_seconds=30,policy_service=None,
                 validation_profile=None,critic_registry=None):
        self.projects_root=Path(projects_root); self.agent_registry=agent_registry
        self.planner_registry=planner_registry; self.authorization=authorization
        self.critic_registry=critic_registry or CriticRegistry()
        self.dispatcher_factory=dispatcher_factory; self.event_retry_seconds=event_retry_seconds; self.policy_service=policy_service
        self.validation_profile_name=validation_profile.name if validation_profile else None
        self.validation_expectations=tuple(sorted({validation_profile.name,*[item.name for item in validation_profile.checks]})) if validation_profile else ()
        self.validation_profile_fingerprint=validation_profile.fingerprint if validation_profile else canonical_fingerprint({"validation_profile":None})
    def planner_names(self): return self.planner_registry.keys()
    def list_goals(self,project_name):
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project)
        goals,issues=store.scan_goals(); nested=store.scan_issues()
        known={(str(item.path),item.record_type,item.error) for item in issues}
        issues.extend(item for item in nested if (str(item.path),item.record_type,item.error) not in known)
        return goals,issues
    def create_goal(self,project_name,title,description,*,principal):
        self.authorization.require(principal,Capability.PLAN_GENERATE,project_name)
        if not isinstance(title,str) or not title.strip() or len(title)>300: raise ValueError("Goal title is invalid")
        if not isinstance(description,str) or not description.strip() or len(description)>32000: raise ValueError("Goal description is invalid")
        project=ProjectStore.from_name(self.projects_root,project_name)
        created_at=utc_now(); request=description.strip()
        goal=Goal(2,f"goal_{uuid.uuid4().hex}",project_name,title.strip(),request,principal.principal_id,created_at,
                  GoalStatus.OPEN,request,source_request_fingerprint(request),1,created_at)
        return PlanStore(project).create_goal(goal)
    def generate(self,project_name,goal_id,*,principal,planner_name=None):
        self.authorization.require(principal,Capability.PLAN_GENERATE,project_name)
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project); goal=store.get_goal(goal_id)
        definition=self.planner_registry.definition(planner_name); context=self._context(project,goal,definition)
        try:
            proposal=self.planner_registry.get(planner_name).plan(context)
            proposal=self._validate_generated_proposal(proposal,context,definition)
            event=PLAN_GENERATED
        except (PlannerConfigError,PlannerExecutionError,PlannerResultError,OSError,TypeError,ValueError) as error:
            proposal=PlanProposal.failed(context,definition.name,definition.version,error); event=PLAN_FAILED
        store.create_proposal(proposal); self._audit(project,event,proposal.event_id,goal_id,{"plan_id":proposal.plan_id,"status":proposal.status.value,"planner":proposal.planner,"principal_id":principal.principal_id})
        if proposal.status==PlanProposalStatus.GENERATED and self.critic_registry.default_critic:
            try:self.review(project_name,goal_id,proposal.plan_id,principal=principal)
            except (OSError,ValueError,TypeError):pass
        return proposal
    def request_replan(self,project_name,goal_id,source_version_id,reason,*,principal):
        self.authorization.require(principal,Capability.PLAN_DECIDE,project_name)
        if self.policy_service:
            self.policy_service.require(project_name,"planning.allow_replanning")
            self.policy_service.require(project_name,"replan.replanning_enabled")
        if not isinstance(reason,str) or not reason.strip() or len(reason)>2000:
            raise ValueError("Re-plan reason is invalid")
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project)
        with store.operation_lock(goal_id):
            version=store.get_version(goal_id,source_version_id); execution=store.get_execution(goal_id,source_version_id)
            versions,issues=store.versions(goal_id)
            if issues or not versions or max(versions,key=lambda item:item.version).version_id!=source_version_id:
                raise InvalidPlanTransition("replan_source_not_current")
            if execution.status not in {PlanExecutionStatus.APPROVED,PlanExecutionStatus.ACTIVE,PlanExecutionStatus.BLOCKED,PlanExecutionStatus.COMPLETED,PlanExecutionStatus.CANCELLED}:
                raise InvalidPlanTransition("replan_source_state_not_allowed")
            request=PlanReplanRequest(1,f"replan_{uuid.uuid4().hex}",goal_id,source_version_id,principal.principal_id,reason.strip(),utc_now(),version_fingerprint(version))
            store.create_replan_request(request)
        self._durable(project,PLAN_REPLAN_REQUESTED,f"event_{uuid.uuid4().hex}",goal_id,source_version_id,principal.principal_id,{"goal_id":goal_id,"source_version":source_version_id,"request_id":request.request_id,"reason":request.reason})
        return request
    def generate_replan(self,project_name,goal_id,request_id,*,principal,planner_name=None):
        self.authorization.require(principal,Capability.PLAN_GENERATE,project_name)
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project)
        request=store.get_replan_request(goal_id,request_id); source=store.get_version(goal_id,request.source_plan_version)
        if request.source_fingerprint!=version_fingerprint(source): raise InvalidPlanTransition("replan_source_fingerprint_mismatch")
        definition=self.planner_registry.definition(planner_name)
        context=self._replan_context(project,store.get_goal(goal_id),source,request,definition)
        try:
            proposal=self.planner_registry.get(planner_name).plan(context)
            proposal=self._validate_generated_proposal(proposal,context,definition)
            proposal=align_proposal_to_source(proposal,source)
            proposal=replace(proposal,source_plan_version=source.version_id,replan_reason=request.reason,replan_request_id=request.request_id)
            proposal=self._validate_generated_proposal(proposal,context,definition)
            event=PLAN_GENERATED
        except (PlannerConfigError,PlannerExecutionError,PlannerResultError,OSError,TypeError,ValueError) as error:
            proposal=PlanProposal.failed(context,definition.name,definition.version,error)
            proposal=replace(proposal,source_plan_version=source.version_id,replan_reason=request.reason,replan_request_id=request.request_id)
            event=PLAN_FAILED
        store.create_proposal(proposal); self._audit(project,event,proposal.event_id,goal_id,{"plan_id":proposal.plan_id,"status":proposal.status.value,"planner":proposal.planner,"principal_id":principal.principal_id,"replan_request_id":request_id})
        if proposal.status==PlanProposalStatus.GENERATED and self.critic_registry.default_critic:
            try:self.review(project_name,goal_id,proposal.plan_id,principal=principal)
            except (OSError,ValueError,TypeError):pass
        if proposal.status==PlanProposalStatus.GENERATED:
            self.compare(project_name,goal_id,proposal.plan_id,principal=principal)
        return proposal
    def compare(self,project_name,goal_id,plan_id,*,principal):
        self.authorization.require(principal,Capability.PLAN_READ,project_name)
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project); proposal=store.get_proposal(goal_id,plan_id)
        if not proposal.source_plan_version: raise InvalidPlanTransition("proposal_is_not_replan")
        source=store.get_version(goal_id,proposal.source_plan_version)
        comparison=compare_plans(source,proposal,accepted_lineages(project,store,source)); store.create_comparison(comparison)
        self._durable(project,PLAN_COMPARISON_CREATED,f"event_{uuid.uuid4().hex}",goal_id,source.version_id,principal.principal_id,{"comparison_id":comparison.comparison_id,"plan_id":plan_id,"impact":comparison.impact.value})
        return comparison
    def critic_names(self): return self.critic_registry.keys()
    def critic_context(self,project_name,goal_id,plan_id):
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project)
        goal=store.get_goal(goal_id); proposal=store.get_proposal(goal_id,plan_id)
        if proposal.schema_version!=2 or proposal.status!=PlanProposalStatus.GENERATED:
            raise InvalidPlanTransition("critic_requires_generated_schema_v2_proposal")
        return self._critic_context(project,goal,proposal)
    def review(self,project_name,goal_id,plan_id,*,principal,critic_name=None):
        self.authorization.require(principal,Capability.PLAN_GENERATE,project_name)
        if principal.principal_type!=PrincipalType.OPERATOR:
            raise InvalidPlanTransition("plan_critic_operator_required")
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project)
        proposal=store.get_proposal(goal_id,plan_id); context=self.critic_context(project_name,goal_id,plan_id)
        definition=self.critic_registry.definition(critic_name)
        try:
            result=self.critic_registry.get(critic_name).review(context)
            validate_plan_critic_result(
                result,context,max_findings=definition.max_findings,
                max_summary_chars=definition.max_summary_chars,
                max_finding_chars=definition.max_finding_chars,
                max_output_bytes=definition.max_output_bytes,
            )
            if (result.provider_identity,result.provider_version)!=(definition.name,definition.version):
                raise PlanCriticError("critic_provider_identity_mismatch")
        except Exception as error:
            result=PlanCriticResult.failed(context,definition.name,definition.version,error)
        store.create_critic_result(result)
        event=PLAN_CRITIC_SUCCEEDED if result.status==PlanCriticStatus.SUCCEEDED else PLAN_CRITIC_FAILED
        self._audit(project,event,f"event_{uuid.uuid4().hex}",goal_id,{"goal_id":goal_id,"plan_id":proposal.plan_id,"critic_id":result.critic_id,"critic":definition.name,"status":result.status.value,"principal_id":principal.principal_id})
        return result
    def decide(self,project_name,goal_id,plan_id,decision,*,principal,reason="",modified_output=None,high_impact_acknowledged=False):
        self.authorization.require(principal,Capability.PLAN_DECIDE,project_name)
        if principal.principal_type!=PrincipalType.OPERATOR:
            raise InvalidPlanTransition("plan_decision_operator_required")
        try: selected=PlanDecisionStatus(decision)
        except ValueError as error: raise ValueError("Plan decision is invalid") from error
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project)
        approval=selected in {PlanDecisionStatus.APPROVED,PlanDecisionStatus.MODIFIED}
        policy=self.policy_service.resolve(project_name) if self.policy_service and approval else None
        with store.operation_lock(goal_id):
            goal=store.get_goal(goal_id); proposal=store.get_proposal(goal_id,plan_id)
            if proposal.status!=PlanProposalStatus.GENERATED: raise InvalidPlanTransition("Only generated plans can be decided")
            decisions,decision_issues=store.decisions(goal_id)
            if decision_issues: raise InvalidPlanTransition("plan_decision_history_corrupt")
            if any(item.plan_id==plan_id for item in decisions): raise InvalidPlanTransition("Plan already decided")
            definition=None; proposal_context=None
            if approval:
                definition=self.planner_registry.definition(proposal.planner)
                proposal_context=(
                    self._replan_context(project,goal,store.get_version(goal_id,proposal.source_plan_version),store.get_replan_request(goal_id,proposal.replan_request_id),definition)
                    if proposal.source_plan_version else self._context(project,goal,definition)
                )
                expected_fingerprint=proposal_context.source_fingerprint
                if proposal.schema_version==2:
                    try: proposal=self._validate_generated_proposal(proposal,proposal_context,definition)
                    except PlannerResultError as error: raise InvalidPlanTransition(str(error)) from error
                elif proposal.source_fingerprint!=expected_fingerprint: raise InvalidPlanTransition("plan_proposal_stale")
            version=None; transition=None; comparison=None
            if approval:
                nodes,edges,epics,summary=proposal.nodes,proposal.edges,proposal.epics,proposal.summary
                approved_planner,approved_planner_version=proposal.planner,proposal.planner_version
                confidence,quality_warnings=proposal.confidence,proposal.quality_warnings
                if selected==PlanDecisionStatus.MODIFIED:
                    if not modified_output: raise ValueError("Modified approval requires plan JSON")
                    schema_v2=proposal.schema_version==2
                    parsed=parse_plan_output(
                        modified_output,proposal_context,planner="operator",planner_version="human",
                        max_nodes=proposal_context.max_nodes if schema_v2 else 100,  # pyright: ignore[reportOptionalMemberAccess]  # baseline: see quality report
                        max_edges=proposal_context.max_edges if schema_v2 else 1000,  # pyright: ignore[reportOptionalMemberAccess]  # baseline: see quality report
                        max_node_description_chars=definition.max_node_description_chars if schema_v2 else 20000,  # pyright: ignore[reportOptionalMemberAccess]  # baseline: see quality report
                        max_plan_bytes=definition.max_plan_bytes if schema_v2 else 2*1024*1024,  # pyright: ignore[reportOptionalMemberAccess]  # baseline: see quality report
                    )
                    if parsed.schema_version!=proposal.schema_version: raise InvalidPlanTransition("modified_plan_schema_mismatch")
                    if schema_v2:
                        parsed=_rebind_schema_v2_ids(parsed,proposal.plan_id,proposal_context)
                    if proposal.source_plan_version:
                        parsed=align_proposal_to_source(parsed,store.get_version(goal_id,proposal.source_plan_version))
                    if schema_v2:
                        parsed=validate_plan_proposal(
                            parsed,proposal_context,planner="operator",planner_version="human",
                            max_nodes=proposal_context.max_nodes,max_edges=proposal_context.max_edges,  # pyright: ignore[reportOptionalMemberAccess]  # baseline: see quality report
                            max_node_description_chars=definition.max_node_description_chars,  # pyright: ignore[reportOptionalMemberAccess]  # baseline: see quality report
                            max_plan_bytes=definition.max_plan_bytes,  # pyright: ignore[reportOptionalMemberAccess]  # baseline: see quality report
                        )
                    nodes,edges,epics,summary=parsed.nodes,parsed.edges,parsed.epics,parsed.summary
                    approved_planner,approved_planner_version=parsed.planner,parsed.planner_version
                    confidence,quality_warnings=parsed.confidence,parsed.quality_warnings
                validate_dag(nodes,edges)
                if policy and len(nodes)>policy.rules.planning.max_plan_nodes:raise InvalidPlanTransition("plan_node_limit_exceeded_by_project_policy")
                if policy and policy.rules.planning.require_plan_critic and proposal.schema_version==2:
                    approved_shape=replace(proposal,nodes=nodes,edges=edges,epics=epics,summary=summary,confidence=confidence,quality_warnings=quality_warnings)
                    critic_context=self._critic_context(project,goal,approved_shape)
                    critic_results,critic_issues=store.critic_results(goal_id)
                    if critic_issues:
                        raise InvalidPlanTransition("plan_critic_evidence_corrupt")
                    if not any(
                        item.plan_id==plan_id
                        and item.status==PlanCriticStatus.SUCCEEDED
                        and item.input_fingerprint==critic_context.input_fingerprint
                        for item in critic_results
                    ):
                        raise InvalidPlanTransition("current_plan_critic_required")
                versions,_=store.versions(goal_id); current=max(versions,key=lambda x:x.version,default=None)
                if current and not proposal.source_plan_version:
                    raise InvalidPlanTransition("replan_request_required")
                if current and proposal.source_plan_version:
                    if current.version_id!=proposal.source_plan_version:
                        raise InvalidPlanTransition("replan_source_not_current")
                    request=store.get_replan_request(goal_id,proposal.replan_request_id)
                    if request.source_plan_version!=current.version_id or request.source_fingerprint!=version_fingerprint(current):
                        raise InvalidPlanTransition("replan_request_stale")
                    final_proposal=replace(proposal,nodes=nodes,edges=edges,epics=epics,summary=summary)
                    comparison=compare_plans(current,final_proposal,accepted_lineages(project,store,current))
                    store.create_comparison(comparison)
                    require_ack=policy.rules.replan.accepted_node_change_requires_ack if policy else True
                    if comparison.accepted_node_changes and require_ack and not high_impact_acknowledged:
                        raise InvalidPlanTransition("accepted_node_change_acknowledgement_required")
                elif current:
                    current_execution = store.get_execution(
                        goal_id, current.version_id
                    )
                    if current_execution.status in {
                        PlanExecutionStatus.APPROVED,
                        PlanExecutionStatus.ACTIVE,
                    }:
                        raise InvalidPlanTransition("active_plan_not_settled")
                version=ApprovedPlanVersion(proposal.schema_version,f"plan_version_{uuid.uuid4().hex}",goal_id,project_name,plan_id,
                    (current.version+1 if current else 1),(current.version_id if current else None),selected,summary,nodes,edges,
                    principal.principal_id,str(reason)[:2000],utc_now(),f"event_{uuid.uuid4().hex}",
                    policy.policy_id if policy else None,policy.version if policy else None,
                    policy.fingerprint if policy else proposal.workflow_policy_fingerprint,
                    copy.deepcopy(epics),proposal.objective_revision,proposal.objective_fingerprint,
                    proposal.routing_policy_fingerprint,proposal.workflow_policy_fingerprint,
                    proposal.validation_profile_fingerprint,proposal.planner_context_fingerprint,
                    approved_planner,approved_planner_version,confidence,copy.deepcopy(quality_warnings))
                version=replace(version,nodes=copy.deepcopy(nodes),edges=copy.deepcopy(edges))
                store.create_version(version)
                if current is None: store.update_goal(replace(goal,status=GoalStatus.OPEN,updated_at=utc_now() if goal.schema_version==2 else goal.updated_at))
                if current:
                    actions=build_node_actions(project,store,current,nodes,edges)
                    transition=PlanTransition(1,f"transition_{uuid.uuid4().hex}",goal_id,current.version_id,version.version_id,comparison.comparison_id,actions,principal.principal_id,utc_now(),PlanTransitionStatus.APPROVED,bool(high_impact_acknowledged),event_id=f"event_{uuid.uuid4().hex}")  # pyright: ignore[reportOptionalMemberAccess]  # baseline: see quality report
                    store.create_transition(transition)
            record=PlanDecision(1,f"decision_{uuid.uuid4().hex}",goal_id,plan_id,project_name,selected,principal.principal_id,utc_now(),str(reason)[:2000],version.version_id if version else None,f"event_{uuid.uuid4().hex}")
            store.create_decision(record)
        event={PlanDecisionStatus.APPROVED:PLAN_APPROVED,PlanDecisionStatus.MODIFIED:PLAN_MODIFIED,PlanDecisionStatus.REJECTED:PLAN_REJECTED}[selected]
        if version: self._durable(project,event,version.event_id,goal_id,version.version_id,principal.principal_id,{"goal_id":goal_id,"plan_id":plan_id,"version_id":version.version_id,"version":version.version,"principal_id":principal.principal_id})
        else: self._audit(project,event,record.event_id,goal_id,{"goal_id":goal_id,"plan_id":plan_id,"principal_id":principal.principal_id})
        if comparison: self._durable(project,PLAN_COMPARISON_CREATED,f"event_{uuid.uuid4().hex}",goal_id,version.version_id,principal.principal_id,{"comparison_id":comparison.comparison_id,"plan_id":plan_id,"impact":comparison.impact.value,"final_approval":True})  # pyright: ignore[reportOptionalMemberAccess]  # baseline: see quality report
        if transition: self._durable(project,PLAN_TRANSITION_APPROVED,transition.event_id,goal_id,version.version_id,principal.principal_id,{"transition_id":transition.transition_id,"from_version":transition.from_version,"to_version":transition.to_version,"comparison_id":transition.comparison_id})  # pyright: ignore[reportOptionalMemberAccess]  # baseline: see quality report
        return record,version
    def activate(self,project_name,goal_id,version_id,*,principal):
        self.authorization.require(principal,Capability.PLAN_EXECUTE,project_name)
        if principal.principal_type!=PrincipalType.OPERATOR:
            raise InvalidPlanTransition("plan_activation_operator_required")
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project)
        with store.operation_lock(goal_id):
            version=store.get_version(goal_id,version_id); execution=store.get_execution(goal_id,version_id)
            if execution.status==PlanExecutionStatus.COMPLETED: return execution
            transition,transition_issues=store.transition_for_version(goal_id,version_id)
            if transition_issues: raise InvalidPlanTransition("plan_transition_history_corrupt")
            if transition and transition.status==PlanTransitionStatus.ACTIVATED:
                return execution
            if execution.status not in {PlanExecutionStatus.APPROVED,PlanExecutionStatus.ACTIVE,PlanExecutionStatus.BLOCKED}:
                raise InvalidPlanTransition("plan_version_not_activatable")
            if transition:
                blocking=self._activation_blocker(project,store,goal_id,transition.from_version)
                if blocking:
                    blocked=replace(transition,status=PlanTransitionStatus.BLOCKED,blocked_reason=blocking,event_id=f"event_{uuid.uuid4().hex}")
                    store.update_transition(blocked)
                    self._durable(project,PLAN_TRANSITION_BLOCKED,blocked.event_id,goal_id,version_id,principal.principal_id,{"transition_id":blocked.transition_id,"reason":blocking})
                    raise InvalidPlanTransition(blocking)
            self._materialize(project,store,version,transition=transition)
            if transition:
                self._supersede_source(project,store,goal_id,transition.from_version)
                self._invalidate_old_publish_records(store,goal_id,version_id)
            execution=replace(execution,status=PlanExecutionStatus.ACTIVE,activated_at=execution.activated_at or utc_now(),failure_reason=None)
            store.update_execution(execution); active_goal=store.get_goal(goal_id)
            store.update_goal(replace(active_goal,status=GoalStatus.ACTIVE,updated_at=utc_now() if active_goal.schema_version==2 else active_goal.updated_at))
            if transition:
                transition=store.update_transition(replace(transition,status=PlanTransitionStatus.ACTIVATED,activated_at=transition.activated_at or utc_now(),blocked_reason=None,event_id=f"event_{uuid.uuid4().hex}"))
        if transition:
            self._durable(project,PLAN_TRANSITION_ACTIVATED,transition.event_id,goal_id,version_id,principal.principal_id,{"transition_id":transition.transition_id,"from_version":transition.from_version,"to_version":transition.to_version})
        else:self._audit(project,PLAN_ACTIVATED,f"event_{uuid.uuid4().hex}",goal_id,{"version_id":version_id,"principal_id":principal.principal_id})
        return self.reconcile_version(project_name,goal_id,version_id)
    def reconcile_project(self,project_name):
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project); results=[]
        goals,issues=store.scan_goals()
        for goal in goals:
            self._reconcile_approval_records(project, store, goal.goal_id)
            versions,_=store.versions(goal.goal_id)
            for version in versions:
                execution=store.get_execution(goal.goal_id,version.version_id)
                if execution.status in {PlanExecutionStatus.ACTIVE,PlanExecutionStatus.BLOCKED}: results.append(self.reconcile_version(project_name,goal.goal_id,version.version_id))
        return results

    def _reconcile_approval_records(self, project, store, goal_id):
        """Repair exact append-only approval links from an immutable version.

        A version is authoritative evidence that the human approval completed.
        This never invents approval for a proposal without an approved version.
        """
        with store.operation_lock(goal_id):
            versions, version_issues = store.versions(goal_id)
            decisions, decision_issues = store.decisions(goal_id)
            transitions, transition_issues = store.transitions(goal_id)
            if version_issues or decision_issues or transition_issues:
                return
            decision_versions = {item.version_id for item in decisions if item.version_id}
            transition_versions = {item.to_version for item in transitions}
            for version in sorted(versions, key=lambda item: item.version):
                store.ensure_execution(version)
                proposal = store.get_proposal(goal_id, version.source_plan_id)
                if version.parent_version_id and version.version_id not in transition_versions:
                    source = store.get_version(goal_id, version.parent_version_id)
                    final_proposal = replace(
                        proposal,
                        nodes=version.nodes,
                        edges=version.edges,
                        summary=version.summary,
                    )
                    comparison = compare_plans(
                        source,
                        final_proposal,
                        accepted_lineages(project, store, source),
                    )
                    comparison = replace(
                        comparison,
                        comparison_id=(
                            "comparison_reconciled_"
                            + hashlib.sha256(version.version_id.encode()).hexdigest()[:24]
                        ),
                        created_at=version.approved_at,
                    )
                    try:
                        store.create_comparison(comparison)
                    except FileExistsError:
                        existing = store.get_comparison(goal_id, comparison.comparison_id)
                        if existing.to_dict() != comparison.to_dict():
                            raise InvalidPlanTransition("plan_approval_reconciliation_ambiguous")
                    actions = build_node_actions(
                        project, store, source, version.nodes, version.edges
                    )
                    transition = PlanTransition(
                        1,
                        "transition_reconciled_"
                        + hashlib.sha256(version.version_id.encode()).hexdigest()[:24],
                        goal_id,
                        source.version_id,
                        version.version_id,
                        comparison.comparison_id,
                        actions,
                        version.decided_by,
                        version.approved_at,
                        PlanTransitionStatus.APPROVED,
                        bool(comparison.accepted_node_changes),
                        event_id="event_reconciled_"
                        + hashlib.sha256((version.version_id + ":transition").encode()).hexdigest()[:24],
                    )
                    store.create_transition(transition)
                    transition_versions.add(version.version_id)
                if version.version_id not in decision_versions:
                    decision = PlanDecision(
                        1,
                        "decision_reconciled_"
                        + hashlib.sha256(version.version_id.encode()).hexdigest()[:24],
                        goal_id,
                        version.source_plan_id,
                        version.project,
                        version.decision,
                        version.decided_by,
                        version.approved_at,
                        version.decision_reason,
                        version.version_id,
                        "event_reconciled_"
                        + hashlib.sha256((version.version_id + ":decision").encode()).hexdigest()[:24],
                    )
                    store.create_decision(decision)
                    decision_versions.add(version.version_id)
    def cancel(self,project_name,goal_id,version_id,*,principal):
        self.authorization.require(principal,Capability.PLAN_EXECUTE,project_name)
        if principal.principal_type!=PrincipalType.OPERATOR:
            raise InvalidPlanTransition("plan_cancel_operator_required")
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project)
        with store.operation_lock(goal_id):
            store.get_version(goal_id,version_id); execution=store.get_execution(goal_id,version_id)
            if execution.status==PlanExecutionStatus.CANCELLED:return execution
            if execution.status in {PlanExecutionStatus.COMPLETED,PlanExecutionStatus.SUPERSEDED}:raise InvalidPlanTransition("settled_plan_cannot_be_cancelled")
            tasks=TaskStore(project); links,_=store.links(goal_id,version_id)
            states=[tasks.get_task(item.task_id).state for item in links]
            if any(item.status in {TaskStatus.RUNNING,TaskStatus.CANCEL_REQUESTED,TaskStatus.RETRY_WAIT} for item in states):raise InvalidPlanTransition("plan_has_active_nodes")
            for item in states:
                if item.status in {TaskStatus.QUEUED,TaskStatus.BLOCKED}:tasks.mark_dependency_blocked(item.id,"plan_cancelled")
            event_id=execution.terminal_event_id or f"event_{uuid.uuid4().hex}"
            cancelled=replace(execution,status=PlanExecutionStatus.CANCELLED,completed_at=utc_now(),failure_reason="plan_cancelled",terminal_event_id=event_id,cancelled_by=principal.principal_id,cancelled_at=utc_now())
            store.update_execution(cancelled); cancelled_goal=store.get_goal(goal_id)
            store.update_goal(replace(cancelled_goal,status=GoalStatus.CANCELLED,updated_at=utc_now() if cancelled_goal.schema_version==2 else cancelled_goal.updated_at))
        self._durable(project,PLAN_CANCELLED,event_id,goal_id,version_id,principal.principal_id,{"goal_id":goal_id,"version_id":version_id,"result":"cancelled","principal_id":principal.principal_id})
        return cancelled
    def reconcile_version(self,project_name,goal_id,version_id):
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project)
        with store.operation_lock(goal_id):
            version=store.get_version(goal_id,version_id); execution=store.get_execution(goal_id,version_id)
            if execution.status not in {PlanExecutionStatus.ACTIVE,PlanExecutionStatus.BLOCKED}:
                return execution
            transition,_=store.transition_for_version(goal_id,version_id)
            integrity_error=None
            try:
                self._materialize(project,store,version,transition=transition)
                tasks,links=self._validated_links(project,store,version)
            except (OSError,ValueError,KeyError,TypeError) as error:
                integrity_error=str(error) or "plan_scheduler_integrity_failure"
            blocked_reason=None
            states={}
            if integrity_error is None:
                states={
                    node.node_id:self._node_state(project,tasks.get_task(links[node.node_id].task_id).state)
                    for node in version.nodes
                }
                incoming={node.node_id:[] for node in version.nodes}
                for edge in version.edges: incoming[edge.to_node].append(edge.from_node)
                policy=self.policy_service.resolve(project_name) if self.policy_service else None
                allow_parallel=bool(policy and policy.rules.planning.allow_parallel_nodes)
                parallel_limit=policy.rules.execution.max_parallel_tasks if allow_parallel else 1  # pyright: ignore[reportOptionalMemberAccess]  # baseline: see quality report
                active_states={"ready","running","retry_wait","cancel_requested","review_pending"}
                release_capacity=max(0,parallel_limit-sum(value in active_states for value in states.values()))
                permanent={"rejected","failed","blocked","cancelled"}
                ordered=sorted(version.nodes,key=lambda item:(-item.priority,item.node_key,item.node_id))
                for node in ordered:
                    task=tasks.get_task(links[node.node_id].task_id)
                    dependencies=incoming[node.node_id]
                    if any(states[item] in permanent for item in dependencies):
                        tasks.mark_dependency_blocked(task.state.id,"dependency_blocked")
                        states[node.node_id]="blocked"
                        blocked_reason="dependency_blocked"
                        continue
                    if (
                        release_capacity>0
                        and all(states[item]=="accepted" for item in dependencies)
                        and task.state.status==TaskStatus.BLOCKED
                        and task.state.dependency_state in {"waiting","blocked"}
                    ):
                        tasks.release_dependency_task(task.state.id)
                        states[node.node_id]="ready"
                        release_capacity-=1
                states={
                    node.node_id:self._node_state(project,tasks.get_task(links[node.node_id].task_id).state)
                    for node in version.nodes
                }
            if integrity_error is not None:
                new_status=PlanExecutionStatus.BLOCKED; reason=integrity_error
            elif states and all(value=="accepted" for value in states.values()):
                new_status=PlanExecutionStatus.COMPLETED; reason=None
            elif blocked_reason or any(value in {"rejected","failed","blocked","cancelled"} for value in states.values()):
                new_status=PlanExecutionStatus.BLOCKED; reason=blocked_reason or "plan_node_blocked"
            else:
                new_status=PlanExecutionStatus.ACTIVE; reason=None
            terminal_changed=new_status in {PlanExecutionStatus.COMPLETED,PlanExecutionStatus.BLOCKED} and execution.status!=new_status
            event_id=(
                execution.terminal_event_id
                if new_status in {PlanExecutionStatus.COMPLETED,PlanExecutionStatus.BLOCKED} and execution.status==new_status
                else f"event_{uuid.uuid4().hex}" if terminal_changed
                else None
            )
            execution=replace(execution,status=new_status,completed_at=(utc_now() if new_status==PlanExecutionStatus.COMPLETED else execution.completed_at),failure_reason=reason,terminal_event_id=event_id)
            store.update_execution(execution)
            if new_status==PlanExecutionStatus.COMPLETED and transition and transition.status==PlanTransitionStatus.ACTIVATED:
                store.update_transition(replace(transition,status=PlanTransitionStatus.COMPLETED,completed_at=utc_now()))
            goal=store.get_goal(goal_id); goal_status=GoalStatus.COMPLETED if new_status==PlanExecutionStatus.COMPLETED else GoalStatus.BLOCKED if new_status==PlanExecutionStatus.BLOCKED else GoalStatus.ACTIVE
            store.update_goal(replace(goal,status=goal_status,updated_at=utc_now() if goal.schema_version==2 else goal.updated_at))
        if terminal_changed: self._durable(project,PLAN_COMPLETED if new_status==PlanExecutionStatus.COMPLETED else PLAN_BLOCKED,event_id,goal_id,version_id,"service:plan-scheduler",{"goal_id":goal_id,"version_id":version_id,"result":new_status.value,"reason":reason})
        return execution
    def dependency_context(self,project_name,task_state):
        if not task_state.plan_version_id: return (),()
        project,store,version,tasks,links=self._plan_task_context(project_name,task_state)
        incoming={node.node_id:[] for node in version.nodes}
        for edge in version.edges: incoming[edge.to_node].append(edge.from_node)
        if task_state.plan_node_id not in incoming: raise InvalidPlanTransition("plan_node_not_in_version")
        ancestors=set()
        def visit(node):
            for parent in incoming[node]: ancestors.add(parent); visit(parent)
        visit(task_state.plan_node_id)
        order=[item for item in self._topological(version) if item in ancestors]; snapshots=[]
        for node_id in order:
            link=links.get(node_id)
            if link is None: raise InvalidPlanTransition("plan_node_linkage_incomplete")
            snapshot=accepted_snapshot(project,link.task_id)
            if snapshot is None: raise InvalidPlanTransition("dependency_not_accepted_or_snapshot_invalid")
            dependency=tasks.get_task(link.task_id).state
            if link.reused_task_id:
                recorded=link.accepted_snapshot or {}
                if link.reused_task_id!=link.task_id or any(recorded.get(key)!=snapshot.get(key) for key in ("review_id","workspace_id","snapshot_commit","base_revision")):
                    raise InvalidPlanTransition("reused_dependency_snapshot_invalid")
            elif (dependency.goal_id,dependency.plan_id,dependency.plan_version_id,dependency.plan_version,dependency.plan_node_id)!=(version.goal_id,version.source_plan_id,version.version_id,version.version,node_id):
                raise InvalidPlanTransition("dependency_plan_linkage_mismatch")
            snapshots.append(snapshot["snapshot_commit"])
        return tuple(snapshots),tuple(order)

    def _plan_task_context(self,project_name,task_state):
        values=(task_state.goal_id,task_state.plan_id,task_state.plan_version_id,task_state.plan_version,task_state.plan_node_id)
        if not all(item is not None for item in values):
            raise InvalidPlanTransition("plan_task_linkage_incomplete")
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project)
        versions,issues=store.versions(task_state.goal_id)
        if issues or not versions or len({item.version_id for item in versions})!=len(versions) or len({item.version for item in versions})!=len(versions):
            raise InvalidPlanTransition("plan_version_history_corrupt")
        current=max(versions,key=lambda item:item.version)
        if current.version_id!=task_state.plan_version_id or current.version!=task_state.plan_version:
            raise InvalidPlanTransition("plan_version_not_current")
        if current.project!=project_name or current.source_plan_id!=task_state.plan_id:
            raise InvalidPlanTransition("plan_task_version_identity_mismatch")
        execution=store.get_execution(task_state.goal_id,current.version_id)
        if execution.status not in {PlanExecutionStatus.ACTIVE,PlanExecutionStatus.BLOCKED}:
            raise InvalidPlanTransition("plan_version_not_active")
        validate_dag(current.nodes,current.edges)
        tasks,links=self._validated_links(project,store,current)
        link=links.get(task_state.plan_node_id)
        if link is None:
            raise InvalidPlanTransition("plan_node_task_link_mismatch")
        if task_state.task_category=="support_task":
            if not task_state.parent_task_id or link.task_id!=task_state.parent_task_id:
                raise InvalidPlanTransition("plan_support_task_parent_link_mismatch")
        elif link.task_id!=task_state.id:
            raise InvalidPlanTransition("plan_node_task_link_mismatch")
        persisted=tasks.get_task(task_state.id).state
        identity=lambda item:(item.id,item.project,item.goal_id,item.plan_id,item.plan_version_id,item.plan_version,item.plan_node_id)
        if identity(persisted)!=identity(task_state):
            raise InvalidPlanTransition("plan_task_linkage_changed")
        return project,store,current,tasks,links

    def assert_task_admissible(self,project_name,task_state,*,enforce_capacity=True):
        if not task_state.plan_version_id:
            return
        project,store,version,tasks,links=self._plan_task_context(project_name,task_state)
        current=tasks.get_task(task_state.id).state
        if current.status!=TaskStatus.QUEUED or current.dependency_state!="ready":
            raise InvalidPlanTransition("plan_node_not_ready")
        self.dependency_context(project_name,current)
        if enforce_capacity:
            policy=self.policy_service.resolve(project_name) if self.policy_service else None
            allow_parallel=bool(policy and policy.rules.planning.allow_parallel_nodes)
            limit=policy.rules.execution.max_parallel_tasks if allow_parallel else 1  # pyright: ignore[reportOptionalMemberAccess]  # baseline: see quality report
            running=0
            for link in links.values():
                if link.task_id==current.id:
                    continue
                if tasks.get_task(link.task_id).state.status==TaskStatus.RUNNING:
                    running+=1
            if running>=limit:
                raise InvalidPlanTransition("plan_parallel_task_limit")

    def assert_task_requeue_eligible(self,project_name,task_state):
        if not task_state.plan_version_id:
            return
        self._plan_task_context(project_name,task_state)
        if task_state.dependency_state in {"waiting","blocked"}:
            raise InvalidPlanTransition("plan_node_is_dependency_blocked")
        self.dependency_context(project_name,task_state)

    def scheduling_key(self,project_name,task_state):
        if not task_state.plan_version_id or task_state.task_category!="primary_task":
            return (0,task_state.id,task_state.id)
        try:
            _,_,version,_,_=self._plan_task_context(project_name,task_state)
            node=next(item for item in version.nodes if item.node_id==task_state.plan_node_id)
            return (-node.priority,node.node_key,node.node_id)
        except (OSError,ValueError,KeyError,TypeError):
            return (1,task_state.id,task_state.id)
    def requeue_linked_task(self,project_name,task_id,*,operation):
        if operation not in {"retry","resume"}: raise ValueError("Unsupported plan task requeue operation")
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project); tasks=TaskStore(project)
        initial=tasks.get_task(task_id).state
        if not all((initial.goal_id,initial.plan_id,initial.plan_version_id,initial.plan_version is not None,initial.plan_node_id)):
            raise InvalidPlanTransition("plan_task_linkage_incomplete")
        with store.operation_lock(initial.goal_id):
            state=tasks.get_task(task_id).state
            if (state.goal_id,state.plan_id,state.plan_version_id,state.plan_version,state.plan_node_id)!=(initial.goal_id,initial.plan_id,initial.plan_version_id,initial.plan_version,initial.plan_node_id):
                raise InvalidPlanTransition("plan_task_linkage_changed")
            versions,version_issues=store.versions(state.goal_id)
            if version_issues or not versions: raise InvalidPlanTransition("plan_version_history_corrupt")
            if len({item.version_id for item in versions})!=len(versions) or len({item.version for item in versions})!=len(versions):
                raise InvalidPlanTransition("plan_version_history_corrupt")
            current=max(versions,key=lambda item:item.version)
            if current.version_id!=state.plan_version_id or current.version!=state.plan_version:
                raise InvalidPlanTransition("plan_version_not_current")
            if current.source_plan_id!=state.plan_id or current.project!=project_name:
                raise InvalidPlanTransition("plan_task_version_identity_mismatch")
            execution=store.get_execution(state.goal_id,current.version_id)
            if execution.status not in {PlanExecutionStatus.ACTIVE,PlanExecutionStatus.BLOCKED}:
                raise InvalidPlanTransition("plan_version_not_active")
            validate_dag(current.nodes,current.edges)
            node_ids={node.node_id for node in current.nodes}
            links,link_issues=store.links(state.goal_id,current.version_id)
            mapping={link.node_id:link for link in links}
            if link_issues or set(mapping)!=node_ids or len(mapping)!=len(links) or len({item.task_id for item in links})!=len(links):
                raise InvalidPlanTransition("plan_node_linkage_corrupt")
            link=mapping.get(state.plan_node_id)
            if link is None or link.task_id!=task_id:
                raise InvalidPlanTransition("plan_node_task_link_mismatch")
            if state.status==TaskStatus.BLOCKED and state.dependency_state in {"waiting","blocked"}:
                raise InvalidPlanTransition("plan_node_is_dependency_blocked")
            self.dependency_context(project_name,state)
            return tasks.manual_retry(task_id) if operation=="retry" else tasks.resume(task_id)
    def details(self,project_name,goal_id):
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project); goal=store.get_goal(goal_id)
        proposals,proposal_issues=store.proposals(goal_id); decisions,decision_issues=store.decisions(goal_id); versions,version_issues=store.versions(goal_id)
        requests,request_issues=store.replan_requests(goal_id); comparisons,comparison_issues=store.comparisons(goal_id); transitions,transition_issues=store.transitions(goal_id); critic_results,critic_issues=store.critic_results(goal_id)
        proposals=sorted(proposals,key=lambda item:(item.created_at,item.plan_id)); decisions=sorted(decisions,key=lambda item:(item.decided_at,item.decision_id)); versions=sorted(versions,key=lambda item:(item.version,item.version_id))
        transition_by_version={item.to_version:item for item in transitions}; output=[]; issues=[*proposal_issues,*decision_issues,*version_issues,*request_issues,*comparison_issues,*transition_issues,*critic_issues]
        for version in versions:
            links,link_issues=store.links(goal_id,version.version_id); issues.extend(link_issues); mapping={x.node_id:x for x in links}; tasks=TaskStore(project); nodes=[]
            transition=transition_by_version.get(version.version_id); action_by_node={item.node_id:item for item in transition.node_actions} if transition else {}
            state_by_node={}; derived_by_node={}
            for node in version.nodes:
                link=mapping.get(node.node_id)
                try: state=tasks.get_task(link.task_id).state if link else None
                except OSError: state=None
                state_by_node[node.node_id]=state
                derived_by_node[node.node_id]=self._node_state(project,state) if state else "unmaterialized"
            key_by_node={item.node_id:item.node_key for item in version.nodes}
            for node in version.nodes:
                link=mapping.get(node.node_id); state=state_by_node[node.node_id]; action=action_by_node.get(node.node_id)
                reviews,_=ReviewStore(project).scan(link.task_id) if link and state else ([],[]); latest=max(reviews,key=lambda record:record.created_at,default=None)
                dependencies=[e.from_node for e in version.edges if e.to_node==node.node_id]
                blocking=[item for item in dependencies if derived_by_node.get(item)!="accepted"]
                permanent=any(derived_by_node.get(item) in {"rejected","failed","blocked","cancelled"} for item in dependencies)
                derived=derived_by_node[node.node_id]
                item=node.to_dict(); item.update({
                    "task_id":link.task_id if link else None,"derived_status":derived,"depends_on":dependencies,
                    "migration_action":action.action.value if action else None,"migration_reason":action.reason if action else None,
                    "reuse_provenance":link.to_dict() if link and link.reused_task_id else None,
                    "blocked_reason":state.error if state and state.status==TaskStatus.BLOCKED else "plan_node_linked_task_missing" if link and not state else None,
                    "current_attempt":state.attempt if state else None,
                    "blocking_dependency_task_keys":[key_by_node[item] for item in blocking],
                    "waiting_for_dependencies":bool(
                        blocking and not permanent and state and state.status==TaskStatus.BLOCKED
                    ),
                    "ready":derived=="ready","queued":bool(state and state.status==TaskStatus.QUEUED),
                    "running":derived=="running","review_pending":derived=="review_pending",
                    "accepted":derived=="accepted","dependency_blocked":bool(
                        permanent or state and state.status==TaskStatus.BLOCKED and state.dependency_state=="blocked"
                    ),
                    "failed":derived in {"failed","rejected"},"cancelled":derived=="cancelled",
                    "implementer":(state.completed_by or state.selected_agent or state.agent) if state else None,
                    "reviewer":latest.reviewer if latest else None,"human_review_status":latest.status.value if latest else "not_started",
                }); nodes.append(item)
            value=version.to_dict(); value.update({"execution":store.get_execution(goal_id,version.version_id).to_dict(),"nodes":nodes,"transition":transition.to_dict() if transition else None}); output.append(value)
        proposal_values=[x.to_dict() for x in proposals]; decision_values=[x.to_dict() for x in decisions]
        proposal_by_id={item.plan_id:item for item in proposals}
        for version,value in zip(versions,output):
            source=proposal_by_id.get(version.source_plan_id)
            if source is None:
                version_critic_values=[]
                version_critic=self._empty_critic_projection(None,False)
            else:
                reviewed_shape=self._proposal_shape_for_version(source,version)
                associated=[
                    item for item in critic_results
                    if item.plan_id==source.plan_id
                ]
                version_critic_values,version_critic=self._critic_projection(
                    project,goal,reviewed_shape,associated,
                )
            value["critic_results"]=version_critic_values
            value["critic"]=version_critic
        decided_ids={item.plan_id for item in decisions}; latest=proposals[-1] if proposals else None
        current=output[-1] if output else None; current_version=versions[-1] if versions else None
        pending=latest if latest and latest.status==PlanProposalStatus.GENERATED and latest.plan_id not in decided_ids else None
        critic_target=pending
        if critic_target is None and current_version is not None:
            source=proposal_by_id.get(current_version.source_plan_id)
            if source is not None:
                critic_target=self._proposal_shape_for_version(source,current_version)
        if critic_target is None:
            critic_target=latest
        critic_values,current_critic=self._critic_projection(
            project,goal,critic_target,critic_results,
        )
        graph_source=pending or current or latest
        graph=self._graph_projection(
            schema_version=(graph_source["schema_version"] if isinstance(graph_source,dict) else graph_source.schema_version) if graph_source else goal.schema_version,
            source_type="proposal" if pending else "approved_version" if current else "proposal" if latest else "goal",
            source_id=pending.plan_id if pending else current["version_id"] if current else latest.plan_id if latest else goal.goal_id,
            epics=[item.to_dict() for item in pending.epics] if pending else current.get("epics",()) if current else [item.to_dict() for item in latest.epics] if latest else (),
            nodes=[item.to_dict(pending.schema_version) for item in pending.nodes] if pending else current.get("nodes",()) if current else [item.to_dict(latest.schema_version) for item in latest.nodes] if latest else (),
            edges=[item.to_dict() for item in pending.edges] if pending else current.get("edges",()) if current else [item.to_dict() for item in latest.edges] if latest else (),
        )
        graph["critic"]=current_critic; graph["critic_results"]=critic_values
        derived=self._project_status(goal,latest,decided_ids,current,graph["nodes"])
        latest_value=latest.to_dict() if latest else None
        fingerprints={
            "objective":latest.objective_fingerprint if latest else None,
            "routing_policy":latest.routing_policy_fingerprint if latest else None,
            "workflow_policy":latest.workflow_policy_fingerprint if latest else None,
            "validation_profile":latest.validation_profile_fingerprint if latest else None,
            "planner_context":latest.planner_context_fingerprint if latest else None,
        }
        return {
            "project_plan_id":goal.goal_id,"goal_id":goal.goal_id,"project":goal.project,
            "title":goal.title,"objective":goal.description,"source_request":goal.source_request,
            "revision":goal.revision,"status":derived,"derived_status":derived,
            "goal":goal.to_dict(),"latest_proposal":latest_value,
            "planner_identity":latest.planner if latest else None,"planner_version":latest.planner_version if latest else None,
            "schema_version":latest.schema_version if latest else goal.schema_version,
            "proposal_warnings":list(latest.quality_warnings) if latest else [],
            "confidence":latest.confidence if latest else None,"fingerprints":fingerprints,
            "objective_fingerprint":fingerprints["objective"],
            "routing_policy_fingerprint":fingerprints["routing_policy"],
            "workflow_policy_fingerprint":fingerprints["workflow_policy"],
            "validation_profile_fingerprint":fingerprints["validation_profile"],
            "planner_context_fingerprint":fingerprints["planner_context"],
            "epics":graph["epics"],"planned_tasks":graph["nodes"],
            "dependency_edges":graph["edges"],
            "graph":graph,"proposals":proposal_values,"decisions":decision_values,
            "critic":current_critic,"critic_status":current_critic["status"],
            "critic_results":critic_values,
            "replan_requests":[x.to_dict() for x in requests],"comparisons":[x.to_dict() for x in comparisons],
            "transitions":[x.to_dict() for x in transitions],"versions":output,"approved_versions":output,
            "activation":current.get("execution") if current else None,
            "activation_state":current.get("execution") if current else None,
            "execution_state":current.get("execution") if current else None,
            "issues":[item.error for item in issues],
        }

    def graph(self,project_name,goal_id,version_id=None):
        details=self.details(project_name,goal_id)
        if version_id is None:return details["graph"]
        selected=next((item for item in details["versions"] if item["version_id"]==version_id),None)
        if selected is None:raise KeyError("Plan version not found")
        graph=self._graph_projection(
            schema_version=selected["schema_version"],source_type="approved_version",source_id=selected["version_id"],
            epics=selected.get("epics",()),nodes=selected.get("nodes",()),edges=selected.get("edges",()),
        )
        graph["critic_results"]=selected.get("critic_results",[])
        graph["critic"]=selected.get("critic") or self._empty_critic_projection(None,False)
        return graph

    def _critic_projection(self,project,goal,target,results):
        expected=None
        if target is not None and target.schema_version==2:
            try: expected=self._critic_context(project,goal,target).input_fingerprint
            except (OSError,ValueError,KeyError,TypeError): expected=None
        values=[]; current=None
        for result in sorted(results,key=lambda item:(item.created_at,item.critic_id)):
            value=result.to_dict()
            value["current"]=bool(
                target is not None and result.plan_id==target.plan_id
                and expected and result.input_fingerprint==expected
            )
            value["stale"]=not value["current"]
            values.append(value)
            if value["current"]: current=value
        if current is None:
            current=self._empty_critic_projection(expected,bool(values))
        return values,current

    @staticmethod
    def _empty_critic_projection(input_fingerprint,has_history):
        return {
            "status":"stale" if has_history else "not_run",
            "provider_identity":None,"provider_version":None,"created_at":None,
            "input_fingerprint":input_fingerprint,"overall_risk":None,
            "summary":None,"findings":[],"current":False,
            "stale":has_history,
        }

    @staticmethod
    def _proposal_shape_for_version(proposal,version):
        has_approval_evidence=version.confidence is not None
        return replace(
            proposal,nodes=version.nodes,edges=version.edges,epics=version.epics,
            summary=version.summary,
            confidence=(version.confidence if has_approval_evidence else proposal.confidence),
            quality_warnings=(
                version.quality_warnings
                if has_approval_evidence else proposal.quality_warnings
            ),
        )

    @staticmethod
    def _project_status(goal,latest,decided_ids,current,nodes):
        if latest and latest.plan_id not in decided_ids and latest.status==PlanProposalStatus.GENERATED:
            return "awaiting_plan_approval"
        if current:
            execution=(current.get("execution") or {}).get("status")
            states=[item.get("derived_status") for item in nodes]
            if execution==PlanExecutionStatus.CANCELLED.value:return "cancelled"
            if states and all(item=="accepted" for item in states):return "completed"
            if execution==PlanExecutionStatus.COMPLETED.value:return "blocked"
            if execution==PlanExecutionStatus.BLOCKED.value or any(item in {"blocked","failed","rejected"} for item in states):return "blocked"
            if execution==PlanExecutionStatus.APPROVED.value:return "approved"
            if execution==PlanExecutionStatus.ACTIVE.value:
                runnable={"ready","running","retry_wait","cancel_requested"}
                if not any(item in runnable for item in states) and any(item=="review_pending" for item in states):return "awaiting_reviews"
                return "running"
        if latest and latest.plan_id not in decided_ids:
            return "failed"
        if goal.status==GoalStatus.CANCELLED:return "cancelled"
        if goal.status==GoalStatus.COMPLETED:return "completed"
        if goal.status==GoalStatus.BLOCKED:return "blocked"
        return "draft"

    @staticmethod
    def _graph_projection(*,schema_version,source_type,source_id,epics,nodes,edges):
        epics=[dict(item) for item in epics]; nodes=[dict(item) for item in nodes]; edges=[dict(item) for item in edges]
        if schema_version==1 and nodes:
            epics=[{"epic_id":"legacy-default","epic_key":"legacy-default","title":"Legacy plan","description":"Schema-v1 plan nodes","display_order":0,"metadata":{}}]
            for item in nodes:item["epic_id"]="legacy-default"
        epic_by_id={item["epic_id"]:item for item in epics}; node_key={item["node_id"]:item["node_key"] for item in nodes}
        incoming={item["node_id"]:[] for item in nodes}
        normalized_edges=[]
        for edge in edges:
            incoming.setdefault(edge["to_node"],[]).append(edge["from_node"])
            normalized_edges.append({
                "prerequisite":edge["from_node"],"prerequisite_task_key":node_key.get(edge["from_node"]),
                "dependent":edge["to_node"],"dependent_task_key":node_key.get(edge["to_node"]),
                "type":edge.get("edge_type","completion"),
            })
        projected=[]
        for item in nodes:
            required=list(item.get("required_capabilities") or ()); preferred=list(item.get("preferred_capabilities") or ())
            mutation=requires_workspace_mutation(required)
            epic=epic_by_id.get(item.get("epic_id"))
            value={
                **item,"planned_task_id":item["node_id"],"task_key":item["node_key"],
                "epic":{"epic_id":epic["epic_id"],"epic_key":epic["epic_key"],"title":epic["title"]} if epic else None,
                "dependencies":list(incoming.get(item["node_id"],())),
                "dependency_task_keys":[node_key.get(value) for value in incoming.get(item["node_id"],())],
                "capabilities":{"required":required,"preferred":preferred},
                "mutation_required":mutation,"read_only":not mutation,
                "linked_task_id":item.get("task_id"),
                "derived_status":item.get("derived_status") or ("planned" if source_type=="proposal" else "unmaterialized"),
            }
            value.setdefault("current_attempt",None)
            value.setdefault("blocking_dependency_task_keys",[])
            for status in ("waiting_for_dependencies","ready","queued","running","review_pending","accepted","dependency_blocked","failed","cancelled"):
                value.setdefault(status,False)
            projected.append(value)
        members={item["epic_id"]:[] for item in epics}
        for item in projected:
            if item.get("epic_id") in members:members[item["epic_id"]].append(item)
        projected_epics=[]
        for epic in sorted(epics,key=lambda item:(item.get("display_order",0),item["epic_key"])):
            selected=members.get(epic["epic_id"],[]); states=[item["derived_status"] for item in selected]
            if states and all(value=="accepted" for value in states):status="completed"
            elif any(value in {"blocked","failed","rejected","cancelled"} for value in states):status="blocked"
            elif any(value in {"ready","running","waiting","retry_wait","cancel_requested"} for value in states):status="running"
            elif any(value=="review_pending" for value in states):status="awaiting_reviews"
            else:status="planned"
            projected_epics.append({**epic,"planned_task_ids":[item["planned_task_id"] for item in selected],"task_keys":[item["task_key"] for item in selected],"derived_status":status})
        return {"schema_version":schema_version,"source_type":source_type,"source_id":source_id,
                "epics":projected_epics,"nodes":projected,"edges":normalized_edges}
    def _context(self,project,goal,definition=None):
        definition=definition or self.planner_registry.definition()
        policy=ProjectRoutingPolicyLoader(project,self.agent_registry).load().to_dict(); conventions=project.read_conventions()[:16000]
        routing_fingerprint=policy.get("fingerprint") or canonical_fingerprint({key:value for key,value in policy.items() if key!="fingerprint"})
        workflow=self.policy_service.resolve(project.project_name) if self.policy_service else None
        workflow_fingerprint=workflow.fingerprint if workflow else canonical_fingerprint({"workflow_policy":None})
        selected_objective_fingerprint=objective_fingerprint(goal)
        fingerprint=goal_fingerprint(goal.title,goal.description,routing_fingerprint,1)
        excluded=set(policy.get("excluded_agents") or ()); registry_definitions=self.agent_registry.definitions()
        legacy_known_agents=tuple(sorted(item.key for item in registry_definitions))
        legacy_known_capabilities=tuple(sorted({capability.value for item in registry_definitions for capability in item.capabilities}))
        definitions=list(registry_definitions)
        if workflow:
            allowed=set(workflow.rules.execution.allowed_agent_keys)
            denied=set(workflow.rules.execution.denied_agent_keys)
            definitions=[item for item in definitions if (not allowed or item.key in allowed) and item.key not in denied]
        definitions=[item for item in definitions if item.key not in excluded]
        known_agents=tuple(sorted(item.key for item in definitions))
        known_capabilities=tuple(sorted({capability.value for item in definitions for capability in item.capabilities}))
        max_nodes=min(definition.max_nodes,workflow.rules.planning.max_plan_nodes if workflow else definition.max_nodes)
        max_edges=definition.max_edges
        constraints={
            "max_nodes":max_nodes,"max_edges":max_edges,
            "require_plan_approval":workflow.rules.planning.require_plan_approval if workflow else True,
            "allow_parallel_nodes":workflow.rules.planning.allow_parallel_nodes if workflow else True,
            "human_review_required":workflow.rules.review.human_review_required if workflow else True,
            "automatic_publish":workflow.rules.publish.automatic_publish if workflow else False,
            "deployment_execution_allowed":False,
        }
        if workflow and workflow.rules.planning.require_plan_critic:
            constraints["require_plan_critic"]=True
        context_fingerprint=canonical_fingerprint({
            "goal_id":goal.goal_id,"objective_revision":goal.revision,"objective_fingerprint":selected_objective_fingerprint,
            "routing_policy_fingerprint":routing_fingerprint,"workflow_policy_fingerprint":workflow_fingerprint,
            "validation_profile_fingerprint":self.validation_profile_fingerprint,
            "known_capabilities":known_capabilities,"known_agents":known_agents,
            "known_validation_expectations":self.validation_expectations,
            "conventions_fingerprint":canonical_fingerprint({"conventions":conventions}),"planner_context_version":1,
            "schema_version":2,"max_nodes":max_nodes,"max_edges":max_edges,"planning_policy_constraints":constraints,
        })
        return PlannerContext(
            goal.goal_id,project.project_name,goal.title,goal.description,policy,known_capabilities,known_agents,
            conventions,fingerprint,1,None,goal.revision,selected_objective_fingerprint,routing_fingerprint,
            workflow_fingerprint,self.validation_profile_fingerprint,context_fingerprint,self.validation_expectations,
            schema_version=2,source_request=goal.source_request,max_nodes=max_nodes,max_edges=max_edges,
            planning_policy_constraints=constraints,legacy_known_capabilities=legacy_known_capabilities,
            legacy_known_agents=legacy_known_agents,
        )
    def _critic_context(self,project,goal,proposal):
        definition=self.planner_registry.definition(proposal.planner)
        current=self._context(project,goal,definition)
        proposal_record=proposal.to_dict()
        for key in ("epics","nodes","edges"):
            proposal_record.pop(key,None)
        node_keys_by_id={node.node_id:node.node_key for node in proposal.nodes}
        payload={
            "schema_version":1,
            "objective":goal.description,
            "source_request":goal.source_request,
            "proposal":proposal_record,
            "epics":[item.to_dict() for item in proposal.epics],
            "planned_tasks":[item.to_dict(proposal.schema_version) for item in proposal.nodes],
            "dependency_edges":[
                {
                    "prerequisite_task_key": node_keys_by_id[item.from_node],
                    "dependent_task_key": node_keys_by_id[item.to_node],
                }
                for item in proposal.edges
            ],
            "available_capabilities":list(current.known_capabilities),
            "validation_expectations":list(current.known_validation_expectations),
            "planner_warnings":list(proposal.quality_warnings),
            "project_conventions":current.conventions,
            "routing_policy":current.to_dict()["routing_policy"],
            "planning_policy":current.to_dict()["planning_policy_constraints"],
            "current_context_fingerprints":{
                "objective":current.objective_fingerprint,
                "routing_policy":current.routing_policy_fingerprint,
                "workflow_policy":current.workflow_policy_fingerprint,
                "validation_profile":current.validation_profile_fingerprint,
                "planner_context":current.planner_context_fingerprint,
            },
        }
        payload=ConservativeContextRedactor().redact_structure(
            payload,max_string_chars=32000,
        )
        return PlanCriticContext.create(proposal,project.project_path,payload)
    @staticmethod
    def _validate_generated_proposal(proposal,context,definition):
        return validate_plan_proposal(
            proposal,context,planner=definition.name,planner_version=definition.version,
            max_nodes=context.max_nodes,max_edges=context.max_edges,
            max_node_description_chars=definition.max_node_description_chars,
            max_plan_bytes=definition.max_plan_bytes,
        )
    def _replan_context(self,project,goal,source,request,definition=None):
        base=self._context(project,goal,definition); redactor=ConservativeContextRedactor(); details=self.details(project.project_name,goal.goal_id)
        selected=next(item for item in details["versions"] if item["version_id"]==source.version_id)
        nodes=[]
        for item in selected["nodes"]:
            nodes.append({"node_key":item["node_key"],"lineage_node_id":item.get("lineage_node_id") or item["node_id"],"title":redactor.redact_text(item["title"],max_chars=300),"description":redactor.redact_text(item["description"],max_chars=2000),"status":item["derived_status"],"accepted":item["derived_status"]=="accepted","required_capabilities":item.get("required_capabilities") or [],"preferred_capabilities":item.get("preferred_capabilities") or [],"requested_agent":item.get("requested_agent") or "auto","depends_on":item.get("depends_on") or []})
        context={"source_version_id":source.version_id,"source_version":source.version,"summary":redactor.redact_text(source.summary,max_chars=4000),"nodes":nodes,"edges":[edge.to_dict() for edge in source.edges],"operator_reason":redactor.redact_text(request.reason,max_chars=2000)}
        fingerprint="sha256:"+hashlib.sha256(f"{request.request_id}:{request.source_fingerprint}".encode()).hexdigest()
        context_fingerprint=canonical_fingerprint({"base":base.planner_context_fingerprint,"replan_context":context,"source_fingerprint":fingerprint,"planner_context_version":2})
        replan_node_ids=tuple(sorted((node.node_key,node.node_id) for node in source.nodes))
        return replace(base,source_fingerprint=fingerprint,planner_context_version=2,replan_context=context,
                       planner_context_fingerprint=context_fingerprint,replan_node_ids=replan_node_ids)
    def _materialize(self,project,store,version,transition=None):
        tasks=TaskStore(project); raw_links,link_issues=store.links(version.goal_id,version.version_id)
        if link_issues:
            raise InvalidPlanTransition("plan_node_linkage_corrupt")
        existing={x.node_id:x for x in raw_links}; node_ids={item.node_id for item in version.nodes}
        if len(existing)!=len(raw_links) or not set(existing)<=node_ids or len({item.task_id for item in raw_links})!=len(raw_links):
            raise InvalidPlanTransition("plan_node_linkage_corrupt")
        goal=store.get_goal(version.goal_id)
        actions={item.node_id:item for item in transition.node_actions} if transition else {}
        if transition:
            source=store.get_version(version.goal_id,transition.from_version)
            fresh={item.node_id:item for item in build_node_actions(project,store,source,version.nodes,version.edges)}
            for node_id,action in actions.items():
                if action.action==PlanNodeActionType.REUSE and fresh.get(node_id)!=action:
                    raise InvalidPlanTransition("reuse_provenance_stale")
        incoming = {node.node_id: [] for node in version.nodes}
        labels = {node.node_id: node.node_key for node in version.nodes}
        for edge in version.edges:
            incoming[edge.to_node].append(edge.from_node)
        for node in version.nodes:
            digest=hashlib.sha256(f"{version.version_id}:{node.node_id}".encode()).hexdigest()[:24]; task_id=f"task_plan_{digest}"
            if node.node_id in existing:
                link=existing[node.node_id]
                if (link.goal_id,link.version_id,link.node_id)!=(goal.goal_id,version.version_id,node.node_id):
                    raise InvalidPlanTransition("plan_node_linkage_corrupt")
                try:
                    state=tasks.get_task(link.task_id).state
                except OSError as error:
                    raise InvalidPlanTransition("plan_node_linked_task_missing") from error
                if link.reused_task_id:
                    snapshot=accepted_snapshot(project,link.task_id)
                    if link.reused_task_id!=link.task_id or snapshot is None or any(
                        (link.accepted_snapshot or {}).get(key)!=snapshot.get(key)
                        for key in ("review_id","workspace_id","snapshot_commit","base_revision")
                    ):
                        raise InvalidPlanTransition("reused_dependency_snapshot_invalid")
                elif link.task_id!=task_id or not self._task_matches_version(state,version,node.node_id):
                    raise InvalidPlanTransition("plan_task_reconciliation_uncertain")
                continue
            action=actions.get(node.node_id)
            if action and action.action==PlanNodeActionType.REUSE:
                if not action.reused_task_id or not action.accepted_snapshot: raise InvalidPlanTransition("reuse_provenance_incomplete")
                snapshot=accepted_snapshot(project,action.reused_task_id)
                if snapshot is None or any(
                    action.accepted_snapshot.get(key)!=snapshot.get(key)
                    for key in ("review_id","workspace_id","snapshot_commit","base_revision")
                ):
                    raise InvalidPlanTransition("reuse_provenance_stale")
                store.create_link(PlanNodeTaskLink(1,version.version_id,goal.goal_id,node.node_id,action.reused_task_id,utc_now(),action.reused_from_plan_version,action.reused_task_id,action.accepted_snapshot))
                continue
            dependencies = ", ".join(
                labels[item] for item in sorted(incoming[node.node_id])
            ) or "none"
            markdown=(
                f"# {node.title}\n\nGoal: {goal.title}\n\n"
                f"{node.description}\n\nDependencies: {dependencies}\n"
                f"Plan version: {version.version}\nNode: {node.node_id}\n"
            )
            try: tasks.create_task(markdown,node.requested_agent,task_id,0,routing_mode="automatic" if node.requested_agent=="auto" else "explicit",required_capabilities=node.required_capabilities,preferred_capabilities=node.preferred_capabilities,initial_status=TaskStatus.BLOCKED,goal_id=goal.goal_id,plan_id=version.source_plan_id,plan_version_id=version.version_id,plan_version=version.version,plan_node_id=node.node_id)
            except FileExistsError:
                state=tasks.get_task(task_id).state
                if not self._task_matches_version(state,version,node.node_id):
                    raise InvalidPlanTransition("plan_task_reconciliation_uncertain")
            store.create_link(PlanNodeTaskLink(1,version.version_id,goal.goal_id,node.node_id,task_id,utc_now()))

    @staticmethod
    def _task_matches_version(state,version,node_id):
        return (
            state.id.startswith("task_plan_")
            and state.project==version.project
            and (state.goal_id,state.plan_id,state.plan_version_id,state.plan_version,state.plan_node_id)
            ==(version.goal_id,version.source_plan_id,version.version_id,version.version,node_id)
        )

    def _validated_links(self,project,store,version):
        tasks=TaskStore(project); raw_links,issues=store.links(version.goal_id,version.version_id)
        mapping={item.node_id:item for item in raw_links}; node_ids={item.node_id for item in version.nodes}
        if issues or set(mapping)!=node_ids or len(mapping)!=len(raw_links) or len({item.task_id for item in raw_links})!=len(raw_links):
            raise InvalidPlanTransition("plan_node_linkage_corrupt")
        for node in version.nodes:
            link=mapping[node.node_id]
            if (link.goal_id,link.version_id,link.node_id)!=(version.goal_id,version.version_id,node.node_id):
                raise InvalidPlanTransition("plan_node_linkage_corrupt")
            try:
                state=tasks.get_task(link.task_id).state
            except OSError as error:
                raise InvalidPlanTransition("plan_node_linked_task_missing") from error
            if link.reused_task_id:
                snapshot=accepted_snapshot(project,link.task_id)
                if link.reused_task_id!=link.task_id or snapshot is None or any(
                    (link.accepted_snapshot or {}).get(key)!=snapshot.get(key)
                    for key in ("review_id","workspace_id","snapshot_commit","base_revision")
                ):
                    raise InvalidPlanTransition("reused_dependency_snapshot_invalid")
            else:
                digest=hashlib.sha256(f"{version.version_id}:{node.node_id}".encode()).hexdigest()[:24]
                if link.task_id!=f"task_plan_{digest}" or not self._task_matches_version(state,version,node.node_id):
                    raise InvalidPlanTransition("plan_node_task_link_mismatch")
        return tasks,mapping
    def _activation_blocker(self,project,store,goal_id,source_version_id):
        source=store.get_version(goal_id,source_version_id)
        # Resolve through links so running and human review-pending work fail closed.
        links={item.node_id:item for item in store.links(goal_id,source_version_id)[0]}; tasks=TaskStore(project)
        for node in source.nodes:
            link=links.get(node.node_id)
            if not link: continue
            state=self._node_state(project,tasks.get_task(link.task_id).state)
            if state in {"running","retry_wait","cancel_requested"}: return "source_plan_has_running_nodes"
            if state=="review_pending": return "source_plan_has_review_pending_nodes"
        return None
    def _supersede_source(self,project,store,goal_id,source_version_id):
        store.get_version(goal_id,source_version_id)
        tasks=TaskStore(project); links,_=store.links(goal_id,source_version_id)
        for link in links:
            task=tasks.get_task(link.task_id).state
            if task.status in {TaskStatus.QUEUED,TaskStatus.BLOCKED}: tasks.mark_dependency_blocked(task.id,"plan_superseded")
        execution=store.get_execution(goal_id,source_version_id)
        if execution.status!=PlanExecutionStatus.SUPERSEDED: store.update_execution(replace(execution,status=PlanExecutionStatus.SUPERSEDED))
    def _invalidate_old_publish_records(self,store,goal_id,current_version_id):
        publishes,_=store.publishes(goal_id); published_integrations={item.integration_id for item in publishes if item.status.value=="published"}
        integrations,_=store.integrations(goal_id)
        for record in integrations:
            if record.plan_version_id!=current_version_id and record.integration_id not in published_integrations and record.status.value!="superseded":
                store.update_integration(replace(record,status=record.status.__class__.SUPERSEDED))
        for record in publishes:
            if record.plan_version_id!=current_version_id and record.status.value not in {"published","cancelled","superseded"}:
                store.update_publish(replace(record,status=record.status.__class__.SUPERSEDED,failure_reason="plan_version_superseded"))
    def _node_state(self,project,state):
        if state is None:return "unmaterialized"
        reviews,_=ReviewStore(project).scan(state.id); latest=max(reviews,key=lambda x:x.created_at,default=None)
        if accepted_snapshot(project,state.id) is not None:return "accepted"
        if latest and latest.status==ReviewStatus.REJECTED:return "rejected"
        if latest and latest.status==ReviewStatus.REWORK_REQUESTED:return "waiting"
        if state.status==TaskStatus.QUEUED:return "ready"
        if state.status in {TaskStatus.RUNNING}:return "running"
        if state.status==TaskStatus.SUCCEEDED:return "review_pending"
        if state.status==TaskStatus.FAILED:return "failed"
        if state.status==TaskStatus.CANCELLED:return "cancelled"
        if state.status==TaskStatus.BLOCKED:
            return "waiting" if state.dependency_state=="waiting" else "blocked"
        return state.status.value
    def _accepted_review(self,project,task_id):
        reviews,_=ReviewStore(project).scan(task_id); accepted=[x for x in reviews if x.status==ReviewStatus.ACCEPTED]
        return max(accepted,key=lambda x:x.completed_at or x.created_at,default=None)
    def _topological(self,version):
        indegree={x.node_id:0 for x in version.nodes}; adjacency={x.node_id:[] for x in version.nodes}
        for e in version.edges: indegree[e.to_node]+=1; adjacency[e.from_node].append(e.to_node)
        ready=sorted(k for k,v in indegree.items() if v==0); out=[]
        while ready:
            n=ready.pop(0);out.append(n)
            for t in sorted(adjacency[n]): indegree[t]-=1; ready.append(t) if indegree[t]==0 else None
            ready.sort()
        return out
    def _audit(self,project,name,event_id,goal_id,payload): self.dispatcher_factory(project).emit(Event(name,utc_now(),project.project_name,task_id=goal_id,event_id=event_id,payload=payload))
    def _durable(self,project,name,event_id,goal_id,version_id,agent,payload):
        OutboxStore(project).create(OutboxRecord(1,event_id,name,"project",project.project_name,goal_id,version_id,agent,utc_now(),payload))
        EventOutboxReconciler(TaskStore(project),self.dispatcher_factory(project),retry_seconds=0).deliver(event_id)
