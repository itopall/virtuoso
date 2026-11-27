"""Typed domain models shared across Virtuoso boundaries."""

import re
import uuid
from dataclasses import asdict, dataclass, field, fields
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Union

from virtuoso.agent_box import AGENT_BOX_MODES, NETWORKS

BOX_EVIDENCE_SCHEMA_VERSION = 1
BOX_EVIDENCE_MODES = AGENT_BOX_MODES
BOX_EVIDENCE_NETWORKS = NETWORKS
BOX_RUNTIME_BWRAP = "bwrap"
BOX_EVIDENCE_RUNTIMES = (BOX_RUNTIME_BWRAP,)


RETRYABLE_ERROR_TYPES = frozenset(
    {"timeout", "temporary_failure", "rate_limit", "quota", "supervisor_shutdown"}
)


class TaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    BLOCKED = "blocked"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"
    RETRY_WAIT = "retry_wait"


class RunStatus(str, Enum):
    STARTING = "starting"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"
    ORPHANED = "orphaned"


class WorkspaceEffect(str, Enum):
    CHANGES_PRESENT = "changes_present"
    NO_CHANGES = "no_changes"
    NOT_EVALUATED = "not_evaluated"


class EffectiveExecutionOutcome(str, Enum):
    COMPLETED = "completed"
    INCOMPLETE = "incomplete"
    PROCESS_FAILED = "process_failed"


class WorkspaceAccessMode(str, Enum):
    READ_ONLY = "read_only"
    WORKSPACE_WRITE = "workspace_write"


class InteractiveApprovalMode(str, Enum):
    NEVER = "never"


class WorkspaceStatus(str, Enum):
    CREATING = "creating"
    READY = "ready"
    IN_USE = "in_use"
    COMPLETED = "completed"
    INVALID = "invalid"


class ValidationStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    NOT_CONFIGURED = "not_configured"
    NOT_REQUIRED = "not_required"


class ValidationRequirement(str, Enum):
    REQUIRED = "required"
    NOT_REQUIRED = "not_required"


class ReviewStatus(str, Enum):
    PENDING = "pending"
    IN_REVIEW = "in_review"
    ACCEPTED = "accepted"
    REWORK_REQUESTED = "rework_requested"
    REJECTED = "rejected"


class PublishStatus(str, Enum):
    PROPOSED = "proposed"
    CHECKING = "checking"
    READY = "ready"
    CONFLICTED = "conflicted"
    VALIDATION_FAILED = "validation_failed"
    AUTHORIZED = "authorized"
    PUBLISHED = "published"
    FAILED = "failed"
    CANCELLED = "cancelled"


class CleanupPlanStatus(str, Enum):
    DRAFT = "draft"
    READY = "ready"
    AUTHORIZED = "authorized"
    EXECUTED = "executed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class CleanupActionType(str, Enum):
    REMOVE_TASK_WORKTREE = "remove_task_worktree"
    REMOVE_INTEGRATION_WORKTREE = "remove_integration_worktree"
    DELETE_TASK_BRANCH = "delete_task_branch"


class CleanupActionStatus(str, Enum):
    PENDING = "pending"
    EXECUTED = "executed"
    FAILED = "failed"


@dataclass
class TaskState:
    id: str
    project: str
    status: TaskStatus = TaskStatus.QUEUED
    agent: Optional[str] = None
    requested_agent: Optional[str] = None
    selected_agent: Optional[str] = None
    completed_by: Optional[str] = None
    routing_mode: str = "explicit"
    required_capabilities: List[str] = field(default_factory=list)
    preferred_capabilities: List[str] = field(default_factory=list)
    excluded_agents: List[str] = field(default_factory=list)
    requirement_resolution_id: Optional[str] = None
    routing_decision_id: Optional[str] = None
    accepted_requirement_suggestion_id: Optional[str] = None
    accepted_requirement_decision_id: Optional[str] = None
    attempt: int = 0
    created_at: str = ""
    updated_at: str = ""
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    result: Optional[str] = None
    error: Optional[str] = None
    active_run_id: Optional[str] = None
    retry_count: int = 0
    max_retries: int = 0
    next_retry_at: Optional[str] = None
    last_failure_type: Optional[str] = None
    last_error_message: Optional[str] = None
    rework_count: int = 0
    review_feedback: Optional[str] = None
    goal_id: Optional[str] = None
    plan_id: Optional[str] = None
    plan_version_id: Optional[str] = None
    plan_version: Optional[int] = None
    plan_node_id: Optional[str] = None
    dependency_state: Optional[str] = None
    preferred_roles: List[str] = field(default_factory=list)
    task_category: str = "primary_task"
    parent_task_id: Optional[str] = None
    delegation_id: Optional[str] = None
    delegation_depth: int = 0
    approved_delegation_spec_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["status"] = self.status.value
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "TaskState":
        accepted = {item.name for item in fields(cls)}
        values = {key: value for key, value in payload.items() if key in accepted}
        values["status"] = TaskStatus(values.get("status", TaskStatus.QUEUED))
        requested = values.get("requested_agent") or values.get("agent")
        values.setdefault("requested_agent", requested)
        values.setdefault("selected_agent", values.get("agent"))
        values.setdefault(
            "routing_mode", "automatic" if requested == "auto" else "explicit"
        )
        return cls(**values)


