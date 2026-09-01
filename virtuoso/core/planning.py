"""Advisory planning contracts and deterministic DAG validation."""

import hashlib
import json
import re
import uuid
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Iterable, Optional, Tuple

from virtuoso.agents.capabilities import AgentTaskCapability, parse_agent_capabilities


SAFE_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MAX_PLAN_BYTES = 256 * 1024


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

    def to_dict(self):
        value = asdict(self); value["status"] = self.status.value; return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value); value["status"] = GoalStatus(value.get("status", "open")); return cls(**value)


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

    def to_dict(self):
        value = asdict(self)
        value["required_capabilities"] = [item.value for item in self.required_capabilities]
        value["preferred_capabilities"] = [item.value for item in self.preferred_capabilities]
        return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value)
        value["required_capabilities"] = tuple(AgentTaskCapability(item) for item in value.get("required_capabilities", ()))
        value["preferred_capabilities"] = tuple(AgentTaskCapability(item) for item in value.get("preferred_capabilities", ()))
        if not value.get("lineage_node_id"): value["lineage_node_id"] = value.get("node_id")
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

    def to_dict(self):
        value = asdict(self); value["status"] = self.status.value
        value["nodes"] = [item.to_dict() for item in self.nodes]
        value["edges"] = [item.to_dict() for item in self.edges]
        return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value); value["status"] = PlanProposalStatus(value["status"])
        value["nodes"] = tuple(PlanNode.from_dict(item) for item in value.get("nodes", ()))
        value["edges"] = tuple(PlanEdge(**item) for item in value.get("edges", ()))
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

    def to_dict(self):
        value = asdict(self); value["decision"] = self.decision.value
        value["nodes"] = [item.to_dict() for item in self.nodes]
        value["edges"] = [item.to_dict() for item in self.edges]
        return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value); value["decision"] = PlanDecisionStatus(value["decision"])
        value["nodes"] = tuple(PlanNode.from_dict(item) for item in value["nodes"])
        value["edges"] = tuple(PlanEdge(**item) for item in value["edges"])
        value.setdefault("policy_id", None); value.setdefault("policy_version", None); value.setdefault("policy_fingerprint", None)
        return cls(**value)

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
    if not isinstance(payload, dict) or set(payload) != {"schema_version", "summary", "confidence", "nodes", "edges"}:
        raise PlannerResultError("Planner output fields are invalid")
    if payload["schema_version"] != 1: raise PlannerResultError("Planner schema_version must be 1")
    summary = _text(payload["summary"], "summary", 4000)
    confidence = payload["confidence"]
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        raise PlannerResultError("Planner confidence must be between 0 and 1")
    raw_nodes, raw_edges = payload["nodes"], payload["edges"]
    if not isinstance(raw_nodes, list) or not 1 <= len(raw_nodes) <= max_nodes:
        raise PlannerResultError("Planner node count is invalid")
    if not isinstance(raw_edges, list) or len(raw_edges) > max_edges:
        raise PlannerResultError("Planner edge count is invalid")
    keys, nodes, mapping = set(), [], {}
    node_fields = {"node_key", "title", "description", "required_capabilities", "preferred_capabilities", "requested_agent"}
    for raw in raw_nodes:
        if not isinstance(raw, dict) or set(raw) != node_fields: raise PlannerResultError("Planner node fields are invalid")
        key = raw["node_key"]
        if not isinstance(key, str) or not SAFE_KEY.fullmatch(key) or key in keys: raise PlannerResultError("Planner node key is invalid or duplicate")
        keys.add(key); node_id = f"node_{uuid.uuid4().hex}"; mapping[key] = node_id
        try:
            required = parse_agent_capabilities(raw["required_capabilities"], field_name="plan required_capabilities", allow_empty=True)
            preferred = parse_agent_capabilities(raw["preferred_capabilities"], field_name="plan preferred_capabilities", allow_empty=True)
        except (TypeError, ValueError) as error: raise PlannerResultError(str(error)) from error
        if set(required) & set(preferred): raise PlannerResultError("Plan capability sets overlap")
        agent = raw["requested_agent"]
        if agent != "auto" and agent not in context.known_agents: raise PlannerResultError("Plan requested agent is unknown")
        nodes.append(PlanNode(node_id, key, _text(raw["title"], "node title", 300),
                              _text(raw["description"], "node description", max_node_description_chars),
                              required, preferred, agent))
    edges, seen = [], set()
    for raw in raw_edges:
        if not isinstance(raw, dict) or set(raw) != {"from", "to"}: raise PlannerResultError("Planner edge fields are invalid")
        source, target = raw["from"], raw["to"]
        if source not in mapping or target not in mapping: raise PlannerResultError("Planner edge references unknown node")
        pair = (mapping[source], mapping[target])
        if pair[0] == pair[1] or pair in seen: raise PlannerResultError("Planner edge is self-referential or duplicate")
        seen.add(pair); edges.append(PlanEdge(*pair))
    proposal = PlanProposal(1, f"plan_{uuid.uuid4().hex}", context.project, context.goal_id,
                            planner, planner_version, PlanProposalStatus.GENERATED, summary,
                            tuple(nodes), tuple(edges), utc_now(), context.source_fingerprint,
                            float(confidence), f"event_{uuid.uuid4().hex}", context.planner_context_version)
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
    complete schema-v1 executable contract on the constructed, typed proposal.
    """
    if not isinstance(proposal, PlanProposal):
        raise PlannerResultError("Planner did not return a PlanProposal")
    if proposal.schema_version != 1:
        raise PlannerResultError("Planner schema_version must be 1")
    if (
        proposal.planner != planner
        or proposal.planner_version != planner_version
        or proposal.planner_context_version != context.planner_context_version
    ):
        raise PlannerResultError("Planner returned mismatched planner/schema identity")
    if (
        proposal.goal_id != context.goal_id
        or proposal.project != context.project
        or proposal.source_fingerprint != context.source_fingerprint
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

    node_ids, node_keys = set(), set()
    known_capabilities = set(context.known_capabilities)
    known_agents = set(context.known_agents)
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
        if node.lineage_node_id is not None and (
            not isinstance(node.lineage_node_id, str)
            or not SAFE_KEY.fullmatch(node.lineage_node_id)
        ):
            raise PlannerResultError("Plan node lineage identity is invalid")

    for edge in proposal.edges:
        if (
            not isinstance(edge, PlanEdge)
            or not isinstance(edge.from_node, str)
            or not isinstance(edge.to_node, str)
            or not isinstance(edge.edge_type, str)
        ):
            raise PlannerResultError("Planner edge is invalid")
    validate_dag(proposal.nodes, proposal.edges)
    try:
        serialized = json.dumps(
            proposal.to_dict(), sort_keys=True, separators=(",", ":")
        ).encode()
        node_keys_by_id = {node.node_id: node.node_key for node in proposal.nodes}
        contract_payload = json.dumps(
            {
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
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    except (AttributeError, TypeError, ValueError) as error:
        raise PlannerResultError("Planner proposal is not serializable") from error
    internal_overhead = 4096 + len(proposal.nodes) * 512
    if len(contract_payload) > max_plan_bytes or len(serialized) > max_plan_bytes + internal_overhead:
        raise PlannerResultError("Planner output exceeds configured limit")
    return proposal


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


def _text(value, label, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise PlannerResultError(f"Plan {label} is invalid")
    return value.strip()
