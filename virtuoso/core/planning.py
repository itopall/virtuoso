"""Advisory planning contracts and deterministic DAG validation."""

import hashlib
import json
import re
import uuid
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Iterable, Optional, Tuple, cast

from virtuoso.agents.capabilities import AgentTaskCapability, parse_agent_capabilities


SAFE_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
FINGERPRINT = re.compile(r"^sha256:[a-f0-9]{64}$")
MAX_PLAN_BYTES = 256 * 1024
MAX_METADATA_BYTES = 4096
MAX_EPICS = 100
MIN_PRIORITY = 0
MAX_PRIORITY = 100
SUPPORTED_EXECUTION_KINDS = frozenset({"task"})


class FrozenMetadata(dict):
    """Recursively immutable JSON object used inside frozen plan value objects."""
    def _immutable(self, *args, **kwargs):
        raise TypeError("Plan metadata is immutable")
    # cast: one raising function stands in for every mutating dict method.
    __setitem__ = __delitem__ = __ior__ = clear = pop = popitem = setdefault = update = cast(Any, _immutable)
    def __deepcopy__(self, memo):
        return self


def _freeze_metadata(value):
    if isinstance(value, dict):
        return FrozenMetadata({key: _freeze_metadata(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_metadata(item) for item in value)
    return value


def _thaw_metadata(value):
    if isinstance(value, dict):
        return {key: _thaw_metadata(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_metadata(item) for item in value]
    return value


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class GoalStatus(str, Enum):
    OPEN = "open"
    ACTIVE = "active"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"


class PlanProposalStatus(str, Enum):
    GENERATED = "generated"
    FAILED = "failed"


class PlanDecisionStatus(str, Enum):
    APPROVED = "approved"
    MODIFIED = "modified"
    REJECTED = "rejected"


class PlanExecutionStatus(str, Enum):
    APPROVED = "approved"
    ACTIVE = "active"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    SUPERSEDED = "superseded"
    CANCELLED = "cancelled"


class PlanIntegrationStatus(str, Enum):
    COMPOSING = "composing"
    COMPOSED = "composed"
    CONFLICTED = "conflicted"
    VALIDATION_FAILED = "validation_failed"
    READY = "ready"
    FAILED = "failed"
    SUPERSEDED = "superseded"


class PlanPublishStatus(str, Enum):
    PROPOSED = "proposed"
    CHECKING = "checking"
    READY = "ready"
    CONFLICTED = "conflicted"
    AUTHORIZED = "authorized"
    PUBLISHED = "published"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SUPERSEDED = "superseded"


class PlanImpact(str, Enum):
    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class PlanNodeActionType(str, Enum):
    REUSE = "reuse"
    RERUN = "rerun"
    NEW = "new"
    REMOVED = "removed"


class PlanTransitionStatus(str, Enum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    ACTIVATED = "activated"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True)
class Goal:
    schema_version: int
    goal_id: str
    project: str
    title: str
    description: str
    created_by: str
    created_at: str
    status: GoalStatus = GoalStatus.OPEN
    source_request: str = ""
    source_request_fingerprint: str = ""
    revision: int = 1
    updated_at: str = ""

    def to_dict(self):
        value = asdict(self); value["status"] = self.status.value
        if self.schema_version == 1:
            for key in ("source_request","source_request_fingerprint","revision","updated_at"): value.pop(key)
        return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value); schema=value.get("schema_version",1)
        if schema not in {1,2}: raise ValueError("Unsupported goal schema_version")
        value["status"] = GoalStatus(value.get("status", "open"))
        if schema == 1:
            request=value.get("source_request") or value.get("description","")
            value.setdefault("source_request",request)
            value.setdefault("source_request_fingerprint",source_request_fingerprint(request))
            value.setdefault("revision",1); value.setdefault("updated_at",value.get("created_at",""))
        return cls(**value)

    def revise(self, *, title=None, description=None, source_request=None, updated_at=None):
        selected_title=self.title if title is None else title
        selected_description=self.description if description is None else description
        selected_request=(selected_description if source_request is None and description is not None else self.source_request if source_request is None else source_request)
        return Goal(2,self.goal_id,self.project,selected_title,selected_description,self.created_by,self.created_at,
                    self.status,selected_request,source_request_fingerprint(selected_request),self.revision+1,updated_at or utc_now())


@dataclass(frozen=True)
class Epic:
    epic_id: str
    epic_key: str
    title: str
    description: str
    display_order: int
    metadata: dict = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self,"metadata",_freeze_metadata(self.metadata))

    def to_dict(self):
        return {"epic_id":self.epic_id,"epic_key":self.epic_key,"title":self.title,
                "description":self.description,"display_order":self.display_order,
                "metadata":_thaw_metadata(self.metadata)}

    @classmethod
    def from_dict(cls,value):
        raw=dict(value); raw["metadata"]=dict(raw.get("metadata") or {}); return cls(**raw)


@dataclass(frozen=True)
class PlanNode:
    node_id: str
    node_key: str
    title: str
    description: str
    required_capabilities: Tuple[AgentTaskCapability, ...]
    preferred_capabilities: Tuple[AgentTaskCapability, ...]
    requested_agent: str = "auto"
    review_required: bool = True
    publish_required: bool = False
    metadata: dict = field(default_factory=dict)
    lineage_node_id: Optional[str] = None
    epic_id: Optional[str] = None
    execution_kind: str = "task"
    validation_expectations: Tuple[str, ...] = ()
    priority: int = 50

    def __post_init__(self):
        object.__setattr__(self,"metadata",_freeze_metadata(self.metadata))

    def to_dict(self, schema_version=None):
        value = asdict(self)
        value["required_capabilities"] = [item.value for item in self.required_capabilities]
        value["preferred_capabilities"] = [item.value for item in self.preferred_capabilities]
        value["validation_expectations"] = list(self.validation_expectations)
        value["metadata"] = _thaw_metadata(self.metadata)
        if schema_version == 1:
            for key in ("epic_id","execution_kind","validation_expectations","priority"): value.pop(key)
        return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value)
        value["required_capabilities"] = tuple(AgentTaskCapability(item) for item in value.get("required_capabilities", ()))
        value["preferred_capabilities"] = tuple(AgentTaskCapability(item) for item in value.get("preferred_capabilities", ()))
        if "lineage_node_id" not in value: value["lineage_node_id"] = value.get("node_id")
        value["metadata"] = dict(value.get("metadata") or {})
        value["validation_expectations"] = tuple(value.get("validation_expectations",()))
        value.setdefault("epic_id",None); value.setdefault("execution_kind","task"); value.setdefault("priority",50)
        return cls(**value)