@dataclass
class RunState:
    run_id: str
    task_id: str
    attempt: int
    agent: str
    status: RunStatus = RunStatus.STARTING
    pid: Optional[int] = None
    owner_pid: Optional[int] = None
    process_start_identity: Optional[str] = None
    owner_supervisor_id: Optional[str] = None
    owner_process_start_identity: Optional[str] = None
    started_at: str = ""
    heartbeat_at: str = ""
    finished_at: Optional[str] = None
    exit_code: Optional[int] = None
    error_type: Optional[str] = None
    process_success: Optional[bool] = None
    completion_evidence: Optional[Dict[str, Any]] = None
    requested_outcome: Optional[str] = None
    effective_outcome: Optional[str] = None
    finalization_reason: Optional[str] = None
    finalized_at: Optional[str] = None
    terminal_event_id: Optional[str] = None
    terminal_event_name: Optional[str] = None
    terminal_event_critical_completed: bool = False
    terminal_event_emitted: bool = False
    workspace_id: Optional[str] = None
    workspace_path: Optional[str] = None
    workspace_branch: Optional[str] = None
    workspace_base_revision: Optional[str] = None
    box_evidence: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["status"] = self.status.value
        payload["box_evidence"] = normalize_box_evidence(self.box_evidence)
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "RunState":
        accepted = {item.name for item in fields(cls)}
        values = {key: value for key, value in payload.items() if key in accepted}
        values["status"] = RunStatus(values.get("status", RunStatus.STARTING))
        if values.get("box_evidence") is not None:
            values["box_evidence"] = BoxEvidence.from_dict(
                values["box_evidence"]
            ).to_dict()
        return cls(**values)


@dataclass
class WorkspaceState:
    schema_version: int
    workspace_id: str
    project: str
    task_id: str
    attempt: int
    repository: str
    path: str
    branch: str
    base_revision: str
    created_at: str
    status: WorkspaceStatus = WorkspaceStatus.CREATING
    owner_run_id: Optional[str] = None
    owner_supervisor_id: Optional[str] = None
    completed_at: Optional[str] = None
    changed_files: list[str] = field(default_factory=list)
    insertions: int = 0
    deletions: int = 0
    git_status: str = ""
    last_error: Optional[str] = None
    validation_id: Optional[str] = None
    review_id: Optional[str] = None
    snapshot_commit: Optional[str] = None
    cleanup_status: str = "preserved"
    removed_at: Optional[str] = None
    cleanup_plan_id: Optional[str] = None
    dependency_snapshots: list[str] = field(default_factory=list)
    composed_base_commit: Optional[str] = None
    composition_order: list[str] = field(default_factory=list)
    dependency_conflicts: list[str] = field(default_factory=list)
    # Explicit provenance of a parent continuation snapshot composed into this
    # workspace (continuation_id, workspace_id, attempt, snapshot_commit,
    # base_revision, validation_id, carry_commit).  The carried changes stay in
    # the reviewed diff against ``base_revision``; ``delta_changed_files`` holds
    # only this attempt's own changes on top of the carry commit.
    carried_snapshot: Optional[Dict[str, Any]] = None
    delta_changed_files: Optional[list[str]] = None

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["status"] = self.status.value
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "WorkspaceState":
        accepted = {item.name for item in fields(cls)}
        values = {key: value for key, value in payload.items() if key in accepted}
        values["status"] = WorkspaceStatus(
            values.get("status", WorkspaceStatus.CREATING)
        )
        return cls(**values)


