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

    def to_dict(self): return asdict(self)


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
    validate_dag(nodes, edges)
    return PlanProposal(1, f"plan_{uuid.uuid4().hex}", context.project, context.goal_id,
                        planner, planner_version, PlanProposalStatus.GENERATED, summary,
                        tuple(nodes), tuple(edges), utc_now(), context.source_fingerprint,
                        float(confidence), f"event_{uuid.uuid4().hex}", context.planner_context_version)


def validate_dag(nodes: Iterable[PlanNode], edges: Iterable[PlanEdge]):
    node_ids = {item.node_id for item in nodes}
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