@dataclass(frozen=True)
class PlanEdge:
    from_node: str
    to_node: str
    edge_type: str = "completion"

    def to_dict(self): return asdict(self)


@dataclass(frozen=True)
class PlannerContext:
    goal_id: str
    project: str
    title: str
    description: str
    routing_policy: dict
    known_capabilities: Tuple[str, ...]
    known_agents: Tuple[str, ...]
    conventions: str
    source_fingerprint: str
    planner_context_version: int = 1
    replan_context: Optional[dict] = None
    objective_revision: int = 1
    objective_fingerprint: Optional[str] = None
    routing_policy_fingerprint: Optional[str] = None
    workflow_policy_fingerprint: Optional[str] = None
    validation_profile_fingerprint: Optional[str] = None
    planner_context_fingerprint: Optional[str] = None
    known_validation_expectations: Tuple[str, ...] = ()
    schema_version: int = 2
    source_request: str = ""
    max_nodes: int = 20
    max_edges: int = 100
    planning_policy_constraints: dict = field(default_factory=dict)
    replan_node_ids: Tuple[Tuple[str, str], ...] = ()
    legacy_known_capabilities: Tuple[str, ...] = ()
    legacy_known_agents: Tuple[str, ...] = ()

    def __post_init__(self):
        object.__setattr__(self,"routing_policy",_freeze_metadata(self.routing_policy))
        object.__setattr__(self,"planning_policy_constraints",_freeze_metadata(self.planning_policy_constraints))
        object.__setattr__(self,"replan_context",_freeze_metadata(self.replan_context))
        object.__setattr__(self,"known_capabilities",tuple(self.known_capabilities))
        object.__setattr__(self,"known_agents",tuple(self.known_agents))
        object.__setattr__(self,"known_validation_expectations",tuple(self.known_validation_expectations))
        object.__setattr__(self,"replan_node_ids",tuple(tuple(item) for item in self.replan_node_ids))
        object.__setattr__(self,"legacy_known_capabilities",tuple(self.legacy_known_capabilities))
        object.__setattr__(self,"legacy_known_agents",tuple(self.legacy_known_agents))

    def to_dict(self):
        return {
            "schema_version":self.schema_version,"planner_context_version":self.planner_context_version,
            "project":self.project,"goal_id":self.goal_id,"title":self.title,
            "objective":self.description,"source_request":self.source_request,
            "objective_revision":self.objective_revision,"objective_fingerprint":self.objective_fingerprint,
            "project_conventions":self.conventions,
            "known_capabilities":list(self.known_capabilities),"known_agents":list(self.known_agents),
            "routing_policy":_thaw_metadata(self.routing_policy),
            "routing_policy_fingerprint":self.routing_policy_fingerprint,
            "workflow_policy_fingerprint":self.workflow_policy_fingerprint,
            "validation_profile_fingerprint":self.validation_profile_fingerprint,
            "known_validation_expectations":list(self.known_validation_expectations),
            "planner_context_fingerprint":self.planner_context_fingerprint,
            "source_fingerprint":self.source_fingerprint,
            "max_nodes":self.max_nodes,"max_edges":self.max_edges,
            "planning_policy_constraints":_thaw_metadata(self.planning_policy_constraints),
            "replan_context":_thaw_metadata(self.replan_context),
        }

    def serialize(self):
        return json.dumps(self.to_dict(),sort_keys=True,separators=(",",":"),ensure_ascii=False)


@dataclass(frozen=True)
class PlanProposal:
    schema_version: int
    plan_id: str
    project: str
    goal_id: str
    planner: str
    planner_version: str
    status: PlanProposalStatus
    summary: str
    nodes: Tuple[PlanNode, ...]
    edges: Tuple[PlanEdge, ...]
    created_at: str
    source_fingerprint: str
    confidence: float
    event_id: str
    planner_context_version: int = 1
    failure_reason: Optional[str] = None
    source_plan_version: Optional[str] = None
    replan_reason: Optional[str] = None
    replan_request_id: Optional[str] = None
    epics: Tuple[Epic, ...] = ()
    objective_revision: int = 1
    objective_fingerprint: Optional[str] = None
    routing_policy_fingerprint: Optional[str] = None
    workflow_policy_fingerprint: Optional[str] = None
    validation_profile_fingerprint: Optional[str] = None
    planner_context_fingerprint: Optional[str] = None
    quality_warnings: Tuple[str, ...] = ()

    def to_dict(self):
        value = asdict(self); value["status"] = self.status.value
        value["nodes"] = [item.to_dict(self.schema_version) for item in self.nodes]
        value["edges"] = [item.to_dict() for item in self.edges]
        value["epics"] = [item.to_dict() for item in self.epics]
        value["quality_warnings"] = list(self.quality_warnings)
        if self.schema_version == 1:
            for key in ("epics","objective_revision","objective_fingerprint","routing_policy_fingerprint","workflow_policy_fingerprint","validation_profile_fingerprint","planner_context_fingerprint","quality_warnings"): value.pop(key)
        return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value); value["status"] = PlanProposalStatus(value["status"])
        schema=value.get("schema_version",1)
        if schema not in {1,2}: raise ValueError("Unsupported plan proposal schema_version")
        value["nodes"] = tuple(PlanNode.from_dict(item) for item in value.get("nodes", ()))
        value["edges"] = tuple(PlanEdge(**item) for item in value.get("edges", ()))
        value["epics"] = tuple(Epic.from_dict(item) for item in value.get("epics",()))
        value.setdefault("objective_revision",1); value.setdefault("objective_fingerprint",None)
        value.setdefault("routing_policy_fingerprint",None); value.setdefault("workflow_policy_fingerprint",None)
        value.setdefault("validation_profile_fingerprint",None); value.setdefault("planner_context_fingerprint",None)
        value["quality_warnings"] = tuple(value.get("quality_warnings",()))
        return cls(**value)

    @classmethod
    def failed(cls, context, planner, version, reason):
        return cls(1, f"plan_{uuid.uuid4().hex}", context.project, context.goal_id,
                   planner, version, PlanProposalStatus.FAILED, "Planning failed", (), (),
                   utc_now(), context.source_fingerprint, 0.0, f"event_{uuid.uuid4().hex}",
                   context.planner_context_version, str(reason)[:500])