@dataclass
class ValidationCheckResult:
    name: str
    status: str
    exit_code: Optional[int]
    duration_seconds: float
    message: str = ""
    required: bool = True
    box_evidence: Optional[Dict[str, Any]] = None

    def __post_init__(self) -> None:
        if self.box_evidence is not None:
            self.box_evidence = normalize_box_evidence(self.box_evidence)

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["box_evidence"] = normalize_box_evidence(self.box_evidence)
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "ValidationCheckResult":
        accepted = {item.name for item in fields(cls)}
        values = {key: value for key, value in payload.items() if key in accepted}
        if values.get("box_evidence") is not None:
            values["box_evidence"] = BoxEvidence.from_dict(
                values["box_evidence"]
            ).to_dict()
        return cls(**values)


@dataclass
class ValidationResult:
    schema_version: int
    validation_id: str
    task_id: str
    workspace_id: str
    status: ValidationStatus
    checks: List[ValidationCheckResult]
    started_at: str
    completed_at: Optional[str] = None
    summary: str = ""
    workspace_fingerprint: Optional[str] = None
    purpose: str = "task"
    publish_id: Optional[str] = None
    requirement: ValidationRequirement = ValidationRequirement.REQUIRED

    @property
    def allows_progression(self) -> bool:
        return self.status in {
            ValidationStatus.PASSED,
            ValidationStatus.NOT_REQUIRED,
        }

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["status"] = self.status.value
        payload["requirement"] = self.requirement.value
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "ValidationResult":
        accepted = {item.name for item in fields(cls)}
        values = {key: value for key, value in payload.items() if key in accepted}
        values["status"] = ValidationStatus(values.get("status", "pending"))
        values["requirement"] = ValidationRequirement(
            values.get("requirement", ValidationRequirement.REQUIRED)
        )
        values["checks"] = [
            ValidationCheckResult.from_dict(item) for item in values.get("checks", [])
        ]
        return cls(**values)


@dataclass
class ReviewRecord:
    schema_version: int
    review_id: str
    task_id: str
    workspace_id: str
    workspace_generation: int
    status: ReviewStatus
    reviewer_type: str
    reviewer: str
    created_at: str
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    decision: Optional[str] = None
    reason: Optional[str] = None
    snapshot_commit: Optional[str] = None
    validation_summary: str = ""
    event_id: Optional[str] = None
    validation_id: Optional[str] = None
    snapshot_fingerprint: Optional[str] = None
    advisory_suggestion_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["status"] = self.status.value
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "ReviewRecord":
        accepted = {item.name for item in fields(cls)}
        values = {key: value for key, value in payload.items() if key in accepted}
        values["status"] = ReviewStatus(values.get("status", "pending"))
        return cls(**values)


@dataclass(frozen=True)
class WorkspaceDiff:
    workspace_id: str
    patch: str
    changed_files: List[str]
    truncated: bool
    byte_count: int


@dataclass(frozen=True)
class SnapshotResult:
    commit: str
    created: bool


@dataclass
class IntegrationWorkspaceState:
    publish_id: str
    path: str
    target_branch: str
    target_head: str
    source_commit: str
    created_at: str
    status: str
    conflicts: List[str] = field(default_factory=list)
    cleanup_status: str = "preserved"
    removed_at: Optional[str] = None
    cleanup_plan_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "IntegrationWorkspaceState":
        accepted = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in payload.items() if key in accepted})


@dataclass
class PublishRecord:
    schema_version: int
    publish_id: str
    task_id: str
    workspace_id: str
    review_id: str
    snapshot_commit: str
    source_branch: str
    target_branch: str
    base_revision: str
    status: PublishStatus
    created_at: str
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    authorized_by: Optional[str] = None
    authorization_at: Optional[str] = None
    merge_commit: Optional[str] = None
    preflight_result: Dict[str, Any] = field(default_factory=dict)
    integration_validation_id: Optional[str] = None
    failure_reason: Optional[str] = None
    event_id: Optional[str] = None
    expected_target_head: Optional[str] = None
    target_head_before: Optional[str] = None
    target_head_after: Optional[str] = None
    published_at: Optional[str] = None
    integration_workspace: Optional[IntegrationWorkspaceState] = None

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["status"] = self.status.value
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "PublishRecord":
        accepted = {item.name for item in fields(cls)}
        values = {key: value for key, value in payload.items() if key in accepted}
        values["status"] = PublishStatus(values.get("status", "proposed"))
        integration = values.get("integration_workspace")
        if isinstance(integration, dict):
            values["integration_workspace"] = IntegrationWorkspaceState.from_dict(
                integration
            )
        return cls(**values)


