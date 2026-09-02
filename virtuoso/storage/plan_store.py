"""Project-local immutable goals/plans and mutable execution links."""
import json, re
from virtuoso.core.planning import Goal, PlanProposal, ApprovedPlanVersion, PlanExecution, PlanNodeAction, PlanNodeTaskLink, PlanDecision, PlanExecutionStatus, PlanIntegrationRecord, PlanIntegrationStatus, PlanPublishRecord, PlanPublishStatus, PlanReplanRequest, PlanComparison, PlanTransition, PlanTransitionStatus, source_request_fingerprint, validate_approved_plan_version
from virtuoso.core.plan_critic import PlanCriticResult, validate_plan_critic_result
from .filesystem import atomic_create_json, atomic_write_json
from .locking import FileLock
from .project_store import ProjectBoundaryError, ProjectStore

SAFE=re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
INTEGRATION_TRANSITIONS={
    PlanIntegrationStatus.COMPOSING:{PlanIntegrationStatus.COMPOSED,PlanIntegrationStatus.CONFLICTED,PlanIntegrationStatus.FAILED,PlanIntegrationStatus.SUPERSEDED},
    PlanIntegrationStatus.COMPOSED:{PlanIntegrationStatus.READY,PlanIntegrationStatus.VALIDATION_FAILED,PlanIntegrationStatus.SUPERSEDED},
    PlanIntegrationStatus.VALIDATION_FAILED:{PlanIntegrationStatus.READY,PlanIntegrationStatus.VALIDATION_FAILED,PlanIntegrationStatus.SUPERSEDED},
    PlanIntegrationStatus.READY:{PlanIntegrationStatus.READY,PlanIntegrationStatus.VALIDATION_FAILED,PlanIntegrationStatus.SUPERSEDED},
    PlanIntegrationStatus.CONFLICTED:{PlanIntegrationStatus.SUPERSEDED},
    PlanIntegrationStatus.FAILED:{PlanIntegrationStatus.SUPERSEDED},
    PlanIntegrationStatus.SUPERSEDED:set(),
}
PUBLISH_TRANSITIONS={
    PlanPublishStatus.PROPOSED:{PlanPublishStatus.CHECKING,PlanPublishStatus.FAILED,PlanPublishStatus.CANCELLED,PlanPublishStatus.SUPERSEDED},
    PlanPublishStatus.CHECKING:{PlanPublishStatus.READY,PlanPublishStatus.CONFLICTED,PlanPublishStatus.FAILED,PlanPublishStatus.SUPERSEDED},
    PlanPublishStatus.READY:{PlanPublishStatus.CHECKING,PlanPublishStatus.AUTHORIZED,PlanPublishStatus.FAILED,PlanPublishStatus.CANCELLED,PlanPublishStatus.SUPERSEDED},
    PlanPublishStatus.CONFLICTED:{PlanPublishStatus.CHECKING,PlanPublishStatus.CANCELLED,PlanPublishStatus.SUPERSEDED},
    PlanPublishStatus.FAILED:{PlanPublishStatus.CHECKING,PlanPublishStatus.CANCELLED,PlanPublishStatus.SUPERSEDED},
    PlanPublishStatus.AUTHORIZED:{PlanPublishStatus.PUBLISHED,PlanPublishStatus.FAILED,PlanPublishStatus.SUPERSEDED},
    PlanPublishStatus.PUBLISHED:set(),PlanPublishStatus.CANCELLED:set(),PlanPublishStatus.SUPERSEDED:set(),
}
TRANSITION_TRANSITIONS={
    PlanTransitionStatus.PROPOSED:{PlanTransitionStatus.APPROVED,PlanTransitionStatus.FAILED},
    PlanTransitionStatus.APPROVED:{PlanTransitionStatus.ACTIVATED,PlanTransitionStatus.BLOCKED,PlanTransitionStatus.FAILED},
    PlanTransitionStatus.BLOCKED:{PlanTransitionStatus.ACTIVATED,PlanTransitionStatus.BLOCKED,PlanTransitionStatus.FAILED},
    PlanTransitionStatus.ACTIVATED:{PlanTransitionStatus.COMPLETED,PlanTransitionStatus.FAILED},
    PlanTransitionStatus.COMPLETED:set(),PlanTransitionStatus.FAILED:set(),
}
class PlanStoreIssue:
    def __init__(self,project,path,record_type,error): self.project=project; self.path=path; self.record_type=record_type; self.error=error