@dataclass(frozen=True)
class ApprovedPlanVersion:
    schema_version: int
    version_id: str
    goal_id: str
    project: str
    source_plan_id: str
    version: int
    parent_version_id: Optional[str]
    decision: PlanDecisionStatus
    summary: str
    nodes: Tuple[PlanNode, ...]
    edges: Tuple[PlanEdge, ...]
    decided_by: str
    decision_reason: str
    approved_at: str
    event_id: str
    policy_id: Optional[str] = None
    policy_version: Optional[int] = None
    policy_fingerprint: Optional[str] = None
    epics: Tuple[Epic, ...] = ()
    objective_revision: int = 1
    objective_fingerprint: Optional[str] = None
    routing_policy_fingerprint: Optional[str] = None
    workflow_policy_fingerprint: Optional[str] = None
    validation_profile_fingerprint: Optional[str] = None
    planner_context_fingerprint: Optional[str] = None
    planner: Optional[str] = None
    planner_version: Optional[str] = None
    confidence: Optional[float] = None
    quality_warnings: Tuple[str, ...] = ()

    def to_dict(self):
        value = asdict(self); value["decision"] = self.decision.value
        value["nodes"] = [item.to_dict(self.schema_version) for item in self.nodes]
        value["edges"] = [item.to_dict() for item in self.edges]
        value["epics"] = [item.to_dict() for item in self.epics]
        value["quality_warnings"] = list(self.quality_warnings)
        if self.schema_version == 1:
            for key in ("epics","objective_revision","objective_fingerprint","routing_policy_fingerprint","workflow_policy_fingerprint","validation_profile_fingerprint","planner_context_fingerprint","planner","planner_version","confidence","quality_warnings"): value.pop(key)
        elif self.confidence is None:
            # Phase B schema-v2 versions predate approval-evidence fields. Keep
            # their canonical representation stable when projecting them.
            value.pop("confidence")
            value.pop("quality_warnings")
        return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value); legacy_evidence = "confidence" not in value and "quality_warnings" not in value
        value["decision"] = PlanDecisionStatus(value["decision"])
        schema=value.get("schema_version",1)
        if schema not in {1,2}: raise ValueError("Unsupported approved plan schema_version")
        value["nodes"] = tuple(PlanNode.from_dict(item) for item in value["nodes"])
        value["edges"] = tuple(PlanEdge(**item) for item in value["edges"])
        value["epics"] = tuple(Epic.from_dict(item) for item in value.get("epics",()))
        value.setdefault("policy_id", None); value.setdefault("policy_version", None); value.setdefault("policy_fingerprint", None)
        value.setdefault("objective_revision",1); value.setdefault("objective_fingerprint",None)
        value.setdefault("routing_policy_fingerprint",None); value.setdefault("workflow_policy_fingerprint",None)
        value.setdefault("validation_profile_fingerprint",None); value.setdefault("planner_context_fingerprint",None)
        value.setdefault("planner",None); value.setdefault("planner_version",None)
        value.setdefault("confidence",None); value["quality_warnings"]=tuple(value.get("quality_warnings",()))
        record=cls(**value)
        validate_approved_plan_version(record, allow_legacy_evidence=legacy_evidence)
        return record

@dataclass(frozen=True)
class PlanDecision:
    schema_version: int
    decision_id: str
    goal_id: str
    plan_id: str
    project: str
    status: PlanDecisionStatus
    decided_by: str
    decided_at: str
    reason: str
    version_id: Optional[str]
    event_id: str
    def to_dict(self):
        value=asdict(self); value["status"]=self.status.value; return value
    @classmethod
    def from_dict(cls,value):
        value=dict(value); value["status"]=PlanDecisionStatus(value["status"]); return cls(**value)


@dataclass
class PlanExecution:
    schema_version: int
    version_id: str
    goal_id: str
    project: str
    status: PlanExecutionStatus
    activated_at: Optional[str] = None
    completed_at: Optional[str] = None
    failure_reason: Optional[str] = None
    terminal_event_id: Optional[str] = None
    cancelled_by: Optional[str] = None
    cancelled_at: Optional[str] = None

    def to_dict(self):
        value = asdict(self); value["status"] = self.status.value; return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value); value["status"] = PlanExecutionStatus(value["status"]); return cls(**value)


@dataclass(frozen=True)
class PlanNodeTaskLink:
    schema_version: int
    version_id: str
    goal_id: str
    node_id: str
    task_id: str
    created_at: str
    reused_from_plan_version: Optional[str] = None
    reused_task_id: Optional[str] = None
    accepted_snapshot: Optional[dict] = None

    def to_dict(self): return asdict(self)

    @classmethod
    def from_dict(cls, value):
        return cls(**value)


@dataclass(frozen=True)
class PlanReplanRequest:
    schema_version: int
    request_id: str
    goal_id: str
    source_plan_version: str
    requested_by: str
    reason: str
    created_at: str
    source_fingerprint: str

    def to_dict(self): return asdict(self)

    @classmethod
    def from_dict(cls, value): return cls(**value)


@dataclass(frozen=True)
class PlanNodeChange:
    lineage_node_id: str
    node_key: str
    changed_fields: Tuple[str, ...] = ()
    accepted_protected: bool = False

    def to_dict(self):
        value = asdict(self); value["changed_fields"] = list(self.changed_fields); return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value); value["changed_fields"] = tuple(value.get("changed_fields", ())); return cls(**value)


@dataclass(frozen=True)
class PlanCapabilityChange:
    lineage_node_id: str
    required_added: Tuple[str, ...] = ()
    required_removed: Tuple[str, ...] = ()
    preferred_added: Tuple[str, ...] = ()
    preferred_removed: Tuple[str, ...] = ()

    def to_dict(self): return asdict(self)

    @classmethod
    def from_dict(cls, value):
        value = dict(value)
        for name in ("required_added", "required_removed", "preferred_added", "preferred_removed"):
            value[name] = tuple(value.get(name, ()))
        return cls(**value)


@dataclass(frozen=True)
class PlanAgentRequestChange:
    lineage_node_id: str
    from_agent: str
    to_agent: str

    def to_dict(self): return asdict(self)


