"""Typed, bounded, non-recursive delegation contracts."""
import hashlib,json,re,uuid
from dataclasses import asdict,dataclass
from datetime import datetime,timezone
from enum import Enum
from typing import Optional,Tuple
from virtuoso.agents.capabilities import AgentTaskCapability,parse_agent_capabilities
from virtuoso.agents.roles import AgentRole,parse_agent_roles
from virtuoso.core.artifacts import ArtifactType

SAFE=re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
def utc_now():return datetime.now(timezone.utc).isoformat()
def fingerprint(value):return "sha256:"+hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()
class DelegationProposalStatus(str,Enum):PROPOSED="proposed"
class DelegationDecisionType(str,Enum):APPROVED="approved";REJECTED="rejected"
class ContinuationStatus(str,Enum):CREATED="created"
@dataclass(frozen=True)
class DelegationLimits:
    max_delegation_depth:int=1;max_delegations_per_task:int=3;max_delegated_tasks_per_plan:int=10
    max_proposals_per_manifest:int=3;max_title_chars:int=300;max_description_chars:int=8000;max_reason_chars:int=2000
    def __post_init__(self):
        if self.max_delegation_depth<0 or min(self.max_delegations_per_task,self.max_delegated_tasks_per_plan,self.max_proposals_per_manifest,self.max_title_chars,self.max_description_chars,self.max_reason_chars)<=0:raise ValueError("Delegation limits are invalid")
@dataclass(frozen=True)
class DelegationProposal:
    schema_version:int;delegation_id:str;project:str;parent_task_id:str;parent_attempt:int;proposed_by_agent:str;title:str;description:str;reason:str;required_capabilities:Tuple[str,...];preferred_capabilities:Tuple[str,...];preferred_roles:Tuple[str,...];expected_artifact_types:Tuple[str,...];created_at:str;source_context_id:str;source_fingerprint:str;depth:int;status:DelegationProposalStatus;event_id:str
    def to_dict(self):
        v=asdict(self);v["status"]=self.status.value
        for n in ("required_capabilities","preferred_capabilities","preferred_roles","expected_artifact_types"):v[n]=list(v[n])
        return v
    @classmethod
    def from_dict(cls,v):
        v=dict(v);v["status"]=DelegationProposalStatus(v["status"])
        for n in ("required_capabilities","preferred_capabilities","preferred_roles","expected_artifact_types"):v[n]=tuple(v.get(n,()))
        return cls(**v)
@dataclass(frozen=True)
class ApprovedDelegationSpec:
    schema_version:int;spec_id:str;delegation_id:str;title:str;description:str;reason:str;required_capabilities:Tuple[str,...];preferred_capabilities:Tuple[str,...];preferred_roles:Tuple[str,...];expected_artifact_types:Tuple[str,...];exclude_parent_agent:bool;created_by:str;created_at:str;source_spec_fingerprint:str
    def to_dict(self):
        v=asdict(self)
        for n in ("required_capabilities","preferred_capabilities","preferred_roles","expected_artifact_types"):v[n]=list(v[n])
        return v
    @classmethod
    def from_dict(cls,v):
        v=dict(v)
        for n in ("required_capabilities","preferred_capabilities","preferred_roles","expected_artifact_types"):v[n]=tuple(v.get(n,()))
        return cls(**v)
@dataclass(frozen=True)
class DelegationDecision:
    schema_version:int;decision_id:str;delegation_id:str;decision:DelegationDecisionType;principal:str;reason:str;created_at:str;approved_spec_id:Optional[str];event_id:str
    def to_dict(self):v=asdict(self);v["decision"]=self.decision.value;return v
    @classmethod
    def from_dict(cls,v):v=dict(v);v["decision"]=DelegationDecisionType(v["decision"]);return cls(**v)
@dataclass(frozen=True)
class DelegatedTaskLink:
    schema_version:int;delegation_id:str;parent_task_id:str;delegated_task_id:str;depth:int;approved_spec_id:str;created_at:str
    def to_dict(self):return asdict(self)
    @classmethod
    def from_dict(cls,v):return cls(**v)
@dataclass(frozen=True)
class TaskContinuationRequest:
    schema_version:int;continuation_id:str;parent_task_id:str;source_attempt:int;delegation_id:str;specialist_task_id:str;artifact_ids:Tuple[str,...];created_by:str;created_at:str;status:ContinuationStatus;event_id:str
    def to_dict(self):v=asdict(self);v["artifact_ids"]=list(v["artifact_ids"]);v["status"]=self.status.value;return v
    @classmethod
    def from_dict(cls,v):v=dict(v);v["artifact_ids"]=tuple(v.get("artifact_ids",()));v["status"]=ContinuationStatus(v["status"]);return cls(**v)
class DelegationValidationError(ValueError):pass
class DelegationTransitionError(ValueError):pass
class DelegationValidator:
    def __init__(self,limits=DelegationLimits()):self.limits=limits
    def parse(self,manifest,*,project,parent_task_id,parent_attempt,agent,context_id,context_fingerprint,depth):
        if isinstance(manifest,str):
            try:manifest=json.loads(manifest)
            except json.JSONDecodeError as e:raise DelegationValidationError("delegation_manifest_invalid_json") from e
        if not isinstance(manifest,dict) or set(manifest)!={"schema_version","delegations"} or manifest.get("schema_version")!=1 or not isinstance(manifest.get("delegations"),list):raise DelegationValidationError("delegation_manifest_schema_invalid")
        if not 1<=len(manifest["delegations"])<=self.limits.max_proposals_per_manifest:raise DelegationValidationError("delegation_manifest_count_invalid")
        if depth>=self.limits.max_delegation_depth:raise DelegationValidationError("delegation_depth_exceeded")
        out=[]
        for raw in manifest["delegations"]:
            expected={"title","description","reason","required_capabilities","preferred_capabilities","preferred_roles","expected_artifact_types"}
            if not isinstance(raw,dict) or set(raw)!=expected:raise DelegationValidationError("delegation_fields_invalid")
            title=self._text(raw["title"],self.limits.max_title_chars,"delegation_title_invalid");description=self._text(raw["description"],self.limits.max_description_chars,"delegation_description_invalid");reason=self._text(raw["reason"],self.limits.max_reason_chars,"delegation_reason_invalid")
            try:
                req=parse_agent_capabilities(raw["required_capabilities"],field_name="delegation required_capabilities")
                pref=parse_agent_capabilities(raw["preferred_capabilities"],field_name="delegation preferred_capabilities",allow_empty=True)
                roles=parse_agent_roles(raw["preferred_roles"],field_name="delegation preferred_roles")
                arts=tuple(ArtifactType(x) for x in raw["expected_artifact_types"])
            except (TypeError,ValueError) as e:raise DelegationValidationError(str(e)) from e
            if len(arts)!=len(set(arts)):raise DelegationValidationError("delegation_artifact_types_duplicate")
            out.append(DelegationProposal(1,f"delegation_{uuid.uuid4().hex}",project,parent_task_id,parent_attempt,agent,title,description,reason,tuple(x.value for x in req),tuple(x.value for x in pref),tuple(x.value for x in roles),tuple(x.value for x in arts),utc_now(),context_id,context_fingerprint,depth+1,DelegationProposalStatus.PROPOSED,f"event_{uuid.uuid4().hex}"))
        return tuple(out)
    @staticmethod
    def _text(v,n,error):
        if not isinstance(v,str) or not v.strip() or len(v)>n:raise DelegationValidationError(error)
        return v.strip()
