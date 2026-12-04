"""Human-controlled delegation and fresh parent continuation service."""
import hashlib,re,uuid
from virtuoso.agents.capabilities import parse_agent_capabilities
from virtuoso.agents.roles import parse_agent_roles
from virtuoso.core.artifacts import ArtifactType
from virtuoso.core.authorization import Capability,PrincipalType
from virtuoso.core.delegation import continuation_instruction_fingerprint,normalize_continuation_instruction,ApprovedDelegationSpec,ContinuationStatus,DelegatedTaskLink,DelegationDecision,DelegationDecisionType,DelegationLimits,DelegationProposal,DelegationTransitionError,DelegationValidator,TaskContinuationRequest,fingerprint,utc_now
from virtuoso.core.events import Event
from virtuoso.core.models import ReviewStatus,TaskStatus,WorkspaceStatus
from virtuoso.core.planning import PlanExecutionStatus
from virtuoso.storage.artifact_store import ArtifactStore
from virtuoso.storage.delegation_store import DelegationStore
from virtuoso.storage.operation_journal import FilesystemOperation,FilesystemOperationJournal
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.review_store import ReviewStore
from virtuoso.storage.routing_store import RoutingStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.validation_store import ValidationStore
from virtuoso.storage.workspace_store import WorkspaceStore