@dataclass(frozen=True)
class PlanComparison:
    schema_version: int
    comparison_id: str
    goal_id: str
    from_version: str
    to_proposal_id: str
    added_nodes: Tuple[PlanNodeChange, ...]
    removed_nodes: Tuple[PlanNodeChange, ...]
    modified_nodes: Tuple[PlanNodeChange, ...]
    unchanged_nodes: Tuple[PlanNodeChange, ...]
    added_edges: Tuple[PlanEdge, ...]
    removed_edges: Tuple[PlanEdge, ...]
    capability_changes: Tuple[PlanCapabilityChange, ...]
    agent_request_changes: Tuple[PlanAgentRequestChange, ...]
    created_at: str
    impact: PlanImpact = PlanImpact.NONE
    accepted_node_changes: Tuple[str, ...] = ()

    def to_dict(self):
        value = asdict(self); value["impact"] = self.impact.value
        for name in ("added_nodes", "removed_nodes", "modified_nodes", "unchanged_nodes"):
            value[name] = [item.to_dict() for item in getattr(self, name)]
        value["added_edges"] = [item.to_dict() for item in self.added_edges]
        value["removed_edges"] = [item.to_dict() for item in self.removed_edges]
        value["capability_changes"] = [item.to_dict() for item in self.capability_changes]
        value["agent_request_changes"] = [item.to_dict() for item in self.agent_request_changes]
        value["accepted_node_changes"] = list(self.accepted_node_changes)
        return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value); value["impact"] = PlanImpact(value.get("impact", "none"))
        for name in ("added_nodes", "removed_nodes", "modified_nodes", "unchanged_nodes"):
            value[name] = tuple(PlanNodeChange.from_dict(item) for item in value.get(name, ()))
        for name in ("added_edges", "removed_edges"):
            value[name] = tuple(PlanEdge(**item) for item in value.get(name, ()))
        value["capability_changes"] = tuple(PlanCapabilityChange.from_dict(item) for item in value.get("capability_changes", ()))
        value["agent_request_changes"] = tuple(PlanAgentRequestChange(**item) for item in value.get("agent_request_changes", ()))
        value["accepted_node_changes"] = tuple(value.get("accepted_node_changes", ()))
        return cls(**value)


@dataclass(frozen=True)
class PlanNodeAction:
    lineage_node_id: str
    node_id: str
    action: PlanNodeActionType
    reason: str
    reused_from_plan_version: Optional[str] = None
    reused_task_id: Optional[str] = None
    accepted_snapshot: Optional[dict] = None

    def to_dict(self):
        value = asdict(self); value["action"] = self.action.value; return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value); value["action"] = PlanNodeActionType(value["action"]); return cls(**value)


@dataclass(frozen=True)
class PlanTransition:
    schema_version: int
    transition_id: str
    goal_id: str
    from_version: str
    to_version: str
    comparison_id: str
    node_actions: Tuple[PlanNodeAction, ...]
    created_by: str
    created_at: str
    status: PlanTransitionStatus
    high_impact_acknowledged: bool = False
    activated_at: Optional[str] = None
    completed_at: Optional[str] = None
    blocked_reason: Optional[str] = None
    event_id: Optional[str] = None

    def to_dict(self):
        value = asdict(self); value["status"] = self.status.value
        value["node_actions"] = [item.to_dict() for item in self.node_actions]
        return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value); value["status"] = PlanTransitionStatus(value["status"])
        value["node_actions"] = tuple(PlanNodeAction.from_dict(item) for item in value.get("node_actions", ()))
        return cls(**value)


@dataclass(frozen=True)
class PlanNodeSnapshot:
    node_id: str
    task_id: str
    workspace_id: str
    review_id: str
    snapshot_commit: str
    base_revision: str
    changed_files: Tuple[str, ...] = ()
    insertions: int = 0
    deletions: int = 0

    def to_dict(self):
        value = asdict(self)
        value["changed_files"] = list(self.changed_files)
        return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value)
        value["changed_files"] = tuple(value.get("changed_files", ()))
        return cls(**value)


@dataclass(frozen=True)
class PlanIntegrationRecord:
    schema_version: int
    integration_id: str
    goal_id: str
    plan_version_id: str
    project: str
    node_snapshots: Tuple[PlanNodeSnapshot, ...]
    composition_order: Tuple[str, ...]
    base_target_branch: str
    base_target_head: str
    status: PlanIntegrationStatus
    created_at: str
    integration_workspace: Optional[dict] = None
    integration_commit: Optional[str] = None
    validation_id: Optional[str] = None
    completed_at: Optional[str] = None
    event_id: Optional[str] = None
    failure_reason: Optional[str] = None
    integration_fingerprint: Optional[str] = None
    diff_summary: dict = field(default_factory=dict)

    def to_dict(self):
        value = asdict(self)
        value["status"] = self.status.value
        value["node_snapshots"] = [item.to_dict() for item in self.node_snapshots]
        value["composition_order"] = list(self.composition_order)
        return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value)
        value["status"] = PlanIntegrationStatus(value["status"])
        value["node_snapshots"] = tuple(
            PlanNodeSnapshot.from_dict(item) for item in value.get("node_snapshots", ())
        )
        value["composition_order"] = tuple(value.get("composition_order", ()))
        return cls(**value)


@dataclass(frozen=True)
class PlanPublishRecord:
    schema_version: int
    publish_id: str
    goal_id: str
    plan_version_id: str
    integration_id: str
    project: str
    source_commit: str
    target_branch: str
    status: PlanPublishStatus
    created_at: str
    expected_target_head: Optional[str] = None
    integration_workspace: Optional[dict] = None
    preflight_fingerprint: Optional[str] = None
    preflight_result: dict = field(default_factory=dict)
    authorized_by: Optional[str] = None
    authorization_at: Optional[str] = None
    merge_commit: Optional[str] = None
    target_head_before: Optional[str] = None
    target_head_after: Optional[str] = None
    completed_at: Optional[str] = None
    published_at: Optional[str] = None
    event_id: Optional[str] = None
    failure_reason: Optional[str] = None

    def to_dict(self):
        value = asdict(self)
        value["status"] = self.status.value
        return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value)
        value["status"] = PlanPublishStatus(value["status"])
        return cls(**value)


class PlannerResultError(ValueError): pass
class PlannerExecutionError(RuntimeError): pass


class AdvisoryPlanner(ABC):
    name: str
    version: str
    @abstractmethod
    def plan(self, context: PlannerContext) -> PlanProposal: raise NotImplementedError


def canonical_fingerprint(value) -> str:
    raw=json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode("utf-8")
    return "sha256:"+hashlib.sha256(raw).hexdigest()


def epic_id_for(plan_id,epic_key) -> str:
    return "epic_"+hashlib.sha256(f"{plan_id}:{epic_key}".encode("utf-8")).hexdigest()[:32]


def node_id_for(plan_id,node_key) -> str:
    return "node_"+hashlib.sha256(f"{plan_id}:{node_key}".encode("utf-8")).hexdigest()[:32]


def source_request_fingerprint(source_request) -> str:
    if not isinstance(source_request,str): raise ValueError("Goal source request is invalid")
    return canonical_fingerprint({"source_request":source_request})


def objective_fingerprint(goal) -> str:
    return canonical_fingerprint({"goal_id":goal.goal_id,"title":goal.title,"description":goal.description,
                                  "source_request":goal.source_request,"source_request_fingerprint":goal.source_request_fingerprint,
                                  "revision":goal.revision})