@dataclass(frozen=True)
class RetentionRule:
    eligible: bool
    min_age_seconds: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RetentionPolicy:
    schema_version: int
    auto_cleanup: bool
    categories: Dict[str, RetentionRule]
    policy_id: str


@dataclass(frozen=True)
class CleanupCandidate:
    candidate_id: str
    project: str
    action_type: CleanupActionType
    resource_id: str
    task_id: str
    category: str
    path: str
    branch: Optional[str]
    age_seconds: int
    eligible: bool
    reason: str
    estimated_reclaim_bytes: int = 0
    warnings: List[str] = field(default_factory=list)
    expected: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["action_type"] = self.action_type.value
        return payload


@dataclass
class CleanupAction:
    action_id: str
    action_type: CleanupActionType
    resource_id: str
    task_id: str
    path: str
    branch: Optional[str]
    category: str
    expected: Dict[str, Any]
    estimated_reclaim_bytes: int = 0
    status: CleanupActionStatus = CleanupActionStatus.PENDING
    result_reason: Optional[str] = None
    actual_reclaim_bytes: int = 0
    completed_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["action_type"] = self.action_type.value
        payload["status"] = self.status.value
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "CleanupAction":
        accepted = {item.name for item in fields(cls)}
        values = {key: value for key, value in payload.items() if key in accepted}
        values["action_type"] = CleanupActionType(values["action_type"])
        values["status"] = CleanupActionStatus(values.get("status", "pending"))
        return cls(**values)


@dataclass
class CleanupPlan:
    schema_version: int
    plan_id: str
    project: str
    created_at: str
    created_by: str
    status: CleanupPlanStatus
    actions: List[CleanupAction]
    warnings: List[str] = field(default_factory=list)
    estimated_reclaim_bytes: int = 0
    authorized_by: Optional[str] = None
    authorized_at: Optional[str] = None
    executed_at: Optional[str] = None
    actual_reclaim_bytes: int = 0
    failure_reason: Optional[str] = None
    event_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["status"] = self.status.value
        payload["actions"] = [item.to_dict() for item in self.actions]
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "CleanupPlan":
        accepted = {item.name for item in fields(cls)}
        values = {key: value for key, value in payload.items() if key in accepted}
        values["status"] = CleanupPlanStatus(values.get("status", "draft"))
        values["actions"] = [
            CleanupAction.from_dict(item) for item in values.get("actions", [])
        ]
        return cls(**values)


@dataclass(frozen=True)
class CleanupResult:
    plan_id: str
    status: CleanupPlanStatus
    executed_actions: int
    failed_action_id: Optional[str]
    actual_reclaim_bytes: int
    reason: Optional[str] = None


@dataclass(frozen=True)
class CompletionEvidence:
    schema_version: int
    process_success: bool
    mutation_required: bool
    workspace_effect: WorkspaceEffect
    effective_outcome: EffectiveExecutionOutcome
    changed_files: tuple[str, ...] = ()
    reason: str = ""

    @property
    def allows_completion(self) -> bool:
        return self.effective_outcome == EffectiveExecutionOutcome.COMPLETED

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["workspace_effect"] = self.workspace_effect.value
        payload["effective_outcome"] = self.effective_outcome.value
        payload["changed_files"] = list(self.changed_files)
        return payload


