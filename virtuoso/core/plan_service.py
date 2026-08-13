"""Human-approved advisory plan and deterministic DAG scheduler boundary."""
import hashlib
import uuid
from dataclasses import replace
from pathlib import Path
from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.core.authorization import AuthorizationService, Capability, Principal
from virtuoso.core.events import Event
from virtuoso.core.models import ReviewStatus, TaskStatus
from virtuoso.core.outbox import EventOutboxReconciler
from virtuoso.core.planning import (
    ApprovedPlanVersion,
    Goal,
    GoalStatus,
    PlanDecision,
    PlanDecisionStatus,
    PlanExecutionStatus,
    PlanNodeTaskLink,
    PlanProposal,
    PlanProposalStatus,
    PlannerContext,
    PlannerExecutionError,
    PlannerResultError,
    parse_plan_output,
    goal_fingerprint,
    utc_now,
    validate_dag,
)
from virtuoso.planners.registry import PlannerConfigError, PlannerRegistry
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
PLAN_EVENTS=(PLAN_GENERATED,PLAN_FAILED,PLAN_APPROVED,PLAN_MODIFIED,PLAN_REJECTED,PLAN_ACTIVATED,PLAN_COMPLETED,PLAN_BLOCKED,PLAN_CANCELLED)

class InvalidPlanTransition(ValueError): pass

