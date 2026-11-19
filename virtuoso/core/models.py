"""Typed domain models shared across Virtuoso boundaries."""

import uuid
from dataclasses import asdict, dataclass, field, fields
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional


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

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["status"] = self.status.value
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "RunState":
        accepted = {item.name for item in fields(cls)}
        values = {key: value for key, value in payload.items() if key in accepted}
        values["status"] = RunStatus(values.get("status", RunStatus.STARTING))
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

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "ValidationCheckResult":
        accepted = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in payload.items() if key in accepted})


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

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        if self.completion_evidence is not None:
            payload["completion_evidence"] = self.completion_evidence.to_dict()
        if self.workspace_access is not None:
            payload["workspace_access"] = self.workspace_access.to_dict()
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