def goal_fingerprint(title, description, policy_fingerprint, context_version=1):
    raw = json.dumps({"title": title, "description": description,
                      "policy": policy_fingerprint, "context_version": context_version},
                     sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def parse_plan_output(output, context, *, planner, planner_version, max_nodes=20,
                      max_edges=100, max_node_description_chars=4000,
                      max_plan_bytes=MAX_PLAN_BYTES):
    if not isinstance(output, str) or len(output.encode()) > max_plan_bytes:
        raise PlannerResultError("Planner output exceeds configured limit")
    try: payload = json.loads(output)
    except json.JSONDecodeError as error: raise PlannerResultError("Planner output is not valid JSON") from error
    if not isinstance(payload, dict): raise PlannerResultError("Planner output fields are invalid")
    schema=payload.get("schema_version")
    expected={"schema_version","summary","confidence","nodes","edges"}
    if schema==2: expected.add("epics")
    if schema not in {1,2} or set(payload)!=expected: raise PlannerResultError("Planner output fields are invalid")
    plan_id=f"plan_{uuid.uuid4().hex}"
    summary = _text(payload["summary"], "summary", 4000)
    confidence = payload["confidence"]
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        raise PlannerResultError("Planner confidence must be between 0 and 1")
    raw_nodes, raw_edges = payload["nodes"], payload["edges"]
    if not isinstance(raw_nodes, list) or not 1 <= len(raw_nodes) <= max_nodes:
        raise PlannerResultError("Planner node count is invalid")
    if not isinstance(raw_edges, list) or len(raw_edges) > max_edges:
        raise PlannerResultError("Planner edge count is invalid")
    epics=[]; epic_mapping={}
    if schema==2:
        raw_epics=payload["epics"]
        if not isinstance(raw_epics,list) or not 1<=len(raw_epics)<=min(MAX_EPICS,max_nodes):
            raise PlannerResultError("Planner epic count is invalid")
        epic_fields={"epic_key","title","description","display_order","metadata"}
        for raw in raw_epics:
            if not isinstance(raw,dict) or set(raw)!=epic_fields: raise PlannerResultError("Planner epic fields are invalid")
            key=raw["epic_key"]
            if not isinstance(key,str) or not SAFE_KEY.fullmatch(key) or key in epic_mapping:
                raise PlannerResultError("Planner epic key is invalid or duplicate")
            order=raw["display_order"]
            if type(order) is not int or not 0<=order<=10000: raise PlannerResultError("Planner epic display_order is invalid")
            epic=Epic(epic_id_for(plan_id,key),key,_text(raw["title"],"epic title",300),
                      _text(raw["description"],"epic description",4000),order,
                      _bounded_metadata(raw["metadata"],"epic metadata"))
            epic_mapping[key]=epic.epic_id; epics.append(epic)
    keys, node_ids, nodes, mapping = set(), set(), [], {}
    replan_node_ids=dict(context.replan_node_ids)
    node_fields = {"node_key", "title", "description", "required_capabilities", "preferred_capabilities", "requested_agent"}
    if schema==2:
        node_fields.update({"epic_key","execution_kind","validation_expectations","priority","metadata"})
    for raw in raw_nodes:
        if not isinstance(raw, dict) or set(raw) != node_fields: raise PlannerResultError("Planner node fields are invalid")
        key = raw["node_key"]
        if not isinstance(key, str) or not SAFE_KEY.fullmatch(key) or key in keys: raise PlannerResultError("Planner node key is invalid or duplicate")
        keys.add(key)
        node_id = replan_node_ids.get(key) if schema==2 else None
        node_id = node_id or (node_id_for(plan_id,key) if schema==2 else f"node_{uuid.uuid4().hex}")
        if node_id in node_ids: raise PlannerResultError("Planner node ID derivation collision")
        node_ids.add(node_id); mapping[key] = node_id
        try:
            required = parse_agent_capabilities(raw["required_capabilities"], field_name="plan required_capabilities", allow_empty=True)
            preferred = parse_agent_capabilities(raw["preferred_capabilities"], field_name="plan preferred_capabilities", allow_empty=True)
        except (TypeError, ValueError) as error: raise PlannerResultError(str(error)) from error
        if set(required) & set(preferred): raise PlannerResultError("Plan capability sets overlap")
        agent = raw["requested_agent"]
        if agent != "auto" and agent not in context.known_agents: raise PlannerResultError("Plan requested agent is unknown")
        if schema==2:
            epic_id=epic_mapping.get(raw["epic_key"])
            if epic_id is None: raise PlannerResultError("Planner node references unknown epic")
            expectations=_validation_expectations(raw["validation_expectations"],context)
            priority=raw["priority"]
            if type(priority) is not int or not MIN_PRIORITY<=priority<=MAX_PRIORITY:
                raise PlannerResultError("Planner node priority is invalid")
            execution_kind=raw["execution_kind"]
            metadata=_bounded_metadata(raw["metadata"],"node metadata")
        else:
            epic_id=None; expectations=(); priority=50; execution_kind="task"; metadata={}
        nodes.append(PlanNode(node_id, key, _text(raw["title"], "node title", 300),
                              _text(raw["description"], "node description", max_node_description_chars),
                              required, preferred, agent, metadata=metadata,epic_id=epic_id,
                              execution_kind=execution_kind,validation_expectations=expectations,priority=priority))
    edges, seen = [], set()
    for raw in raw_edges:
        if not isinstance(raw, dict) or set(raw) != {"from", "to"}: raise PlannerResultError("Planner edge fields are invalid")
        source, target = raw["from"], raw["to"]
        if source not in mapping or target not in mapping: raise PlannerResultError("Planner edge references unknown node")
        pair = (mapping[source], mapping[target])
        if pair[0] == pair[1] or pair in seen: raise PlannerResultError("Planner edge is self-referential or duplicate")
        seen.add(pair); edges.append(PlanEdge(*pair))
    proposal = PlanProposal(schema, plan_id, context.project, context.goal_id,
                            planner, planner_version, PlanProposalStatus.GENERATED, summary,
                            tuple(nodes), tuple(edges), utc_now(), context.source_fingerprint,
                            float(confidence), f"event_{uuid.uuid4().hex}", context.planner_context_version,
                            epics=tuple(epics),objective_revision=context.objective_revision,
                            objective_fingerprint=context.objective_fingerprint,
                            routing_policy_fingerprint=context.routing_policy_fingerprint,
                            workflow_policy_fingerprint=context.workflow_policy_fingerprint,
                            validation_profile_fingerprint=context.validation_profile_fingerprint,
                            planner_context_fingerprint=context.planner_context_fingerprint)
    return validate_plan_proposal(
        proposal, context, planner=planner, planner_version=planner_version,
        max_nodes=max_nodes, max_edges=max_edges,
        max_node_description_chars=max_node_description_chars,
        max_plan_bytes=max_plan_bytes,
    )


def validate_plan_proposal(proposal, context, *, planner, planner_version,
                           max_nodes=20, max_edges=100,
                           max_node_description_chars=4000,
                           max_plan_bytes=MAX_PLAN_BYTES):
    """Validate every generated proposal at the service persistence boundary.

    AdvisoryPlanner is an extension point, so callers cannot assume its result was
    produced by ``parse_plan_output``.  This validator deliberately re-checks the
    complete executable contract on the constructed, typed proposal.
    """
    if not isinstance(proposal, PlanProposal):
        raise PlannerResultError("Planner did not return a PlanProposal")
    if proposal.schema_version not in {1,2}:
        raise PlannerResultError("Planner schema_version is unsupported")
    if (
        proposal.planner != planner
        or proposal.planner_version != planner_version
        or proposal.planner_context_version != context.planner_context_version
    ):
        raise PlannerResultError("Planner returned mismatched planner/schema identity")
    if (
        proposal.goal_id != context.goal_id
        or proposal.project != context.project
        or not isinstance(proposal.status, PlanProposalStatus)
        or proposal.status != PlanProposalStatus.GENERATED
    ):
        raise PlannerResultError("Planner returned mismatched proposal identity")
    if not isinstance(proposal.plan_id, str) or not SAFE_KEY.fullmatch(proposal.plan_id):
        raise PlannerResultError("Planner plan identity is invalid")
    if not isinstance(proposal.event_id, str) or not SAFE_KEY.fullmatch(proposal.event_id):
        raise PlannerResultError("Planner event identity is invalid")
    _text(proposal.summary, "summary", 4000)
    confidence = proposal.confidence
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        raise PlannerResultError("Planner confidence must be between 0 and 1")
    if not isinstance(proposal.nodes, (tuple, list)) or not 1 <= len(proposal.nodes) <= max_nodes:
        raise PlannerResultError("Planner node count is invalid")
    if not isinstance(proposal.edges, (tuple, list)) or len(proposal.edges) > max_edges:
        raise PlannerResultError("Planner edge count is invalid")

    epic_ids,epic_keys=set(),set()
    if proposal.schema_version==2:
        if not isinstance(proposal.epics,(tuple,list)) or not 1<=len(proposal.epics)<=min(MAX_EPICS,max_nodes):
            raise PlannerResultError("Planner epic count is invalid")
        for epic in proposal.epics:
            if not isinstance(epic,Epic): raise PlannerResultError("Planner epic is invalid")
            if epic.epic_id!=epic_id_for(proposal.plan_id,epic.epic_key) or epic.epic_id in epic_ids:
                raise PlannerResultError("Planner epic identity is invalid or duplicate")
            if not isinstance(epic.epic_key,str) or not SAFE_KEY.fullmatch(epic.epic_key) or epic.epic_key in epic_keys:
                raise PlannerResultError("Planner epic key is invalid or duplicate")
            _text(epic.title,"epic title",300); _text(epic.description,"epic description",4000)
            if type(epic.display_order) is not int or not 0<=epic.display_order<=10000:
                raise PlannerResultError("Planner epic display_order is invalid")
            _bounded_metadata(epic.metadata,"epic metadata")
            epic_ids.add(epic.epic_id); epic_keys.add(epic.epic_key)
        fingerprint_values=(
            ("objective",proposal.objective_fingerprint,context.objective_fingerprint),
            ("routing policy",proposal.routing_policy_fingerprint,context.routing_policy_fingerprint),
            ("workflow policy",proposal.workflow_policy_fingerprint,context.workflow_policy_fingerprint),
            ("validation profile",proposal.validation_profile_fingerprint,context.validation_profile_fingerprint),
            ("planner context",proposal.planner_context_fingerprint,context.planner_context_fingerprint),
        )
        if type(proposal.objective_revision) is not int or proposal.objective_revision!=context.objective_revision:
            raise PlannerResultError("Planner objective revision is stale")
        for label,actual,expected in fingerprint_values:
            if not isinstance(actual,str) or not FINGERPRINT.fullmatch(actual) or actual!=expected:
                raise PlannerResultError(f"Planner {label} fingerprint mismatch")
        if proposal.source_fingerprint!=context.source_fingerprint:
            raise PlannerResultError("Planner context source fingerprint mismatch")
    elif proposal.epics:
        raise PlannerResultError("Schema-v1 proposal cannot contain epics")
    elif proposal.source_fingerprint!=context.source_fingerprint:
        raise PlannerResultError("Planner returned mismatched proposal identity")

    node_ids, node_keys = set(), set()
    selected_capabilities=(context.legacy_known_capabilities or context.known_capabilities) if proposal.schema_version==1 else context.known_capabilities
    selected_agents=(context.legacy_known_agents or context.known_agents) if proposal.schema_version==1 else context.known_agents
    known_capabilities = set(selected_capabilities)
    known_agents = set(selected_agents)
    for node in proposal.nodes:
        if not isinstance(node, PlanNode):
            raise PlannerResultError("Planner node is invalid")
        if (
            not isinstance(node.node_id, str)
            or not SAFE_KEY.fullmatch(node.node_id)
            or node.node_id in node_ids
        ):
            raise PlannerResultError("Planner node identity is invalid or duplicate")
        if (
            not isinstance(node.node_key, str)
            or not SAFE_KEY.fullmatch(node.node_key)
            or node.node_key in node_keys
        ):
            raise PlannerResultError("Planner node key is invalid or duplicate")
        if proposal.schema_version==2:
            expected_node_id=dict(context.replan_node_ids).get(node.node_key) or node_id_for(proposal.plan_id,node.node_key)
            if node.node_id!=expected_node_id:
                raise PlannerResultError("Planner node identity is not authoritatively derived")
        node_ids.add(node.node_id); node_keys.add(node.node_key)
        _text(node.title, "node title", 300)
        _text(node.description, "node description", max_node_description_chars)
        try:
            required = parse_agent_capabilities(
                node.required_capabilities,
                field_name="plan required_capabilities",
                allow_empty=True,
            )
            preferred = parse_agent_capabilities(
                node.preferred_capabilities,
                field_name="plan preferred_capabilities",
                allow_empty=True,
            )
        except (TypeError, ValueError) as error:
            raise PlannerResultError(str(error)) from error
        if any(item.value not in known_capabilities for item in (*required, *preferred)):
            raise PlannerResultError("Plan capability is not available in planner context")
        if set(required) & set(preferred):
            raise PlannerResultError("Plan capability sets overlap")
        if not isinstance(node.requested_agent, str) or (
            node.requested_agent != "auto" and node.requested_agent not in known_agents
        ):
            raise PlannerResultError("Plan requested agent is unknown")
        if not isinstance(node.review_required, bool) or not isinstance(node.publish_required, bool):
            raise PlannerResultError("Plan node gate flags are invalid")
        if not isinstance(node.metadata, dict):
            raise PlannerResultError("Plan node metadata is invalid")
        _bounded_metadata(node.metadata,"node metadata")
        if node.lineage_node_id is not None and (
            not isinstance(node.lineage_node_id, str)
            or not SAFE_KEY.fullmatch(node.lineage_node_id)
        ):
            raise PlannerResultError("Plan node lineage identity is invalid")
        if node.execution_kind not in SUPPORTED_EXECUTION_KINDS:
            raise PlannerResultError("Plan execution_kind is unsupported")
        if type(node.priority) is not int or not MIN_PRIORITY<=node.priority<=MAX_PRIORITY:
            raise PlannerResultError("Plan node priority is invalid")
        try: expectations=_validation_expectations(node.validation_expectations,context)
        except PlannerResultError: raise
        if tuple(node.validation_expectations)!=expectations:
            raise PlannerResultError("Plan validation expectations are invalid")
        if proposal.schema_version==2:
            if node.epic_id not in epic_ids: raise PlannerResultError("Plan node references missing epic")
            if node.review_required is not True: raise PlannerResultError("Schema-v2 plan review must remain mandatory")
            if node.publish_required is not False: raise PlannerResultError("Schema-v2 plan cannot enable automatic publish")
        elif node.epic_id is not None:
            raise PlannerResultError("Schema-v1 node cannot reference an epic")

    for edge in proposal.edges:
        if (
            not isinstance(edge, PlanEdge)
            or not isinstance(edge.from_node, str)
            or not isinstance(edge.to_node, str)
            or not isinstance(edge.edge_type, str)
        ):
            raise PlannerResultError("Planner edge is invalid")
    validate_dag(proposal.nodes, proposal.edges)
    expected_warnings=plan_quality_warnings(proposal,max_nodes=max_nodes)
    if proposal.schema_version==1 and proposal.quality_warnings:
        raise PlannerResultError("Schema-v1 proposal cannot contain quality warnings")
    if proposal.schema_version==2:
        if proposal.quality_warnings and tuple(proposal.quality_warnings)!=expected_warnings:
            raise PlannerResultError("Planner quality warnings are not authoritative")
        proposal=replace(proposal,quality_warnings=expected_warnings)
    try:
        serialized = json.dumps(
            proposal.to_dict(), sort_keys=True, separators=(",", ":")
        ).encode()
        node_keys_by_id = {node.node_id: node.node_key for node in proposal.nodes}
        contract={
                "schema_version": proposal.schema_version,
                "summary": proposal.summary,
                "confidence": proposal.confidence,
                "nodes": [
                    {
                        "node_key": node.node_key,
                        "title": node.title,
                        "description": node.description,
                        "required_capabilities": [item.value for item in node.required_capabilities],
                        "preferred_capabilities": [item.value for item in node.preferred_capabilities],
                        "requested_agent": node.requested_agent,
                    }
                    for node in proposal.nodes
                ],
                "edges": [
                    {
                        "from": node_keys_by_id[edge.from_node],
                        "to": node_keys_by_id[edge.to_node],
                    }
                    for edge in proposal.edges
                ],
            }
        if proposal.schema_version==2:
            # Optional key: schema-2 nodes were checked against epic_ids above.
            epic_keys_by_id: dict[Optional[str], str]={epic.epic_id:epic.epic_key for epic in proposal.epics}
            contract["epics"]=[{"epic_key":epic.epic_key,"title":epic.title,"description":epic.description,
                                "display_order":epic.display_order,"metadata":dict(epic.metadata)} for epic in proposal.epics]
            for raw,node in zip(contract["nodes"],proposal.nodes):
                raw.update({"epic_key":epic_keys_by_id[node.epic_id],"execution_kind":node.execution_kind,
                            "validation_expectations":list(node.validation_expectations),"priority":node.priority,
                            "metadata":dict(node.metadata)})
        contract_payload = json.dumps(
            contract,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    except (AttributeError, TypeError, ValueError) as error:
        raise PlannerResultError("Planner proposal is not serializable") from error
    internal_overhead = 4096 + len(proposal.nodes) * 512
    if len(contract_payload) > max_plan_bytes or len(serialized) > max_plan_bytes + internal_overhead:
        raise PlannerResultError("Planner output exceeds configured limit")
    return proposal


def validate_approved_plan_version(record, *, allow_legacy_evidence=False):
    validate_dag(record.nodes,record.edges)
    if record.schema_version==1:return record
    if record.schema_version!=2: raise PlannerResultError("Approved plan schema_version is unsupported")
    if type(record.objective_revision) is not int or record.objective_revision<1:
        raise PlannerResultError("Approved plan objective revision is invalid")
    for value in (record.objective_fingerprint,record.routing_policy_fingerprint,record.workflow_policy_fingerprint,
                  record.validation_profile_fingerprint,record.planner_context_fingerprint):
        if not isinstance(value,str) or not FINGERPRINT.fullmatch(value):
            raise PlannerResultError("Approved plan fingerprint is invalid")
    if record.policy_fingerprint!=record.workflow_policy_fingerprint:
        raise PlannerResultError("Approved plan workflow policy fingerprint mismatch")
    if not isinstance(record.planner,str) or not record.planner or not isinstance(record.planner_version,str) or not record.planner_version:
        raise PlannerResultError("Approved plan planner identity is invalid")
    if allow_legacy_evidence and record.confidence is None and record.quality_warnings == ():
        pass
    else:
        if not isinstance(record.confidence,(int,float)) or isinstance(record.confidence,bool) or not 0<=record.confidence<=1:
            raise PlannerResultError("Approved plan confidence is invalid")
        if (not isinstance(record.quality_warnings,tuple) or len(record.quality_warnings)!=len(set(record.quality_warnings))
                or not all(isinstance(item,str) and item and len(item)<=200 for item in record.quality_warnings)):
            raise PlannerResultError("Approved plan quality warnings are invalid")
    epic_ids=set(); epic_keys=set()
    if not record.epics: raise PlannerResultError("Approved plan epics are missing")
    for epic in record.epics:
        if epic.epic_id!=epic_id_for(record.source_plan_id,epic.epic_key) or epic.epic_id in epic_ids:
            raise PlannerResultError("Approved plan epic identity is invalid or duplicate")
        if not isinstance(epic.epic_key,str) or not SAFE_KEY.fullmatch(epic.epic_key) or epic.epic_key in epic_keys:
            raise PlannerResultError("Approved plan epic key is invalid or duplicate")
        _text(epic.title,"epic title",300); _text(epic.description,"epic description",4000); _bounded_metadata(epic.metadata,"epic metadata")
        if type(epic.display_order) is not int or not 0<=epic.display_order<=10000:
            raise PlannerResultError("Approved plan epic display_order is invalid")
        epic_ids.add(epic.epic_id); epic_keys.add(epic.epic_key)
    for node in record.nodes:
        if node.epic_id not in epic_ids or node.execution_kind not in SUPPORTED_EXECUTION_KINDS:
            raise PlannerResultError("Approved plan node execution metadata is invalid")
        if type(node.priority) is not int or not MIN_PRIORITY<=node.priority<=MAX_PRIORITY:
            raise PlannerResultError("Approved plan node priority is invalid")
        if not isinstance(node.validation_expectations,tuple) or len(node.validation_expectations)!=len(set(node.validation_expectations)) or not all(isinstance(item,str) and item for item in node.validation_expectations):
            raise PlannerResultError("Approved plan validation expectations are invalid")
        if node.review_required is not True or node.publish_required is not False:
            raise PlannerResultError("Approved plan authority gates are invalid")
        _bounded_metadata(node.metadata,"node metadata")
    return record


def plan_quality_warnings(proposal,max_nodes=20):
    """Return deterministic advisory warnings without changing plan authority."""
    if proposal.schema_version!=2:return ()
    warnings=[]; nodes=tuple(proposal.nodes); edges=tuple(proposal.edges)
    if len(nodes)==1:warnings.append("single_task_plan")
    if len(nodes)==max_nodes:warnings.append("task_limit_reached")
    epic_members={epic.epic_id:0 for epic in proposal.epics}
    for node in nodes: epic_members[node.epic_id]=epic_members.get(node.epic_id,0)+1
    for epic in proposal.epics:
        if not epic_members.get(epic.epic_id):warnings.append(f"isolated_epic:{epic.epic_key}")
    incoming={node.node_id:0 for node in nodes}; outgoing={node.node_id:0 for node in nodes}
    for edge in edges:
        if edge.from_node in outgoing:outgoing[edge.from_node]+=1
        if edge.to_node in incoming:incoming[edge.to_node]+=1
    for node in nodes:
        if incoming[node.node_id]>=5:warnings.append(f"high_fan_in:{node.node_key}")
        if outgoing[node.node_id]>=5:warnings.append(f"high_fan_out:{node.node_key}")
        if len(node.title.strip())<8 or len(node.description.strip())<24:
            warnings.append(f"vague_task:{node.node_key}")
    if len(nodes)>=4 and len(edges)==len(nodes)-1 and sorted(incoming.values())==[0]+[1]*(len(nodes)-1) and sorted(outgoing.values())==[0]+[1]*(len(nodes)-1):
        warnings.append("fully_linear_plan")
    normalized={}
    for node in nodes:
        title=" ".join(re.findall(r"[a-z0-9]+",node.title.lower()))
        if title in normalized:warnings.append(f"similar_task_titles:{normalized[title]}:{node.node_key}")
        else:normalized[title]=node.node_key
    return tuple(sorted(set(warnings)))


def validate_dag(nodes: Iterable[PlanNode], edges: Iterable[PlanEdge]):
    nodes = tuple(nodes)
    node_ids = {item.node_id for item in nodes}
    node_keys = {item.node_key for item in nodes}
    if len(node_ids) != len(nodes) or len(node_keys) != len(nodes):
        raise PlannerResultError("DAG node identity or key is duplicate")
    adjacency = {item: [] for item in node_ids}; indegree = {item: 0 for item in node_ids}; seen = set()
    for edge in edges:
        if edge.edge_type != "completion" or edge.from_node not in node_ids or edge.to_node not in node_ids:
            raise PlannerResultError("DAG edge is invalid")
        pair = (edge.from_node, edge.to_node)
        if edge.from_node == edge.to_node or pair in seen: raise PlannerResultError("DAG edge is duplicate or self-referential")
        seen.add(pair); adjacency[edge.from_node].append(edge.to_node); indegree[edge.to_node] += 1
    ready = sorted(item for item, degree in indegree.items() if degree == 0); visited = 0
    while ready:
        current = ready.pop(0); visited += 1
        for target in sorted(adjacency[current]):
            indegree[target] -= 1
            if indegree[target] == 0: ready.append(target); ready.sort()
    if visited != len(node_ids): raise PlannerResultError("Approved plan must be acyclic")


def _validation_expectations(value,context):
    if not isinstance(value,(tuple,list)) or not all(isinstance(item,str) and item for item in value):
        raise PlannerResultError("Plan validation expectations are invalid")
    if len(value)!=len(set(value)):
        raise PlannerResultError("Plan validation expectations contain duplicates")
    unknown=set(value)-set(context.known_validation_expectations)
    if unknown:
        raise PlannerResultError("Plan validation expectation is unknown")
    return tuple(value)


def _bounded_metadata(value,label) -> FrozenMetadata:
    def visit(item,depth):
        if depth>4: raise PlannerResultError(f"Plan {label} is too deeply nested")
        if item is None or isinstance(item,(str,bool,int,float)):
            return
        if isinstance(item,(list,tuple)):
            if len(item)>64: raise PlannerResultError(f"Plan {label} is too large")
            for child in item: visit(child,depth+1)
            return
        if isinstance(item,dict):
            if len(item)>64 or not all(isinstance(key,str) and key for key in item):
                raise PlannerResultError(f"Plan {label} is invalid")
            for child in item.values(): visit(child,depth+1)
            return
        raise PlannerResultError(f"Plan {label} is invalid")
    if not isinstance(value,dict): raise PlannerResultError(f"Plan {label} is invalid")
    visit(value,0)
    try: raw=json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode("utf-8")
    except (TypeError,ValueError) as error: raise PlannerResultError(f"Plan {label} is invalid") from error
    if len(raw)>MAX_METADATA_BYTES: raise PlannerResultError(f"Plan {label} exceeds configured limit")
    # value is a dict (checked above), so freeze it the way _freeze_metadata freezes a dict.
    return FrozenMetadata({key: _freeze_metadata(item) for key, item in json.loads(raw.decode("utf-8")).items()})


def _text(value, label, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise PlannerResultError(f"Plan {label} is invalid")
    return value.strip()