class PlanStore:
    def __init__(self,project:ProjectStore): self.project=project; self.root=project.ai_dir/"goals"
    def create_goal(self,goal):
        self._validate_goal(goal)
        path=self._goal_root(goal.goal_id)/"goal.json"; path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,goal.to_dict()): raise FileExistsError(goal.goal_id)
        return goal
    def get_goal(self,goal_id):
        value=Goal.from_dict(self._read(self._goal_root(goal_id)/"goal.json")); self._identity(value.goal_id,goal_id); self._validate_goal(value); return value
    def update_goal(self,goal):
        current=self.get_goal(goal.goal_id); self._validate_goal(goal,current)
        atomic_write_json(self._goal_root(goal.goal_id)/"goal.json",goal.to_dict()); return goal
    def create_proposal(self,value):
        path=self._goal_root(value.goal_id)/"plans"/f"{value.plan_id}.json"; path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,value.to_dict()): raise FileExistsError(value.plan_id)
        return value
    def get_proposal(self,goal_id,plan_id):
        value=PlanProposal.from_dict(self._read(self._goal_root(goal_id)/"plans"/f"{plan_id}.json")); self._identity(value.plan_id,plan_id); return value
    def proposals(self,goal_id): return self._scan(self._goal_root(goal_id)/"plans","plan_*.json",PlanProposal.from_dict,"plan_proposal")
    def create_critic_result(self,value):
        validate_plan_critic_result(value)
        self._validate_critic_proposal_binding(value)
        path=self._goal_root(value.goal_id)/"reviews"/f"{value.critic_id}.json"; path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,value.to_dict()): raise FileExistsError(value.critic_id)
        return value
    def get_critic_result(self,goal_id,critic_id):
        value=self._critic_result_from_dict(self._read(self._goal_root(goal_id)/"reviews"/f"{critic_id}.json")); self._identity(value.critic_id,critic_id); self._identity(value.goal_id,goal_id); return value
    def critic_results(self,goal_id): return self._scan(self._goal_root(goal_id)/"reviews","critic_*.json",self._critic_result_from_dict,"plan_critic_result")
    def create_version(self,value):
        validate_approved_plan_version(value)
        path=self._goal_root(value.goal_id)/"approved"/f"{value.version_id}.json"; path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,value.to_dict()): raise FileExistsError(value.version_id)
        execution=PlanExecution(1,value.version_id,value.goal_id,value.project,PlanExecutionStatus.APPROVED)
        atomic_create_json(self._execution_path(value.goal_id,value.version_id),execution.to_dict())
        return value
    def get_version(self,goal_id,version_id):
        value=ApprovedPlanVersion.from_dict(self._read(self._goal_root(goal_id)/"approved"/f"{version_id}.json")); self._identity(value.version_id,version_id); return value
    def versions(self,goal_id): return self._scan(self._goal_root(goal_id)/"approved","plan_version_*.json",ApprovedPlanVersion.from_dict,"approved_plan")
    def get_execution(self,goal_id,version_id): return PlanExecution.from_dict(self._read(self._execution_path(goal_id,version_id)))
    def ensure_execution(self,version):
        path=self._execution_path(version.goal_id,version.version_id)
        expected=PlanExecution(1,version.version_id,version.goal_id,version.project,PlanExecutionStatus.APPROVED)
        if atomic_create_json(path,expected.to_dict()): return expected
        current=self.get_execution(version.goal_id,version.version_id)
        if (current.goal_id,current.project)!=(version.goal_id,version.project): raise ValueError("Plan execution identity mismatch")
        return current
    def update_execution(self,value): atomic_write_json(self._execution_path(value.goal_id,value.version_id),value.to_dict()); return value
    def create_link(self,link):
        path=self._link_path(link.goal_id,link.version_id,link.node_id); path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,link.to_dict()):
            existing=self.get_link(link.goal_id,link.version_id,link.node_id)
            if existing.task_id!=link.task_id: raise ValueError("Plan node link collision")
            return existing
        return link
    def get_link(self,goal_id,version_id,node_id): return PlanNodeTaskLink.from_dict(self._read(self._link_path(goal_id,version_id,node_id)))
    def links(self,goal_id,version_id): return self._scan(self._goal_root(goal_id)/"links"/version_id,"node_*.json",PlanNodeTaskLink.from_dict,"plan_task_link")
    def create_replan_request(self,value):
        path=self._goal_root(value.goal_id)/"replans"/f"{value.request_id}.json"; path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,value.to_dict()): raise FileExistsError(value.request_id)
        return value
    def get_replan_request(self,goal_id,request_id):
        value=PlanReplanRequest.from_dict(self._read(self._goal_root(goal_id)/"replans"/f"{request_id}.json")); self._identity(value.request_id,request_id); return value
    def replan_requests(self,goal_id): return self._scan(self._goal_root(goal_id)/"replans","replan_*.json",PlanReplanRequest.from_dict,"plan_replan_request")
    def create_comparison(self,value):
        path=self._goal_root(value.goal_id)/"comparisons"/f"{value.comparison_id}.json"; path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,value.to_dict()): raise FileExistsError(value.comparison_id)
        return value
    def get_comparison(self,goal_id,comparison_id):
        value=PlanComparison.from_dict(self._read(self._goal_root(goal_id)/"comparisons"/f"{comparison_id}.json")); self._identity(value.comparison_id,comparison_id); return value
    def comparisons(self,goal_id): return self._scan(self._goal_root(goal_id)/"comparisons","comparison_*.json",PlanComparison.from_dict,"plan_comparison")
    def create_transition(self,value):
        path=self._goal_root(value.goal_id)/"transitions"/f"{value.transition_id}.json"; path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,value.to_dict()): raise FileExistsError(value.transition_id)
        return value
    def get_transition(self,goal_id,transition_id):
        value=PlanTransition.from_dict(self._read(self._goal_root(goal_id)/"transitions"/f"{transition_id}.json")); self._identity(value.transition_id,transition_id); return value
    def transition_for_version(self,goal_id,version_id):
        values,issues=self.transitions(goal_id); return next((item for item in values if item.to_version==version_id),None),issues
    def transitions(self,goal_id):
        root=self._goal_root(goal_id)/"transitions"; values=[]; issues=[]
        if not root.is_dir(): return values,issues
        for path in sorted(root.glob("transition_*.json")):
            try:
                raw=self._read(path)
                try:
                    for action in raw.get("node_actions", ()): PlanNodeAction.from_dict(action)
                except Exception as error:
                    issues.append(PlanStoreIssue(self.project.project_name,path,"plan_transition_action",str(error)))
                    continue
                values.append(PlanTransition.from_dict(raw))
            except Exception as error: issues.append(PlanStoreIssue(self.project.project_name,path,"plan_transition",str(error)))
        return values,issues
    def update_transition(self,value):
        current=self.get_transition(value.goal_id,value.transition_id)
        if (current.from_version,current.to_version,current.comparison_id,current.node_actions,current.created_by,current.created_at)!=(value.from_version,value.to_version,value.comparison_id,value.node_actions,value.created_by,value.created_at): raise ValueError("Plan transition source is immutable")
        if value.status!=current.status and value.status not in TRANSITION_TRANSITIONS[current.status]: raise ValueError("Invalid plan transition status")
        atomic_write_json(self._goal_root(value.goal_id)/"transitions"/f"{value.transition_id}.json",value.to_dict()); return value
    def create_decision(self,value):
        path=self._goal_root(value.goal_id)/"decisions"/f"{value.decision_id}.json"; path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,value.to_dict()): raise FileExistsError(value.decision_id)
        return value
    def decisions(self,goal_id): return self._scan(self._goal_root(goal_id)/"decisions","decision_*.json",PlanDecision.from_dict,"plan_decision")
    def create_integration(self,value):
        path=self._goal_root(value.goal_id)/"integrations"/f"{value.integration_id}.json"; path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,value.to_dict()): raise FileExistsError(value.integration_id)
        return value
    def get_integration(self,goal_id,integration_id):
        value=PlanIntegrationRecord.from_dict(self._read(self._goal_root(goal_id)/"integrations"/f"{integration_id}.json")); self._identity(value.integration_id,integration_id); return value
    def update_integration(self,value):
        current=self.get_integration(value.goal_id,value.integration_id)
        if (current.plan_version_id,current.node_snapshots,current.composition_order,current.base_target_branch,current.base_target_head)!=(value.plan_version_id,value.node_snapshots,value.composition_order,value.base_target_branch,value.base_target_head): raise ValueError("Plan integration source is immutable")
        if value.status!=current.status and value.status not in INTEGRATION_TRANSITIONS[current.status]:raise ValueError("Invalid plan integration transition")
        atomic_write_json(self._goal_root(value.goal_id)/"integrations"/f"{value.integration_id}.json",value.to_dict()); return value
    def integrations(self,goal_id): return self._scan(self._goal_root(goal_id)/"integrations","integration_*.json",PlanIntegrationRecord.from_dict,"plan_integration")
    def create_publish(self,value):
        path=self._goal_root(value.goal_id)/"publishes"/f"{value.publish_id}.json"; path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,value.to_dict()): raise FileExistsError(value.publish_id)
        return value
    def get_publish(self,goal_id,publish_id):
        value=PlanPublishRecord.from_dict(self._read(self._goal_root(goal_id)/"publishes"/f"{publish_id}.json")); self._identity(value.publish_id,publish_id); return value
    def update_publish(self,value):
        current=self.get_publish(value.goal_id,value.publish_id)
        if (current.plan_version_id,current.integration_id,current.source_commit,current.target_branch)!=(value.plan_version_id,value.integration_id,value.source_commit,value.target_branch): raise ValueError("Plan publish source and target are immutable")
        if value.status!=current.status and value.status not in PUBLISH_TRANSITIONS[current.status]:raise ValueError("Invalid plan publish transition")
        atomic_write_json(self._goal_root(value.goal_id)/"publishes"/f"{value.publish_id}.json",value.to_dict()); return value
    def publishes(self,goal_id): return self._scan(self._goal_root(goal_id)/"publishes","plan_publish_*.json",PlanPublishRecord.from_dict,"plan_publish")
    def scan_goals(self):
        values=[]; issues=[]
        if not self.root.is_dir(): return values,issues
        for path in sorted(self.root.glob("goal_*/goal.json")):
            try: values.append(Goal.from_dict(self._read(path)))
            except Exception as error: issues.append(PlanStoreIssue(self.project.project_name,path,"goal",str(error)))
        return values,issues
    def scan_issues(self):
        goals,issues=self.scan_goals()
        for goal in goals:
            for scanner in (self.proposals,self.critic_results,self.versions,self.decisions,self.replan_requests,self.comparisons,self.transitions,self.integrations,self.publishes):
                _,selected=scanner(goal.goal_id); issues.extend(selected)
            versions,_=self.versions(goal.goal_id)
            for version in versions:
                _,selected=self.links(goal.goal_id,version.version_id); issues.extend(selected)
                try:self.get_execution(goal.goal_id,version.version_id)
                except (OSError,ValueError,TypeError) as error:issues.append(PlanStoreIssue(self.project.project_name,self._execution_path(goal.goal_id,version.version_id),"plan_execution",str(error)))
        return issues
    def operation_lock(self,goal_id): return FileLock(self.project.ai_dir/"locks"/f"goal-{goal_id}.lock",owner="goal:operation",timeout_seconds=5,stale_after_seconds=300)
    def _scan(self,root,pattern,parser,kind):
        values=[]; issues=[]
        if not root.is_dir(): return values,issues
        for path in sorted(root.glob(pattern)):
            try: values.append(parser(self._read(path)))
            except Exception as error: issues.append(PlanStoreIssue(self.project.project_name,path,kind,str(error)))
        return values,issues
    @staticmethod
    def _read(path):
        with path.open(encoding="utf-8") as handle: value=json.load(handle)
        if not isinstance(value,dict): raise ValueError("Planning record must be object")
        return value
    def _goal_root(self,goal_id): self._validate(goal_id); return (self.root/goal_id).resolve()
    def _critic_result_from_dict(self,value):
        result=PlanCriticResult.from_dict(value); self._validate_critic_proposal_binding(result); return result
    def _validate_critic_proposal_binding(self,value):
        proposal=self.get_proposal(value.goal_id,value.plan_id)
        if proposal.goal_id!=value.goal_id or proposal.project!=self.project.project_name or proposal.schema_version!=2:
            raise ValueError("Plan critic proposal binding mismatch")
        task_keys={item.node_key for item in proposal.nodes}; epic_keys={item.epic_key for item in proposal.epics}
        key_by_id={item.node_id:item.node_key for item in proposal.nodes}
        edges={(key_by_id[item.from_node],key_by_id[item.to_node]) for item in proposal.edges}
        for finding in value.findings:
            if not set(finding.affected_task_keys)<=task_keys: raise ValueError("Plan critic task reference mismatch")
            if not set(finding.affected_epic_keys)<=epic_keys: raise ValueError("Plan critic epic reference mismatch")
            referenced={(item.prerequisite_task_key,item.dependent_task_key) for item in finding.affected_dependency_edges}
            if not referenced<=edges: raise ValueError("Plan critic dependency reference mismatch")
    def _execution_path(self,goal_id,version_id): self._validate(version_id); return self._goal_root(goal_id)/"executions"/f"{version_id}.json"
    def _link_path(self,goal_id,version_id,node_id): self._validate(version_id); self._validate(node_id); return self._goal_root(goal_id)/"links"/version_id/f"{node_id}.json"
    @staticmethod
    def _validate(value):
        if not SAFE.fullmatch(value): raise ProjectBoundaryError("Invalid planning identity")
    @staticmethod
    def _identity(value,expected):
        if value!=expected: raise ValueError("Planning identity mismatch")
    @staticmethod
    def _validate_goal(goal,current=None):
        if goal.schema_version not in {1,2} or type(goal.revision) is not int or goal.revision<1:
            raise ValueError("goal_schema_or_revision_invalid")
        if not isinstance(goal.title,str) or not goal.title.strip() or len(goal.title)>300 or not isinstance(goal.description,str) or not goal.description.strip() or len(goal.description)>32000:
            raise ValueError("goal_objective_invalid")
        if goal.schema_version==2:
            if not isinstance(goal.source_request,str) or not goal.source_request.strip() or len(goal.source_request)>32000 or goal.source_request_fingerprint!=source_request_fingerprint(goal.source_request) or not goal.updated_at:
                raise ValueError("goal_source_request_invalid")
        if current is None:return
        if (goal.goal_id,goal.project,goal.created_by,goal.created_at)!=(current.goal_id,current.project,current.created_by,current.created_at):
            raise ValueError("goal_identity_is_immutable")
        objective_changed=(goal.title,goal.description,goal.source_request)!=(current.title,current.description,current.source_request)
        expected_revision=current.revision+1 if objective_changed else current.revision
        if goal.revision!=expected_revision:
            raise ValueError("goal_revision_mismatch")
        if objective_changed and goal.schema_version!=2:
            raise ValueError("goal_objective_change_requires_schema_v2")
        if goal.schema_version==2 and (objective_changed or goal.status!=current.status) and goal.updated_at==current.updated_at:
            raise ValueError("goal_updated_at_mismatch")