DELEGATION_PROPOSED="delegation.proposed";DELEGATION_APPROVED="delegation.approved";DELEGATION_REJECTED="delegation.rejected";DELEGATION_MATERIALIZED="delegation.materialized";DELEGATION_CONTINUATION_CREATED="delegation.continuation_created"
_COMMIT=re.compile(r"[0-9a-f]{40,64}")
DELEGATION_EVENTS=(DELEGATION_PROPOSED,DELEGATION_APPROVED,DELEGATION_REJECTED,DELEGATION_MATERIALIZED,DELEGATION_CONTINUATION_CREATED)
class DelegationService:
    JOURNAL_OPERATION_TYPES=frozenset({"delegation_materialization","parent_continuation"})
    def __init__(self,*,projects_root,authorization,dispatcher_factory,artifact_service,limits=DelegationLimits(),policy_service=None):
        self.projects_root=projects_root;self.authorization=authorization;self.dispatcher_factory=dispatcher_factory;self.artifact_service=artifact_service;self.limits=limits;self.validator=DelegationValidator(limits);self.policy_service=policy_service
    def create_from_manifest(self,project_name,parent_task_id,manifest,*,source_agent,internal=False):
        policy=self.policy_service.resolve(project_name) if self.policy_service else None
        if policy and not policy.rules.delegation.delegation_enabled:raise DelegationTransitionError("delegation_disabled_by_project_policy")
        project=ProjectStore.from_name(self.projects_root,project_name);tasks=TaskStore(project);state=tasks.get_task(parent_task_id).state
        if not internal:raise DelegationTransitionError("delegation_manifest_internal_only")
        if state.status!=TaskStatus.SUCCEEDED or state.completed_by!=source_agent:raise DelegationTransitionError("delegation_source_execution_not_successful")
        contexts,issues=ArtifactStore(project).contexts(parent_task_id)
        matches=[x for x in contexts if x.attempt==state.attempt and x.agent==source_agent]
        if issues or not matches:raise DelegationTransitionError("delegation_source_context_missing")
        context=max(matches,key=lambda x:x.created_at);store=DelegationStore(project);existing,problems=store.proposals(parent_task_id)
        if problems:raise DelegationTransitionError("delegation_history_corrupt")
        proposals=self.validator.parse(manifest,project=project_name,parent_task_id=parent_task_id,parent_attempt=state.attempt,agent=source_agent,context_id=context.context_id,context_fingerprint=context.content_fingerprint,depth=state.delegation_depth)
        self._reject_continued_duplicates(store,existing,parent_task_id,state,proposals)
        maximum=min(self.limits.max_delegations_per_task,policy.rules.delegation.max_delegations_per_task) if policy else self.limits.max_delegations_per_task
        if len(existing)+len(proposals)>maximum:raise DelegationTransitionError("delegation_parent_budget_exceeded")
        if policy:
            for value in proposals:
                if value.depth>policy.rules.delegation.max_depth or not set(value.preferred_roles)<=set(policy.rules.delegation.allowed_roles):raise DelegationTransitionError("delegation_denied_by_project_policy")
        for value in proposals:
            store.create_proposal(value);self._event(project,DELEGATION_PROPOSED,value.event_id,parent_task_id,{"delegation_id":value.delegation_id,"agent":source_agent,"depth":value.depth})
        return proposals
    @staticmethod
    def _reject_continued_duplicates(store,existing,parent_task_id,state,proposals):
        """A continued parent attempt must not re-request a delegation that already fed it."""
        continuations,issues=store.continuations(parent_task_id)
        if issues:raise DelegationTransitionError("delegation_history_corrupt")
        fed={x.delegation_id for x in continuations if x.source_attempt<state.attempt}
        if not fed:return
        key=lambda x:(frozenset(x.required_capabilities),frozenset(x.expected_artifact_types))
        used={key(x) for x in existing if x.delegation_id in fed}
        if any(key(x) in used for x in proposals):raise DelegationTransitionError("delegation_duplicates_completed_continuation")
    def decide(self,project_name,parent_task_id,delegation_id,decision,*,principal,reason="",modified=None,allow_parent_agent=False):
        self.authorization.require(principal,Capability.DELEGATION_DECIDE,project_name)
        if principal.principal_type==PrincipalType.AGENT:raise DelegationTransitionError("agent_delegation_decision_forbidden")
        try:selected=DelegationDecisionType(decision)
        except ValueError as e:raise DelegationTransitionError("delegation_decision_invalid") from e
        project=ProjectStore.from_name(self.projects_root,project_name);store=DelegationStore(project);proposal=store.get_proposal(parent_task_id,delegation_id);tasks=TaskStore(project);parent=tasks.get_task(parent_task_id).state
        policy=self.policy_service.resolve(project_name) if self.policy_service else None
        if selected==DelegationDecisionType.APPROVED and policy and not policy.rules.delegation.delegation_enabled:raise DelegationTransitionError("delegation_disabled_by_project_policy")
        existing,_=store.decisions(parent_task_id);found=next((x for x in existing if x.delegation_id==delegation_id),None)
        if found:
            if found.decision!=selected:raise DelegationTransitionError("delegation_already_decided")
            if selected==DelegationDecisionType.APPROVED:self.reconcile_project(project_name)
            return found, self._link_or_none(store,parent_task_id,delegation_id)
        self._require_source_current(project,proposal,parent)
        if selected==DelegationDecisionType.REJECTED:
            record=DelegationDecision(1,f"decision_{uuid.uuid4().hex}",delegation_id,selected,principal.principal_id,str(reason)[:2000],utc_now(),None,f"event_{uuid.uuid4().hex}");store.create_decision(parent_task_id,record);self._event(project,DELEGATION_REJECTED,record.event_id,parent_task_id,{"delegation_id":delegation_id,"principal_id":principal.principal_id});return record,None
        self._budget(project,proposal,parent)
        values=self._approved_values(proposal,modified)
        spec_id="spec_"+hashlib.sha256(delegation_id.encode()).hexdigest()[:24]
        if policy and (not set(values[5])<=set(policy.rules.delegation.allowed_roles) or proposal.depth>policy.rules.delegation.max_depth):raise DelegationTransitionError("delegation_denied_by_project_policy")
        exclusion=(policy.rules.delegation.parent_agent_exclusion if policy else True) or not allow_parent_agent
        spec=ApprovedDelegationSpec(1,spec_id,delegation_id,*values,exclusion,principal.principal_id,utc_now(),fingerprint({"proposal":proposal.to_dict(),"modified":modified or {}}))
        record=DelegationDecision(1,"decision_"+hashlib.sha256((delegation_id+":approved").encode()).hexdigest()[:24],delegation_id,selected,principal.principal_id,str(reason)[:2000],utc_now(),spec_id,"event_"+hashlib.sha256((delegation_id+":approved").encode()).hexdigest()[:24])
        task_id=self._task_id(delegation_id);intent={"parent_task_id":parent_task_id,"proposal":proposal.to_dict(),"spec":spec.to_dict(),"decision":record.to_dict(),"delegated_task_id":task_id}
        op=FilesystemOperation(1,"operation_"+hashlib.sha256((delegation_id+":materialize").encode()).hexdigest()[:24],"delegation_materialization",delegation_id,intent,utc_now())
        journal=FilesystemOperationJournal(project);journal.start(op)
        link=self._materialize(project,store,proposal,spec,record,parent)
        self._emit_materialization_events(project,proposal,record,link);journal.commit(op.operation_id,utc_now())
        return record,link
    def continue_parent(self,project_name,parent_task_id,delegation_id,artifact_ids,*,principal,instruction=None,carry_source_snapshot=False):
        self.authorization.require(principal,Capability.DELEGATION_CONTINUE,project_name)
        if principal.principal_type==PrincipalType.AGENT:raise DelegationTransitionError("agent_continuation_forbidden")
        if not isinstance(carry_source_snapshot,bool):raise DelegationTransitionError("continuation_carry_flag_invalid")
        instruction=normalize_continuation_instruction(instruction,self.limits)
        project=ProjectStore.from_name(self.projects_root,project_name);store=DelegationStore(project);link=store.get_link(parent_task_id,delegation_id);tasks=TaskStore(project);parent=tasks.get_task(parent_task_id).state;specialist=tasks.get_task(link.delegated_task_id).state
        self._require_parent_continuable(project,parent);self._require_human_accepted(project,specialist.id,"specialist_not_human_accepted")
        ids=tuple(dict.fromkeys(str(x) for x in artifact_ids))
        if not ids:raise DelegationTransitionError("continuation_artifacts_required")
        artifacts=ArtifactStore(project)
        for aid in ids:
            artifact=artifacts.get_artifact(specialist.id,aid)
            if not self.artifact_service.is_fresh(project,artifact) or self.artifact_service._accepted_decision(artifacts,specialist.id,aid) is None:raise DelegationTransitionError("continuation_artifact_not_accepted")
        source_snapshot=self.source_snapshot_binding(project,parent) if carry_source_snapshot else None
        cid="continuation_"+hashlib.sha256((delegation_id+":"+":".join(sorted(ids))+f":{parent.attempt}").encode()).hexdigest()[:24]
        record=TaskContinuationRequest(1,cid,parent_task_id,parent.attempt,delegation_id,specialist.id,ids,principal.principal_id,utc_now(),ContinuationStatus.CREATED,f"event_{uuid.uuid4().hex}",instruction,continuation_instruction_fingerprint(instruction) if instruction is not None else None,source_snapshot)
        intent={"continuation":record.to_dict(),"artifact_ids":list(ids)};op=FilesystemOperation(1,"operation_"+hashlib.sha256(cid.encode()).hexdigest()[:24],"parent_continuation",cid,intent,utc_now());journal=FilesystemOperationJournal(project);journal.start(op)
        try:store.create_continuation(parent_task_id,record)
        except FileExistsError:
            old=next((x for x in store.continuations(parent_task_id)[0] if x.continuation_id==cid),None)
            if old is None or old.artifact_ids!=ids or old.instruction!=record.instruction or old.source_snapshot!=record.source_snapshot:raise DelegationTransitionError("continuation_reconciliation_ambiguous")
            record=old
        self._resume_continuation(project,record)
        self._emit_continuation_event(project,record);journal.commit(op.operation_id,utc_now());return record
    def details(self,project_name,parent_task_id):
        project=ProjectStore.from_name(self.projects_root,project_name);store=DelegationStore(project);proposals,pi=store.proposals(parent_task_id);decisions,di=store.decisions(parent_task_id);specs,si=store.specs(parent_task_id);links,li=store.links(parent_task_id);continuations,ci=store.continuations(parent_task_id);db={x.delegation_id:x for x in decisions};sb={x.delegation_id:x for x in specs};lb={x.delegation_id:x for x in links};tasks=TaskStore(project);parent=tasks.get_task(parent_task_id).state;out=[]
        for p in proposals:
            d=db.get(p.delegation_id);l=lb.get(p.delegation_id);status=d.decision.value if d else "proposed";specialist=None
            if d is None:
                try:self._require_source_current(project,p,parent)
                except (OSError,ValueError):status="stale"
            if l:
                specialist=tasks.get_task(l.delegated_task_id).state.to_dict();reviews,_=ReviewStore(project).scan(l.delegated_task_id);accepted=any(x.status==ReviewStatus.ACCEPTED for x in reviews);status="completed" if accepted else "materialized" if specialist["status"]=="queued" else "running" if specialist["status"]=="running" else "awaiting_artifact" if specialist["status"]=="succeeded" else specialist["status"]
                artifact_details=self.artifact_service.details(project_name,l.delegated_task_id);routings,_=RoutingStore(project).scan(l.delegated_task_id);runs,_=tasks.scan_runs(l.delegated_task_id)
                specialist.update({"human_review_accepted":accepted,"human_reviews":[x.to_dict() for x in reviews],"routing_decisions":[x.to_dict() for x in routings],"execution_runs":[x.state.to_dict() for x in runs],"artifacts":artifact_details["artifacts"],"execution_contexts":artifact_details["execution_contexts"]})
                if not accepted:
                    try:self._require_plan_active(project,parent)
                    except (OSError,ValueError):status="stale"
            item=p.to_dict();item.update({"goal_id":parent.goal_id,"plan_version_id":parent.plan_version_id,"plan_node_id":parent.plan_node_id,"derived_status":status,"decision":d.to_dict() if d else None,"approved_spec":sb[p.delegation_id].to_dict() if p.delegation_id in sb else None,"link":l.to_dict() if l else None,"specialist_task":specialist});out.append(item)
        return {"delegations":out,"continuations":[x.to_dict() for x in continuations],"issues":[x.error for x in (*pi,*di,*si,*li,*ci)]}
    def reconcile_project(self,project_name):
        project=ProjectStore.from_name(self.projects_root,project_name);journal=FilesystemOperationJournal(project);records,issues=journal.scan();result=[]
        for op in records:
            # Remote delivery and policy activation share this journal and reconcile their own operations (#180).
            if op.status=="committed" or op.operation_type not in self.JOURNAL_OPERATION_TYPES:continue
            try:
                if self._reconcile_operation(project,op):result.append(op.operation_id)
            except Exception as e:issues.append((journal.root/op.operation_id,"filesystem_operation_ambiguous",str(e)))
        return result,issues
    def reconcile_operation(self,project_name,operation_id):
        project=ProjectStore.from_name(self.projects_root,project_name);operation=FilesystemOperationJournal(project).get(operation_id)
        if operation.status=="committed":return False
        return self._reconcile_operation(project,operation)
    def _reconcile_operation(self,project,op):
        journal=FilesystemOperationJournal(project)
        if op.operation_type=="delegation_materialization":
            v=op.intent;p=DelegationProposal.from_dict(v["proposal"]);s=ApprovedDelegationSpec.from_dict(v["spec"]);d=DelegationDecision.from_dict(v["decision"]);store=DelegationStore(project);parent=TaskStore(project).get_task(p.parent_task_id).state;link=self._materialize(project,store,p,s,d,parent);self._emit_materialization_events(project,p,d,link)
        elif op.operation_type=="parent_continuation":
            record=TaskContinuationRequest.from_dict(op.intent["continuation"]);self._resume_continuation(project,record);self._emit_continuation_event(project,record)
        else:raise DelegationTransitionError("filesystem_operation_type_unknown")
        journal.commit(op.operation_id,utc_now());return True
    def _emit_materialization_events(self,project,proposal,decision,link):
        self._event(project,DELEGATION_APPROVED,decision.event_id,proposal.parent_task_id,{"delegation_id":proposal.delegation_id,"spec_id":decision.approved_spec_id,"principal_id":decision.principal})
        event_id="event_"+hashlib.sha256((proposal.delegation_id+":materialized").encode()).hexdigest()[:24]
        self._event(project,DELEGATION_MATERIALIZED,event_id,proposal.parent_task_id,{"delegation_id":proposal.delegation_id,"delegated_task_id":link.delegated_task_id})
    def _emit_continuation_event(self,project,record):
        self._event(project,DELEGATION_CONTINUATION_CREATED,record.event_id,record.parent_task_id,{"continuation_id":record.continuation_id,"delegation_id":record.delegation_id,"artifact_ids":list(record.artifact_ids)})
    def _resume_continuation(self,project,record):
        """Forward-reconcile the exact continuation captured by the journal."""
        store=DelegationStore(project);tasks=TaskStore(project)
        link=store.get_link(record.parent_task_id,record.delegation_id)
        if link.delegated_task_id!=record.specialist_task_id:
            raise DelegationTransitionError("continuation_reconciliation_ambiguous")
        specialist=tasks.get_task(record.specialist_task_id).state
        self._require_human_accepted(project,specialist.id,"specialist_not_human_accepted")
        artifact_store=ArtifactStore(project)
        for artifact_id in record.artifact_ids:
            artifact=artifact_store.get_artifact(specialist.id,artifact_id)
            if not self.artifact_service.is_fresh(project,artifact) or self.artifact_service._accepted_decision(artifact_store,specialist.id,artifact_id) is None:
                raise DelegationTransitionError("continuation_artifact_not_accepted")
        current=tasks.get_task(record.parent_task_id).state
        if current.status==TaskStatus.SUCCEEDED and current.attempt==record.source_attempt:
            self._require_parent_continuable(project,current)
            feedback=f"Continue with specialist result from {record.delegation_id}"
            if record.instruction is not None:feedback+=f". Operator continuation instruction is recorded in {record.continuation_id} and delivered in the execution context."
            tasks.requeue_for_review(record.parent_task_id,feedback)
        elif current.status!=TaskStatus.QUEUED or current.attempt!=record.source_attempt:
            raise DelegationTransitionError("continuation_reconciliation_ambiguous")
        for artifact_id in record.artifact_ids:
            self.artifact_service._reconcile_handoff(
                project.project_name,specialist.id,artifact_id,record.parent_task_id,
                created_by=record.created_by,
            )
    def source_snapshot_binding(self,project,parent):
        """Bind the parent's own source-attempt snapshot as explicit provenance.

        Only a completed workspace of *this* parent task and *this* attempt, with
        an operator-taken snapshot, a progression-allowing validation of that same
        workspace and no rejected/rework review is eligible.  Anything else fails
        closed; nothing is guessed.
        """
        workspaces,issues=WorkspaceStore(project).scan(parent.id)
        if issues:raise DelegationTransitionError("continuation_source_workspace_history_corrupt")
        candidates=[x for x in workspaces if x.task_id==parent.id and x.attempt==parent.attempt and x.project==project.project_name]
        completed=[x for x in candidates if x.status==WorkspaceStatus.COMPLETED]
        if len(completed)!=1:raise DelegationTransitionError("continuation_source_workspace_ambiguous" if completed else "continuation_source_workspace_missing")
        workspace=completed[0]
        if not workspace.snapshot_commit:raise DelegationTransitionError("continuation_source_snapshot_missing")
        if not _COMMIT.fullmatch(workspace.snapshot_commit) or not _COMMIT.fullmatch(workspace.base_revision or ""):raise DelegationTransitionError("continuation_source_snapshot_invalid")
        if not workspace.validation_id:raise DelegationTransitionError("continuation_source_validation_missing")
        try:validation=ValidationStore(project).get(parent.id,workspace.validation_id)
        except (OSError,ValueError,TypeError) as error:raise DelegationTransitionError("continuation_source_validation_missing") from error
        if validation.workspace_id!=workspace.workspace_id or not validation.allows_progression:raise DelegationTransitionError("continuation_source_validation_not_passed")
        reviews,review_issues=ReviewStore(project).scan(parent.id)
        if review_issues:raise DelegationTransitionError("continuation_source_review_history_corrupt")
        if any(x.workspace_id==workspace.workspace_id and x.status in {ReviewStatus.REJECTED,ReviewStatus.REWORK_REQUESTED} for x in reviews):raise DelegationTransitionError("continuation_source_snapshot_rejected")
        return {"workspace_id":workspace.workspace_id,"attempt":workspace.attempt,"snapshot_commit":workspace.snapshot_commit,"base_revision":workspace.base_revision,"validation_id":workspace.validation_id}
    def continuation_for_execution(self,project,state):
        """Return the canonical continuation that requeued ``state`` for its next attempt, if any."""
        store=DelegationStore(project);records,issues=store.continuations(state.id)
        if issues:raise DelegationTransitionError("continuation_history_corrupt")
        matches=[x for x in records if x.parent_task_id==state.id and x.source_attempt==state.attempt]
        if len(matches)>1:raise DelegationTransitionError("continuation_reconciliation_ambiguous")
        return matches[0] if matches else None
    def verified_carry(self,project,state,record):
        """Re-verify a continuation's bound snapshot immediately before composing it."""
        bound=record.source_snapshot
        if bound is None:return None
        keys={"workspace_id","attempt","snapshot_commit","base_revision","validation_id"}
        if set(bound)!=keys or bound["attempt"]!=record.source_attempt or record.source_attempt!=state.attempt:raise DelegationTransitionError("continuation_source_snapshot_mismatch")
        try:workspace=WorkspaceStore(project).get(state.id,bound["workspace_id"])
        except (OSError,ValueError,TypeError) as error:raise DelegationTransitionError("continuation_source_snapshot_mismatch") from error
        current={"workspace_id":workspace.workspace_id,"attempt":workspace.attempt,"snapshot_commit":workspace.snapshot_commit,"base_revision":workspace.base_revision,"validation_id":workspace.validation_id}
        if workspace.task_id!=state.id or workspace.project!=project.project_name or current!=bound:raise DelegationTransitionError("continuation_source_snapshot_stale")
        reviews,issues=ReviewStore(project).scan(state.id)
        if issues or any(x.workspace_id==workspace.workspace_id and x.status in {ReviewStatus.REJECTED,ReviewStatus.REWORK_REQUESTED} for x in reviews):raise DelegationTransitionError("continuation_source_snapshot_rejected")
        return {"continuation_id":record.continuation_id,**bound}
    def _materialize(self,project,store,proposal,spec,decision,parent):
        try:store.create_spec(parent.id,spec)
        except FileExistsError:
            existing=next((item for item in store.specs(parent.id)[0] if item.spec_id==spec.spec_id),None)
            if existing!=spec:raise DelegationTransitionError("delegation_spec_reconciliation_ambiguous")
        try:store.create_decision(parent.id,decision)
        except FileExistsError:
            existing=next((item for item in store.decisions(parent.id)[0] if item.decision_id==decision.decision_id),None)
            if existing!=decision:raise DelegationTransitionError("delegation_decision_reconciliation_ambiguous")
        task_id=self._task_id(proposal.delegation_id);tasks=TaskStore(project);excluded=(parent.completed_by,) if spec.exclude_parent_agent and parent.completed_by else ()
        parent_summary=tasks.get_task(parent.id).task_path.read_text(encoding="utf-8")[:2000]
        markdown=f"# Delegated Support Task: {spec.title}\n\nParent task: {parent.id}\nParent goal: {parent.goal_id or 'standalone'}\n\n## Bounded parent summary\n{parent_summary}\n\n## Approved delegation\n{spec.description}\n\nReason: {spec.reason}\nRequired capabilities: {', '.join(spec.required_capabilities)}\nPreferred roles: {', '.join(spec.preferred_roles) or 'none'}\nExpected artifacts: {', '.join(spec.expected_artifact_types) or 'none'}\n\nThis support task is not a DAG node and cannot delegate recursively.\n"
        try:tasks.create_task(markdown,"auto",task_id,0,routing_mode="automatic",required_capabilities=spec.required_capabilities,preferred_capabilities=spec.preferred_capabilities,excluded_agents=excluded,goal_id=parent.goal_id,plan_id=parent.plan_id,plan_version_id=parent.plan_version_id,plan_version=parent.plan_version,plan_node_id=parent.plan_node_id,preferred_roles=spec.preferred_roles,task_category="support_task",parent_task_id=parent.id,delegation_id=proposal.delegation_id,delegation_depth=proposal.depth,approved_delegation_spec_id=spec.spec_id)
        except FileExistsError:
            old=tasks.get_task(task_id).state
            if old.delegation_id!=proposal.delegation_id or old.approved_delegation_spec_id!=spec.spec_id:raise DelegationTransitionError("delegated_task_reconciliation_ambiguous")
        link=DelegatedTaskLink(1,proposal.delegation_id,parent.id,task_id,proposal.depth,spec.spec_id,decision.created_at)
        try:return store.create_link(link)
        except FileExistsError:
            old=store.get_link(parent.id,proposal.delegation_id)
            if old!=link:raise DelegationTransitionError("delegation_link_reconciliation_ambiguous")
            return old
    def _approved_values(self,p,m):
        m=m or {};allowed={"title","description","reason","required_capabilities","preferred_capabilities","preferred_roles","expected_artifact_types"}
        if set(m)-allowed:raise DelegationTransitionError("delegation_modified_fields_invalid")
        title=str(m.get("title",p.title)).strip();desc=str(m.get("description",p.description)).strip();reason=str(m.get("reason",p.reason)).strip()
        if not title or len(title)>self.limits.max_title_chars or not desc or len(desc)>self.limits.max_description_chars or not reason or len(reason)>self.limits.max_reason_chars:raise DelegationTransitionError("delegation_modified_text_invalid")
        req=parse_agent_capabilities(m.get("required_capabilities",p.required_capabilities),field_name="delegation required_capabilities");pref=parse_agent_capabilities(m.get("preferred_capabilities",p.preferred_capabilities),field_name="delegation preferred_capabilities",allow_empty=True);roles=parse_agent_roles(m.get("preferred_roles",p.preferred_roles),field_name="delegation preferred_roles");arts=tuple(ArtifactType(x) for x in m.get("expected_artifact_types",p.expected_artifact_types))
        if len(arts)!=len(set(arts)):raise DelegationTransitionError("delegation_artifact_types_duplicate")
        return title,desc,reason,tuple(x.value for x in req),tuple(x.value for x in pref),tuple(x.value for x in roles),tuple(x.value for x in arts)
    def _require_source_current(self,project,p,parent):
        if parent.attempt!=p.parent_attempt or parent.status!=TaskStatus.SUCCEEDED or parent.completed_by!=p.proposed_by_agent:raise DelegationTransitionError("delegation_source_stale")
        contexts,_=ArtifactStore(project).contexts(parent.id);context=next((x for x in contexts if x.context_id==p.source_context_id),None)
        if context is None or context.content_fingerprint!=p.source_fingerprint:raise DelegationTransitionError("delegation_source_context_stale")
        reviews,_=ReviewStore(project).scan(parent.id)
        if any(x.status==ReviewStatus.ACCEPTED for x in reviews):raise DelegationTransitionError("accepted_parent_delegation_forbidden")
        self._require_plan_active(project,parent)
    def _budget(self,project,p,parent):
        store=DelegationStore(project);links,_=store.links(parent.id)
        policy=self.policy_service.resolve(project.project_name) if self.policy_service else None
        per_task=min(self.limits.max_delegations_per_task,policy.rules.delegation.max_delegations_per_task) if policy else self.limits.max_delegations_per_task
        per_plan=min(self.limits.max_delegated_tasks_per_plan,policy.rules.delegation.max_delegated_tasks_per_plan) if policy else self.limits.max_delegated_tasks_per_plan
        if len(links)>=per_task:raise DelegationTransitionError("delegation_parent_budget_exceeded")
        if parent.plan_version_id:
            all_links,_=store.all_links();count=sum(1 for x in all_links if TaskStore(project).get_task(x.parent_task_id).state.plan_version_id==parent.plan_version_id)
            if count>=per_plan:raise DelegationTransitionError("delegation_plan_budget_exceeded")
    def _require_parent_continuable(self,project,parent):
        if parent.status in {TaskStatus.RUNNING,TaskStatus.CANCEL_REQUESTED}:raise DelegationTransitionError("parent_running")
        if parent.status!=TaskStatus.SUCCEEDED:raise DelegationTransitionError("parent_not_continuable")
        reviews,_=ReviewStore(project).scan(parent.id)
        if any(x.status==ReviewStatus.ACCEPTED for x in reviews):raise DelegationTransitionError("accepted_parent_continuation_forbidden")
        self._require_plan_active(project,parent)
    @staticmethod
    def _require_human_accepted(project,task_id,error):
        reviews,_=ReviewStore(project).scan(task_id)
        if not any(x.status==ReviewStatus.ACCEPTED for x in reviews):raise DelegationTransitionError(error)
    @staticmethod
    def _require_plan_active(project,state):
        if not state.plan_version_id:return
        status=PlanStore(project).get_execution(state.goal_id,state.plan_version_id).status
        if status not in {PlanExecutionStatus.ACTIVE,PlanExecutionStatus.BLOCKED}:raise DelegationTransitionError("delegation_parent_plan_not_active")
    @staticmethod
    def _task_id(d):return "task_delegate_"+hashlib.sha256(d.encode()).hexdigest()[:24]
    @staticmethod
    def _link_or_none(store,t,d):
        try:return store.get_link(t,d)
        except OSError:return None
    def _event(self,project,name,event_id,task_id,payload):self.dispatcher_factory(project).emit(Event(name,utc_now(),project.project_name,task_id=task_id,event_id=event_id,payload=payload))
