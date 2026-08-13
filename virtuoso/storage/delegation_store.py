"""Append-only delegation provenance records."""
import json
from pathlib import Path
from virtuoso.core.delegation import ApprovedDelegationSpec,DelegatedTaskLink,DelegationDecision,DelegationProposal,TaskContinuationRequest,SAFE
from .filesystem import atomic_create_json
from .project_store import ProjectBoundaryError

class DelegationStoreIssue:
    def __init__(self,project,path,record_type,error):self.project=project;self.path=path;self.record_type=record_type;self.error=error
class DelegationStore:
    def __init__(self,project):self.project=project
    def create_proposal(self,v):return self._create(v.parent_task_id,"delegations",v.delegation_id,v)
    def proposals(self,t):return self._scan(t,"delegations","delegation_*.json",DelegationProposal.from_dict,"delegation_proposal")
    def get_proposal(self,t,i):return self._get(t,"delegations",i,DelegationProposal.from_dict,"delegation_id")
    def create_spec(self,t,v):return self._create(t,"delegation-specs",v.spec_id,v)
    def specs(self,t):return self._scan(t,"delegation-specs","spec_*.json",ApprovedDelegationSpec.from_dict,"delegation_spec")
    def create_decision(self,t,v):return self._create(t,"delegation-decisions",v.decision_id,v)
    def decisions(self,t):return self._scan(t,"delegation-decisions","decision_*.json",DelegationDecision.from_dict,"delegation_decision")
    def create_link(self,v):return self._create(v.parent_task_id,"delegation-links",v.delegation_id,v)
    def links(self,t):return self._scan(t,"delegation-links","delegation_*.json",DelegatedTaskLink.from_dict,"delegation_link")
    def get_link(self,t,i):return self._get(t,"delegation-links",i,DelegatedTaskLink.from_dict,"delegation_id")
    def create_continuation(self,t,v):return self._create(t,"continuations",v.continuation_id,v)
    def continuations(self,t):return self._scan(t,"continuations","continuation_*.json",TaskContinuationRequest.from_dict,"task_continuation")
    def all_links(self):
        out=[];issues=[]
        for root in sorted(self.project.tasks_dir.glob("*/")):
            values,found=self.links(root.name);out.extend(values);issues.extend(found)
        return out,issues
    def _root(self,t):
        if not SAFE.fullmatch(t):raise ProjectBoundaryError("Invalid delegation task identity")
        return (self.project.tasks_dir/t).resolve()
    def _path(self,t,folder,i):
        if not SAFE.fullmatch(i):raise ProjectBoundaryError("Invalid delegation identity")
        root=(self._root(t)/folder).resolve();path=(root/f"{i}.json").resolve()
        try:path.relative_to(root)
        except ValueError as e:raise ProjectBoundaryError("Delegation path escape") from e
        return path
    def _create(self,t,folder,i,v):
        path=self._path(t,folder,i);path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,v.to_dict()):raise FileExistsError(i)
        return v
    def _get(self,t,folder,i,parser,field):
        v=parser(json.loads(self._path(t,folder,i).read_text(encoding="utf-8")))
        if getattr(v,field)!=i:raise ValueError("Delegation identity mismatch")
        return v
    def _scan(self,t,folder,pattern,parser,kind):
        out=[];issues=[];root=self._root(t)/folder
        if not root.is_dir():return out,issues
        for p in sorted(root.glob(pattern)):
            try:out.append(parser(json.loads(p.read_text(encoding="utf-8"))))
            except Exception as e:issues.append(DelegationStoreIssue(self.project.project_name,p,kind,str(e)))
        return out,issues