class PlanService:
    def __init__(self,*,projects_root:Path,agent_registry,planner_registry:PlannerRegistry,
                 authorization:AuthorizationService,dispatcher_factory,event_retry_seconds=30):
        self.projects_root=Path(projects_root); self.agent_registry=agent_registry
        self.planner_registry=planner_registry; self.authorization=authorization
        self.dispatcher_factory=dispatcher_factory; self.event_retry_seconds=event_retry_seconds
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
        goal=Goal(1,f"goal_{uuid.uuid4().hex}",project_name,title.strip(),description.strip(),principal.principal_id,utc_now())
        return PlanStore(project).create_goal(goal)
    def generate(self,project_name,goal_id,*,principal,planner_name=None):
        self.authorization.require(principal,Capability.PLAN_GENERATE,project_name)
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project); goal=store.get_goal(goal_id)
        context=self._context(project,goal); definition=self.planner_registry.definition(planner_name)
        try:
            proposal=self.planner_registry.get(planner_name).plan(context)
            if proposal.goal_id!=goal_id or proposal.project!=project_name or proposal.source_fingerprint!=context.source_fingerprint or proposal.status!=PlanProposalStatus.GENERATED:
                raise PlannerResultError("Planner returned mismatched proposal identity")
            event=PLAN_GENERATED
        except (PlannerConfigError,PlannerExecutionError,PlannerResultError,OSError,ValueError) as error:
            proposal=PlanProposal.failed(context,definition.name,definition.version,error); event=PLAN_FAILED
        store.create_proposal(proposal); self._audit(project,event,proposal.event_id,goal_id,{"plan_id":proposal.plan_id,"status":proposal.status.value,"planner":proposal.planner,"principal_id":principal.principal_id})
        return proposal
    def decide(self,project_name,goal_id,plan_id,decision,*,principal,reason="",modified_output=None):
        self.authorization.require(principal,Capability.PLAN_DECIDE,project_name)
        try: selected=PlanDecisionStatus(decision)
        except ValueError as error: raise ValueError("Plan decision is invalid") from error
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project)
        with store.operation_lock(goal_id):
            goal=store.get_goal(goal_id); proposal=store.get_proposal(goal_id,plan_id)
            if proposal.status!=PlanProposalStatus.GENERATED: raise InvalidPlanTransition("Only generated plans can be decided")
            if proposal.source_fingerprint!=self._context(project,goal).source_fingerprint: raise InvalidPlanTransition("plan_proposal_stale")
            if any(item.plan_id==plan_id for item in store.decisions(goal_id)[0]): raise InvalidPlanTransition("Plan already decided")
            version=None
            if selected in {PlanDecisionStatus.APPROVED,PlanDecisionStatus.MODIFIED}:
                nodes,edges,summary=proposal.nodes,proposal.edges,proposal.summary
                if selected==PlanDecisionStatus.MODIFIED:
                    if not modified_output: raise ValueError("Modified approval requires plan JSON")
                    parsed=parse_plan_output(modified_output,self._context(project,goal),planner="operator",planner_version="human",max_nodes=100,max_edges=1000,max_node_description_chars=20000,max_plan_bytes=2*1024*1024)
                    nodes,edges,summary=parsed.nodes,parsed.edges,parsed.summary
                validate_dag(nodes,edges)
                versions,_=store.versions(goal_id); current=max(versions,key=lambda x:x.version,default=None)
                if current:
                    current_execution = store.get_execution(
                        goal_id, current.version_id
                    )
                    if current_execution.status in {
                        PlanExecutionStatus.APPROVED,
                        PlanExecutionStatus.ACTIVE,
                    }:
                        raise InvalidPlanTransition("active_plan_not_settled")
                version=ApprovedPlanVersion(1,f"plan_version_{uuid.uuid4().hex}",goal_id,project_name,plan_id,
                    (current.version+1 if current else 1),(current.version_id if current else None),selected,summary,nodes,edges,
                    principal.principal_id,str(reason)[:2000],utc_now(),f"event_{uuid.uuid4().hex}")
                store.create_version(version); store.update_goal(replace(goal,status=GoalStatus.OPEN))
                if current:
                    prior = store.get_execution(goal_id, current.version_id)
                    if prior.status in {
                        PlanExecutionStatus.COMPLETED,
                        PlanExecutionStatus.BLOCKED,
                        PlanExecutionStatus.CANCELLED,
                    }:
                        store.update_execution(replace(
                            prior, status=PlanExecutionStatus.SUPERSEDED
                        ))
            record=PlanDecision(1,f"decision_{uuid.uuid4().hex}",goal_id,plan_id,project_name,selected,principal.principal_id,utc_now(),str(reason)[:2000],version.version_id if version else None,f"event_{uuid.uuid4().hex}")
            store.create_decision(record)
        event={PlanDecisionStatus.APPROVED:PLAN_APPROVED,PlanDecisionStatus.MODIFIED:PLAN_MODIFIED,PlanDecisionStatus.REJECTED:PLAN_REJECTED}[selected]
        if version: self._durable(project,event,version.event_id,goal_id,version.version_id,principal.principal_id,{"goal_id":goal_id,"plan_id":plan_id,"version_id":version.version_id,"version":version.version,"principal_id":principal.principal_id})
        else: self._audit(project,event,record.event_id,goal_id,{"goal_id":goal_id,"plan_id":plan_id,"principal_id":principal.principal_id})
        return record,version
    def activate(self,project_name,goal_id,version_id,*,principal):
        self.authorization.require(principal,Capability.PLAN_EXECUTE,project_name)
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project)
        with store.operation_lock(goal_id):
            version=store.get_version(goal_id,version_id); execution=store.get_execution(goal_id,version_id)
            if execution.status==PlanExecutionStatus.COMPLETED: return execution
            self._materialize(project,store,version)
            execution=replace(execution,status=PlanExecutionStatus.ACTIVE,activated_at=execution.activated_at or utc_now(),failure_reason=None)
            store.update_execution(execution); store.update_goal(replace(store.get_goal(goal_id),status=GoalStatus.ACTIVE))
        self._audit(project,PLAN_ACTIVATED,f"event_{uuid.uuid4().hex}",goal_id,{"version_id":version_id,"principal_id":principal.principal_id})
        return self.reconcile_version(project_name,goal_id,version_id)
    def reconcile_project(self,project_name):
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project); results=[]
        goals,issues=store.scan_goals()
        for goal in goals:
            versions,_=store.versions(goal.goal_id)
            for version in versions:
                execution=store.get_execution(goal.goal_id,version.version_id)
                if execution.status in {PlanExecutionStatus.ACTIVE,PlanExecutionStatus.BLOCKED}: results.append(self.reconcile_version(project_name,goal.goal_id,version.version_id))
        return results
    def cancel(self,project_name,goal_id,version_id,*,principal):
        self.authorization.require(principal,Capability.PLAN_EXECUTE,project_name)
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project)
        with store.operation_lock(goal_id):
            version=store.get_version(goal_id,version_id); execution=store.get_execution(goal_id,version_id)
            if execution.status==PlanExecutionStatus.CANCELLED:return execution
            if execution.status in {PlanExecutionStatus.COMPLETED,PlanExecutionStatus.SUPERSEDED}:raise InvalidPlanTransition("settled_plan_cannot_be_cancelled")
            tasks=TaskStore(project); links,_=store.links(goal_id,version_id)
            states=[tasks.get_task(item.task_id).state for item in links]
            if any(item.status in {TaskStatus.RUNNING,TaskStatus.CANCEL_REQUESTED,TaskStatus.RETRY_WAIT} for item in states):raise InvalidPlanTransition("plan_has_active_nodes")
            for item in states:
                if item.status in {TaskStatus.QUEUED,TaskStatus.BLOCKED}:tasks.mark_dependency_blocked(item.id,"plan_cancelled")
            event_id=execution.terminal_event_id or f"event_{uuid.uuid4().hex}"
            cancelled=replace(execution,status=PlanExecutionStatus.CANCELLED,completed_at=utc_now(),failure_reason="plan_cancelled",terminal_event_id=event_id,cancelled_by=principal.principal_id,cancelled_at=utc_now())
            store.update_execution(cancelled); store.update_goal(replace(store.get_goal(goal_id),status=GoalStatus.CANCELLED))
        self._durable(project,PLAN_CANCELLED,event_id,goal_id,version_id,principal.principal_id,{"goal_id":goal_id,"version_id":version_id,"result":"cancelled","principal_id":principal.principal_id})
        return cancelled
    def reconcile_version(self,project_name,goal_id,version_id):
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project)
        with store.operation_lock(goal_id):
            version=store.get_version(goal_id,version_id); execution=store.get_execution(goal_id,version_id)
            self._materialize(project,store,version); links={x.node_id:x for x in store.links(goal_id,version_id)[0]}; tasks=TaskStore(project)
            states={node.node_id:self._node_state(project,tasks.get_task(links[node.node_id].task_id).state) for node in version.nodes}
            incoming={node.node_id:[] for node in version.nodes}
            for edge in version.edges: incoming[edge.to_node].append(edge.from_node)
            blocked_reason=None
            for node in sorted(version.nodes,key=lambda x:x.node_id):
                task=tasks.get_task(links[node.node_id].task_id)
                dependencies=incoming[node.node_id]
                if any(states[item] in {"rejected","failed","blocked"} for item in dependencies):
                    tasks.mark_dependency_blocked(task.state.id,"dependency_blocked"); states[node.node_id]="blocked"; blocked_reason="dependency_blocked"; continue
                if all(states[item]=="accepted" for item in dependencies) and task.state.status==TaskStatus.BLOCKED and task.state.dependency_state in {"waiting","blocked"}:
                    tasks.release_dependency_task(task.state.id); states[node.node_id]="ready"
            states={node.node_id:self._node_state(project,tasks.get_task(links[node.node_id].task_id).state) for node in version.nodes}
            if all(value=="accepted" for value in states.values()): new_status=PlanExecutionStatus.COMPLETED; reason=None
            elif blocked_reason or any(value in {"rejected","failed","blocked"} for value in states.values()): new_status=PlanExecutionStatus.BLOCKED; reason=blocked_reason or "plan_node_blocked"
            else: new_status=PlanExecutionStatus.ACTIVE; reason=None
            terminal_changed=new_status in {PlanExecutionStatus.COMPLETED,PlanExecutionStatus.BLOCKED} and execution.status!=new_status
            event_id=execution.terminal_event_id or (f"event_{uuid.uuid4().hex}" if terminal_changed else None)
            execution=replace(execution,status=new_status,completed_at=(utc_now() if new_status==PlanExecutionStatus.COMPLETED else execution.completed_at),failure_reason=reason,terminal_event_id=event_id)
            store.update_execution(execution)
            goal=store.get_goal(goal_id); goal_status=GoalStatus.COMPLETED if new_status==PlanExecutionStatus.COMPLETED else GoalStatus.BLOCKED if new_status==PlanExecutionStatus.BLOCKED else GoalStatus.ACTIVE
            store.update_goal(replace(goal,status=goal_status))
        if terminal_changed: self._durable(project,PLAN_COMPLETED if new_status==PlanExecutionStatus.COMPLETED else PLAN_BLOCKED,event_id,goal_id,version_id,"service:plan-scheduler",{"goal_id":goal_id,"version_id":version_id,"result":new_status.value,"reason":reason})
        return execution
    def dependency_context(self,project_name,task_state):
        if not task_state.plan_version_id: return (),()
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project); version=store.get_version(task_state.goal_id,task_state.plan_version_id)
        incoming={node.node_id:[] for node in version.nodes}
        for edge in version.edges: incoming[edge.to_node].append(edge.from_node)
        ancestors=set()
        def visit(node):
            for parent in incoming[node]: ancestors.add(parent); visit(parent)
        visit(task_state.plan_node_id)
        order=[item for item in self._topological(version) if item in ancestors]; links={x.node_id:x for x in store.links(task_state.goal_id,version.version_id)[0]}; snapshots=[]
        for node_id in order:
            review=self._accepted_review(project,links[node_id].task_id)
            if review is None or not review.snapshot_commit: raise InvalidPlanTransition("dependency_not_accepted")
            snapshots.append(review.snapshot_commit)
        return tuple(snapshots),tuple(order)
    def details(self,project_name,goal_id):
        project=ProjectStore.from_name(self.projects_root,project_name); store=PlanStore(project); goal=store.get_goal(goal_id)
        proposals,proposal_issues=store.proposals(goal_id); decisions,decision_issues=store.decisions(goal_id); versions,version_issues=store.versions(goal_id); output=[]; issues=[*proposal_issues,*decision_issues,*version_issues]
        for version in versions:
            links,link_issues=store.links(goal_id,version.version_id); issues.extend(link_issues); mapping={x.node_id:x.task_id for x in links}; tasks=TaskStore(project); nodes=[]
            for node in version.nodes:
                state=tasks.get_task(mapping[node.node_id]).state if node.node_id in mapping else None
                item=node.to_dict(); item.update({"task_id":mapping.get(node.node_id),"derived_status":self._node_state(project,state) if state else "unmaterialized","depends_on":[e.from_node for e in version.edges if e.to_node==node.node_id]}); nodes.append(item)
            value=version.to_dict(); value.update({"execution":store.get_execution(goal_id,version.version_id).to_dict(),"nodes":nodes}); output.append(value)
        return {"goal":goal.to_dict(),"proposals":[x.to_dict() for x in proposals],"decisions":[x.to_dict() for x in decisions],"versions":output,"issues":[item.error for item in issues]}
    def _context(self,project,goal):
        policy=ProjectRoutingPolicyLoader(project,self.agent_registry).load().to_dict(); conventions=project.conventions_path.read_text(encoding="utf-8")[:16000]
        fingerprint=goal_fingerprint(goal.title,goal.description,policy.get("fingerprint"),1)
        return PlannerContext(goal.goal_id,project.project_name,goal.title,goal.description,policy,tuple(x.value for x in AgentTaskCapability),tuple(self.agent_registry.keys()),conventions,fingerprint,1)
    def _materialize(self,project,store,version):
        tasks=TaskStore(project); existing={x.node_id:x for x in store.links(version.goal_id,version.version_id)[0]}; goal=store.get_goal(version.goal_id)
        incoming = {node.node_id: [] for node in version.nodes}
        labels = {node.node_id: node.node_key for node in version.nodes}
        for edge in version.edges:
            incoming[edge.to_node].append(edge.from_node)
        for node in version.nodes:
            digest=hashlib.sha256(f"{version.version_id}:{node.node_id}".encode()).hexdigest()[:24]; task_id=f"task_plan_{digest}"
            if node.node_id not in existing:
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
                    if state.plan_version_id!=version.version_id or state.plan_node_id!=node.node_id: raise InvalidPlanTransition("plan_task_reconciliation_uncertain")
                store.create_link(PlanNodeTaskLink(1,version.version_id,goal.goal_id,node.node_id,task_id,utc_now()))
    def _node_state(self,project,state):
        if state is None:return "unmaterialized"
        reviews,_=ReviewStore(project).scan(state.id); latest=max(reviews,key=lambda x:x.created_at,default=None)
        if latest and latest.status==ReviewStatus.ACCEPTED:return "accepted"
        if latest and latest.status==ReviewStatus.REJECTED:return "rejected"
        if latest and latest.status==ReviewStatus.REWORK_REQUESTED:return "waiting"
        if state.status==TaskStatus.QUEUED:return "ready"
        if state.status in {TaskStatus.RUNNING}:return "running"
        if state.status==TaskStatus.SUCCEEDED:return "review_pending"
        if state.status in {TaskStatus.FAILED,TaskStatus.CANCELLED}:return "failed"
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
