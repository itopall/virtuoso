"""Project-local immutable goals/plans and mutable execution links."""
import json, re
from virtuoso.core.planning import Goal, PlanProposal, ApprovedPlanVersion, PlanExecution, PlanNodeTaskLink, PlanDecision, PlanExecutionStatus
from .filesystem import atomic_create_json, atomic_write_json
from .locking import FileLock
from .project_store import ProjectBoundaryError, ProjectStore

SAFE=re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
class PlanStoreIssue:
    def __init__(self,project,path,record_type,error): self.project=project; self.path=path; self.record_type=record_type; self.error=error

class PlanStore:
    def __init__(self,project:ProjectStore): self.project=project; self.root=project.ai_dir/"goals"
    def create_goal(self,goal):
        path=self._goal_root(goal.goal_id)/"goal.json"; path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,goal.to_dict()): raise FileExistsError(goal.goal_id)
        return goal
    def get_goal(self,goal_id):
        value=Goal.from_dict(self._read(self._goal_root(goal_id)/"goal.json")); self._identity(value.goal_id,goal_id); return value
    def update_goal(self,goal): atomic_write_json(self._goal_root(goal.goal_id)/"goal.json",goal.to_dict()); return goal
    def create_proposal(self,value):
        path=self._goal_root(value.goal_id)/"plans"/f"{value.plan_id}.json"; path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,value.to_dict()): raise FileExistsError(value.plan_id)
        return value
    def get_proposal(self,goal_id,plan_id):
        value=PlanProposal.from_dict(self._read(self._goal_root(goal_id)/"plans"/f"{plan_id}.json")); self._identity(value.plan_id,plan_id); return value
    def proposals(self,goal_id): return self._scan(self._goal_root(goal_id)/"plans","plan_*.json",PlanProposal.from_dict,"plan_proposal")
    def create_version(self,value):
        path=self._goal_root(value.goal_id)/"approved"/f"{value.version_id}.json"; path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,value.to_dict()): raise FileExistsError(value.version_id)
        execution=PlanExecution(1,value.version_id,value.goal_id,value.project,PlanExecutionStatus.APPROVED)
        atomic_create_json(self._execution_path(value.goal_id,value.version_id),execution.to_dict())
        return value
    def get_version(self,goal_id,version_id): return ApprovedPlanVersion.from_dict(self._read(self._goal_root(goal_id)/"approved"/f"{version_id}.json"))
    def versions(self,goal_id): return self._scan(self._goal_root(goal_id)/"approved","plan_version_*.json",ApprovedPlanVersion.from_dict,"approved_plan")
    def get_execution(self,goal_id,version_id): return PlanExecution.from_dict(self._read(self._execution_path(goal_id,version_id)))
    def update_execution(self,value): atomic_write_json(self._execution_path(value.goal_id,value.version_id),value.to_dict()); return value
    def create_link(self,link):
        path=self._link_path(link.goal_id,link.version_id,link.node_id); path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,link.to_dict()):
            existing=self.get_link(link.goal_id,link.version_id,link.node_id)
            if existing.task_id!=link.task_id: raise ValueError("Plan node link collision")
            return existing
        return link
    def get_link(self,goal_id,version_id,node_id): return PlanNodeTaskLink(**self._read(self._link_path(goal_id,version_id,node_id)))
    def links(self,goal_id,version_id): return self._scan(self._goal_root(goal_id)/"links"/version_id,"node_*.json",lambda x:PlanNodeTaskLink(**x),"plan_task_link")
    def create_decision(self,value):
        path=self._goal_root(value.goal_id)/"decisions"/f"{value.decision_id}.json"; path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,value.to_dict()): raise FileExistsError(value.decision_id)
        return value
    def decisions(self,goal_id): return self._scan(self._goal_root(goal_id)/"decisions","decision_*.json",PlanDecision.from_dict,"plan_decision")
    def scan_goals(self):
        values=[]; issues=[]
        if not self.root.is_dir(): return values,issues
        for path in sorted(self.root.glob("goal_*/goal.json")):
            try: values.append(Goal.from_dict(self._read(path)))
            except Exception as error: issues.append(PlanStoreIssue(self.project.project_name,path,"goal",str(error)))
        return values,issues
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
    def _execution_path(self,goal_id,version_id): self._validate(version_id); return self._goal_root(goal_id)/"executions"/f"{version_id}.json"
    def _link_path(self,goal_id,version_id,node_id): self._validate(version_id); self._validate(node_id); return self._goal_root(goal_id)/"links"/version_id/f"{node_id}.json"
    @staticmethod
    def _validate(value):
        if not SAFE.fullmatch(value): raise ProjectBoundaryError("Invalid planning identity")
    @staticmethod
    def _identity(value,expected):
        if value!=expected: raise ValueError("Planning identity mismatch")