@dataclass(frozen=True)
class WorkspaceAccessPolicy:
    """Resolved, vendor-neutral permissions for one isolated execution."""

    schema_version: int
    read_root: str
    write_roots: tuple[str, ...]
    mutation_required: bool
    access_mode: WorkspaceAccessMode
    interactive_approval_mode: InteractiveApprovalMode

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ValueError("Workspace access policy schema_version must be 1")
        read_root = Path(self.read_root)
        if not read_root.is_absolute():
            raise ValueError("Workspace access read_root must be absolute")
        normalized_read_root = str(read_root.resolve())
        if self.read_root != normalized_read_root:
            raise ValueError("Workspace access read_root must be normalized")
        if len(set(self.write_roots)) != len(self.write_roots):
            raise ValueError("Workspace access write_roots must be unique")
        for raw_root in self.write_roots:
            root = Path(raw_root)
            if not root.is_absolute() or str(root.resolve()) != raw_root:
                raise ValueError(
                    "Workspace access write_roots must be absolute and normalized"
                )
            if raw_root != normalized_read_root:
                raise ValueError(
                    "Workspace writes must be limited to the exact execution root"
                )
        expected_mode = (
            WorkspaceAccessMode.WORKSPACE_WRITE
            if self.mutation_required
            else WorkspaceAccessMode.READ_ONLY
        )
        if self.access_mode != expected_mode:
            raise ValueError(
                "Workspace access mode does not match mutation requirement"
            )
        expected_roots = (normalized_read_root,) if self.mutation_required else ()
        if self.write_roots != expected_roots:
            raise ValueError("Workspace write roots do not match mutation requirement")
        if self.interactive_approval_mode != InteractiveApprovalMode.NEVER:
            raise ValueError(
                "Supervisor execution cannot require interactive approval"
            )

    @classmethod
    def for_workspace(
        cls, workspace: Path, *, mutation_required: bool
    ) -> "WorkspaceAccessPolicy":
        root = str(Path(workspace).resolve())
        return cls(
            schema_version=1,
            read_root=root,
            write_roots=(root,) if mutation_required else (),
            mutation_required=mutation_required,
            access_mode=(
                WorkspaceAccessMode.WORKSPACE_WRITE
                if mutation_required
                else WorkspaceAccessMode.READ_ONLY
            ),
            interactive_approval_mode=InteractiveApprovalMode.NEVER,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "read_root": self.read_root,
            "write_roots": list(self.write_roots),
            "mutation_required": self.mutation_required,
            "access_mode": self.access_mode.value,
            "interactive_approval_mode": self.interactive_approval_mode.value,
        }


@dataclass(frozen=True)
class WorkspaceAccessEvidence:
    schema_version: int
    policy: WorkspaceAccessPolicy
    adapter_accepted: bool
    adapter_contract: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "policy": self.policy.to_dict(),
            "adapter_accepted": self.adapter_accepted,
            "adapter_contract": self.adapter_contract,
        }


@dataclass(frozen=True)
class BoxEvidence:
    """Non-secret, path-free evidence of agent-box usage for an execution.

    ``boxed`` is True if and only if a box launcher (``bwrap``) was constructed
    from a validated ``BoxSpec`` and process launch through that boxed launcher
    was attempted — including when the boxed launch subsequently fails at the
    OS/process layer (e.g., ``OSError`` -> ``error_type='unavailable'`` or a
    non-zero ``bwrap`` exit code). It is False when the box was disabled
    (``box_mode='off'``) or refused before/during box setup
    (``agent_box_unavailable``, ``agent_home_unavailable``), in which case
    ``box_runtime`` and ``box_network`` are ``None``.
    """

    box_mode: str
    boxed: bool
    box_runtime: Optional[str]
    box_network: Optional[str]
    run_home_isolated: bool
    codex_boxed_network: Optional[bool] = None
    schema_version: int = BOX_EVIDENCE_SCHEMA_VERSION
    # Skill bundle decision for this execution (ADR 0030); None when the
    # skill bundle is off. Path-free: bundle id, route and skill names only.
    skill_bundle: Optional[Dict[str, Any]] = None
    # What the agent's own output shows of skill use (ADR 0030), kept apart
    # from the delivery record: agent output is untrusted, so this is an
    # observation, never a decision input. None when nothing was delivered.
    skill_use: Optional[Dict[str, Any]] = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.schema_version, bool)
            or not isinstance(self.schema_version, int)
            or self.schema_version != BOX_EVIDENCE_SCHEMA_VERSION
        ):
            raise ValueError(
                f"box_evidence.schema_version must be {BOX_EVIDENCE_SCHEMA_VERSION}"
            )
        if self.box_mode not in BOX_EVIDENCE_MODES:
            raise ValueError(
                f"box_evidence.box_mode must be one of {BOX_EVIDENCE_MODES!r}, got {self.box_mode!r}"
            )
        if not isinstance(self.boxed, bool):
            raise ValueError("box_evidence.boxed must be a boolean")
        if not isinstance(self.run_home_isolated, bool):
            raise ValueError("box_evidence.run_home_isolated must be a boolean")
        if self.codex_boxed_network is not None and not isinstance(
            self.codex_boxed_network, bool
        ):
            raise ValueError(
                "box_evidence.codex_boxed_network must be a boolean or None"
            )
        if self.skill_bundle is not None:
            object.__setattr__(self, "skill_bundle", _validated_skill_evidence(self.skill_bundle))
        if self.skill_use is not None:
            object.__setattr__(
                self, "skill_use", _validated_skill_use(self.skill_use, self.skill_bundle)
            )
        if self.boxed:
            if self.box_runtime not in BOX_EVIDENCE_RUNTIMES:
                raise ValueError(
                    f"box_evidence.box_runtime must be one of {BOX_EVIDENCE_RUNTIMES!r} when boxed=True, got {self.box_runtime!r}"
                )
            if self.box_network not in BOX_EVIDENCE_NETWORKS:
                raise ValueError(
                    f"box_evidence.box_network must be one of {BOX_EVIDENCE_NETWORKS!r} when boxed=True, got {self.box_network!r}"
                )
        else:
            if self.box_runtime is not None:
                raise ValueError(
                    f"box_evidence.box_runtime must be None when boxed=False, got {self.box_runtime!r}"
                )
            if self.box_network is not None:
                raise ValueError(
                    f"box_evidence.box_network must be None when boxed=False, got {self.box_network!r}"
                )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "box_mode": self.box_mode,
            "boxed": self.boxed,
            "box_runtime": self.box_runtime,
            "box_network": self.box_network,
            "run_home_isolated": self.run_home_isolated,
            "codex_boxed_network": self.codex_boxed_network,
            **({"skill_bundle": dict(self.skill_bundle)} if self.skill_bundle is not None else {}),
            **({"skill_use": dict(self.skill_use)} if self.skill_use is not None else {}),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "BoxEvidence":
        if not isinstance(payload, Mapping):
            raise ValueError("box_evidence must be a mapping")
        allowed = {item.name for item in fields(cls)}
        unknown = set(payload.keys()) - allowed
        if unknown:
            raise ValueError(
                f"box_evidence contains unknown fields: {sorted(unknown)!r}"
            )
        required = {
            "box_mode",
            "boxed",
            "box_runtime",
            "box_network",
            "run_home_isolated",
        }
        missing = required - set(payload.keys())
        if missing:
            raise ValueError(
                f"box_evidence is missing required fields: {sorted(missing)!r}"
            )
        return cls(
            box_mode=payload["box_mode"],
            boxed=payload["boxed"],
            box_runtime=payload["box_runtime"],
            box_network=payload["box_network"],
            run_home_isolated=payload["run_home_isolated"],
            codex_boxed_network=payload.get("codex_boxed_network"),
            schema_version=payload.get("schema_version", BOX_EVIDENCE_SCHEMA_VERSION),
            skill_bundle=payload.get("skill_bundle"),
            skill_use=payload.get("skill_use"),
        )


SKILL_EVIDENCE_FIELDS = (
    "schema_version", "mode", "status", "bundle_id", "route", "primary", "helper",
    "delivered", "skill_tool", "reason",
)
SKILL_EVIDENCE_STATUSES = ("delivered", "none_selected", "refused")
_SKILL_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def _validated_skill_evidence(value: Any) -> Dict[str, Any]:
    """Shape check of ``box_evidence.skill_bundle``; no path can enter it."""
    if not isinstance(value, Mapping) or set(value) != set(SKILL_EVIDENCE_FIELDS):
        raise ValueError("box_evidence.skill_bundle has an unexpected shape")
    if value["schema_version"] != 1 or value["mode"] != "required":
        raise ValueError("box_evidence.skill_bundle schema_version/mode is invalid")
    if value["status"] not in SKILL_EVIDENCE_STATUSES:
        raise ValueError("box_evidence.skill_bundle.status is invalid")
    bundle = value["bundle_id"]
    if bundle is not None and (not isinstance(bundle, str) or not re.fullmatch(r"[0-9a-f]{64}", bundle)):
        raise ValueError("box_evidence.skill_bundle.bundle_id is invalid")
    for key in ("primary", "helper"):
        if value[key] is not None and (not isinstance(value[key], str) or not _SKILL_NAME.match(value[key])):
            raise ValueError(f"box_evidence.skill_bundle.{key} is invalid")
    delivered = value["delivered"]
    if (
        not isinstance(delivered, list) or len(delivered) > 2
        or any(not isinstance(item, str) or not _SKILL_NAME.match(item) for item in delivered)
    ):
        raise ValueError("box_evidence.skill_bundle.delivered is invalid")
    if value["route"] is not None and (not isinstance(value["route"], str) or len(value["route"]) > 64):
        raise ValueError("box_evidence.skill_bundle.route is invalid")
    if not isinstance(value["skill_tool"], bool):
        raise ValueError("box_evidence.skill_bundle.skill_tool must be a boolean")
    # A fixed reason code (virtuoso.skill_bundle.REASON_CODES), never free
    # text: an error message could carry a host path.
    if value["reason"] is not None and (
        not isinstance(value["reason"], str) or not re.fullmatch(r"[a-z_]{1,40}", value["reason"])
    ):
        raise ValueError("box_evidence.skill_bundle.reason must be a reason code")
    if value["status"] != "delivered" and delivered:
        raise ValueError("box_evidence.skill_bundle delivers skills only with status delivered")
    return {key: (list(value[key]) if key == "delivered" else value[key]) for key in SKILL_EVIDENCE_FIELDS}


SKILL_USE_FIELDS = ("schema_version", "trust", "source", "status", "invoked", "unexpected")
SKILL_USE_STATUSES = ("observed", "not_observed", "not_observable", "unparsed")
SKILL_USE_SOURCES = (None, "claude-stream-json", "codex-json")


def _validated_skill_use(value: Any, delivery: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Shape check of ``box_evidence.skill_use``: counts and names of
    delivered skills only, no transcript text."""
    if not isinstance(value, Mapping) or set(value) != set(SKILL_USE_FIELDS):
        raise ValueError("box_evidence.skill_use has an unexpected shape")
    if value["schema_version"] != 1 or value["trust"] != "agent_output":
        raise ValueError("box_evidence.skill_use schema_version/trust is invalid")
    if value["source"] not in SKILL_USE_SOURCES or value["status"] not in SKILL_USE_STATUSES:
        raise ValueError("box_evidence.skill_use source/status is invalid")
    invoked = value["invoked"]
    if (
        not isinstance(invoked, list) or len(invoked) > 2
        or any(not isinstance(item, str) or not _SKILL_NAME.match(item) for item in invoked)
    ):
        raise ValueError("box_evidence.skill_use.invoked is invalid")
    delivered = list(delivery.get("delivered", [])) if delivery is not None else []
    if any(item not in delivered for item in invoked):
        raise ValueError("box_evidence.skill_use names a skill that was not delivered")
    unexpected = value["unexpected"]
    if isinstance(unexpected, bool) or not isinstance(unexpected, int) or not 0 <= unexpected <= 100000:
        raise ValueError("box_evidence.skill_use.unexpected is invalid")
    if value["status"] == "observed" and not invoked:
        raise ValueError("box_evidence.skill_use observed needs an invoked skill")
    return {key: (list(value[key]) if key == "invoked" else value[key]) for key in SKILL_USE_FIELDS}


def normalize_box_evidence(
    value: Optional[Union[BoxEvidence, Mapping[str, Any]]],
) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    if isinstance(value, BoxEvidence):
        return value.to_dict()
    if isinstance(value, Mapping):
        return BoxEvidence.from_dict(value).to_dict()
    raise ValueError("box_evidence must be a BoxEvidence instance, mapping, or None")


@dataclass
class ExecutionResult:
    success: bool
    agent: str
    exit_code: Optional[int]
    stdout: str = ""
    stderr: str = ""
    error_type: Optional[str] = None
    started_at: str = ""
    finished_at: str = ""
    duration_seconds: float = 0.0
    provider_reported_usage: Optional[Dict[str, int]] = None
    usage_source: Optional[str] = None
    process_success: Optional[bool] = None
    completion_evidence: Optional[CompletionEvidence] = None
    workspace_access: Optional[WorkspaceAccessEvidence] = None
    argv: Optional[List[str]] = None
    box_evidence: Optional[BoxEvidence] = None

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        if self.completion_evidence is not None:
            payload["completion_evidence"] = self.completion_evidence.to_dict()
        if self.workspace_access is not None:
            payload["workspace_access"] = self.workspace_access.to_dict()
        if self.box_evidence is not None:
            payload["box_evidence"] = self.box_evidence.to_dict()
        return payload


@dataclass
class Event:
    name: str
    timestamp: str
    project: str
    task_id: Optional[str] = None
    agent: Optional[str] = None
    payload: Dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: f"event_{uuid.uuid4().hex}")

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
