"""Application service shared by CLI, Web, and Telegram gateways."""

import json
import logging
import os
import re
import sys
import unicodedata
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Union

from virtuoso.agents.capabilities import (
    AgentTaskCapability,
    parse_agent_capabilities,
    requires_workspace_mutation,
)
from virtuoso.agents.registry import AgentDefinition, AgentRegistry
from virtuoso.core.read_only_report import (
    PUBLISH_NOT_APPLICABLE_READ_ONLY,
    ReadOnlyReport,
    build_read_only_report,
    is_read_only_no_changes,
    read_only_report_attempt,
)
from virtuoso.agents.roles import parse_agent_roles
from virtuoso.analyzers.registry import AnalyzerConfigError, AnalyzerRegistry
from virtuoso.reviewers.registry import ReviewerConfigError, ReviewerRegistry
from virtuoso.planners.registry import PlannerRegistry
from virtuoso.critics.registry import CriticRegistry
from virtuoso.agent_box import SYSTEM_PATHS, unboxed
from virtuoso.boxed_runner import BoxedProcessRunner
from virtuoso.git_command import run_git
from virtuoso.process import ProcessRunner
from virtuoso.scripts.registry import ScriptRegistry
from virtuoso.scripts.runner import ScriptRunner
from virtuoso.storage.audit import AuditLogger
from virtuoso.storage.filesystem import (
    UnsafeChannelFile,
    atomic_write_bytes,
    read_agent_channel_file,
)
from virtuoso.storage.locking import FileLock, LockManager, LockTimeoutError
from virtuoso.storage.lease import SupervisorLease
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.runtime import RuntimeStore
from virtuoso.storage.outbox import OutboxStore
from virtuoso.storage.outbox import OutboxRecord
from virtuoso.storage.review_store import InvalidReviewTransition, ReviewStore
from virtuoso.storage.requirement_store import RequirementStore
from virtuoso.storage.suggestion_store import SuggestionStore
from virtuoso.storage.advisory_review_store import AdvisoryReviewStore
from virtuoso.storage.reviewer_routing_store import ReviewerRoutingStore
from virtuoso.storage.reviewer_routing_policy import (
    ReviewerRoutingPolicyError,
    ReviewerRoutingPolicyLoader,
)
from virtuoso.storage.routing_store import RoutingStore
from virtuoso.storage.routing_policy import (
    ProjectRoutingPolicyError,
    ProjectRoutingPolicyLoader,
)
from virtuoso.storage.publish_store import PublishStore
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.task_store import (
    InvalidTaskTransition,
    TaskNotFoundError,
    TaskStore,
)
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.storage.validation_store import ValidationStore
from virtuoso.vcs.base import VCSAdapter
from virtuoso.vcs.base import PublishVCS

from .events import (
    AUTHORIZATION_DENIED,
    CLEANUP_AUTHORIZED,
    CLEANUP_COMPLETED,
    CLEANUP_FAILED,
    ROUTING_FAILED,
    ROUTING_SELECTED,
    REQUIREMENTS_FAILED,
    REQUIREMENTS_RESOLVED,
    TASK_REQUIREMENTS_AMENDED,
    REQUIREMENT_SUGGESTION_GENERATED,
    REQUIREMENT_SUGGESTION_FAILED,
    REQUIREMENT_SUGGESTION_ACCEPTED,
    REQUIREMENT_SUGGESTION_MODIFIED,
    REQUIREMENT_SUGGESTION_REJECTED,
    REVIEW_ADVISORY_STARTED,
    REVIEW_ADVISORY_GENERATED,
    REVIEW_ADVISORY_FAILED,
    REVIEW_ROUTING_SELECTED,
    REVIEW_ROUTING_FAILED,
    CLEANUP_PLAN_CREATED,
    EVENT_HANDLER_FAILED,
    HANDOFF_CREATED,
    PROJECT_CREATED,
    TASK_COMPLETED,
    TASK_CANCELLED,
    TASK_CANCEL_REQUESTED,
    TASK_CREATED,
    TASK_FAILED,
    TASK_ORPHANED,
    TASK_RECOVERED,
    TASK_RESUMED,
    TASK_RETRIED,
    TASK_RETRY_SCHEDULED,
    TASK_STARTED,
    REVIEW_ACCEPTED,
    REVIEW_CREATED,
    REVIEW_REJECTED,
    REVIEW_REWORK_REQUESTED,
    VALIDATION_FAILED,
    VALIDATION_PASSED,
    VALIDATION_STARTED,
    WORKSPACE_SNAPSHOTTED,
    PUBLISH_AUTHORIZED,
    PUBLISH_COMPLETED,
    PUBLISH_CONFLICTED,
    PUBLISH_FAILED,
    PUBLISH_PREFLIGHT_PASSED,
    PUBLISH_PROPOSED,
    PUBLISH_READY,
    PUBLISH_VALIDATION_FAILED,
    EventDispatcher,
)
from .authorization import (
    AuthorizationDenied,
    AuthorizationService,
    Capability,
    Principal,
    development_authorization,
)
from .models import (
    CompletionEvidence,
    EffectiveExecutionOutcome,
    RETRYABLE_ERROR_TYPES,
    Event,
    ExecutionResult,
    RunState,
    ReviewRecord,
    ReviewStatus,
    TaskState,
    TaskStatus,
    WorkspaceState,
    WorkspaceEffect,
    ValidationResult,
    ValidationRequirement,
    PublishRecord,
    PublishStatus,
)
from .orchestrator import OrchestrationOutcome, Orchestrator
from .routing import AgentRouter, RoutingDecision, RoutingRequest
from .requirements import (
    CompositeTaskRequirementResolver,
    ResolvedTaskRequirements,
    TaskRequirementContext,
)
from .analyzer import (
    AnalyzerContext,
    AnalyzerExecutionError,
    AnalyzerResultError,
    RequirementSuggestion,
    RequirementSuggestionDecision,
    SuggestionStatus,
    task_source_fingerprint,
)
from .advisory_review import (
    AdvisoryReviewContext,
    AdvisoryReviewExecutionError,
    AdvisoryReviewResultError,
    AdvisoryReviewStatus,
    ReviewSuggestion,
    review_context_fingerprint,
)
from .reviewer_routing import (
    ReviewerRouter,
    ReviewerSelectionRequest,
)
from .outbox import EventOutboxReconciler
from .supervisor import DurableRunTracker
from .workspaces import TaskWorkspaceManager, WorkspaceError
from .validation import ValidationPipeline
from .publish import PublishService
from .cleanup import CleanupService
from .models import RetentionPolicy
from .plan_service import PlanService, PLAN_EVENTS, InvalidPlanTransition
from .plan_publish import PlanPublishService, PLAN_PUBLISH_EVENTS
from .artifact_service import ArtifactService, ARTIFACT_EVENTS
from .artifacts import ArtifactLimits, ArtifactValidationError
from .delegation import DelegationLimits, DelegationTransitionError, DelegationValidationError
from .delegation_service import DelegationService, DELEGATION_EVENTS
from .observability import UsageCostRates
from .observability_service import ObservabilityService, OBSERVABILITY_EVENTS
from .pilot_service import PilotOperationsService
from .remote_delivery_service import RemoteDeliveryService, REMOTE_DELIVERY_EVENTS
from .project_policy import SystemPolicyBounds
from .project_policy_service import ProjectPolicyService, POLICY_EVENTS
from virtuoso.storage.retention import preserve_all_retention_policy


ALL_EVENTS = (
    PROJECT_CREATED,
    TASK_CREATED,
    TASK_STARTED,
    TASK_FAILED,
    TASK_COMPLETED,
    TASK_CANCEL_REQUESTED,
    TASK_CANCELLED,
    TASK_RETRY_SCHEDULED,
    TASK_RETRIED,
    TASK_RESUMED,
    TASK_ORPHANED,
    TASK_RECOVERED,
    HANDOFF_CREATED,
    VALIDATION_STARTED,
    VALIDATION_PASSED,
    VALIDATION_FAILED,
    REVIEW_CREATED,
    REVIEW_ACCEPTED,
    REVIEW_REWORK_REQUESTED,
    REVIEW_REJECTED,
    WORKSPACE_SNAPSHOTTED,
    PUBLISH_PROPOSED,
    PUBLISH_PREFLIGHT_PASSED,
    PUBLISH_CONFLICTED,
    PUBLISH_VALIDATION_FAILED,
    PUBLISH_READY,
    PUBLISH_AUTHORIZED,
    PUBLISH_COMPLETED,
    PUBLISH_FAILED,
    AUTHORIZATION_DENIED,
    CLEANUP_PLAN_CREATED,
    CLEANUP_AUTHORIZED,
    CLEANUP_COMPLETED,
    CLEANUP_FAILED,
    ROUTING_SELECTED,
    ROUTING_FAILED,
    REQUIREMENTS_RESOLVED,
    REQUIREMENTS_FAILED,
    TASK_REQUIREMENTS_AMENDED,
    REQUIREMENT_SUGGESTION_GENERATED,
    REQUIREMENT_SUGGESTION_FAILED,
    REQUIREMENT_SUGGESTION_ACCEPTED,
    REQUIREMENT_SUGGESTION_MODIFIED,
    REQUIREMENT_SUGGESTION_REJECTED,
    REVIEW_ADVISORY_STARTED,
    REVIEW_ADVISORY_GENERATED,
    REVIEW_ADVISORY_FAILED,
    REVIEW_ROUTING_SELECTED,
    REVIEW_ROUTING_FAILED,
    *PLAN_EVENTS,
    *PLAN_PUBLISH_EVENTS,
    *ARTIFACT_EVENTS,
    *DELEGATION_EVENTS,
    *OBSERVABILITY_EVENTS,
    *REMOTE_DELIVERY_EVENTS,
    *POLICY_EVENTS,
)
LOGGER = logging.getLogger(__name__)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def generate_project_slug(text: str) -> str:
    text = text.translate(str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU"))
    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    cleaned = re.sub(r"[^a-z0-9\s-]", "", ascii_text)
    words = [word for word in cleaned.split() if len(word) > 2]
    slug = "-".join(words[:4])
    return slug or f"project-{datetime.now().strftime('%M%S')}"


class ProjectNotGitRepository(ValueError):
    """A task was submitted for an existing project whose directory is not the
    root of its own Git repository; worktree mode cannot run it (issue #44)."""

    def __init__(self, project_name: str) -> None:
        super().__init__(
            f"'{project_name}' projesi bir Git deposu değil (proje klasörü kendi "
            "Git deposunun kökü olmalı); görev oluşturulmadı. Proje klasöründe "
            "`git init` çalıştırıp ilk commit'i yapın ya da Git deposu olan bir "
            "proje seçin."
        )
        self.project_name = project_name


class ProjectHasNoCommits(ValueError):
    """A task was submitted for an existing project whose Git repository has
    no commit yet; worktree mode needs a HEAD to branch from (issue #119)."""

    def __init__(self, project_name: str) -> None:
        super().__init__(
            f"'{project_name}' projesinin Git deposunun henüz commit'i yok "
            "(HEAD yok); görev oluşturulmadı. Proje klasöründe ilk commit'i "
            "yapın ya da commit'i olan bir proje seçin."
        )
        self.project_name = project_name


# Same shape generate_project_slug produces: lowercase ASCII letters, digits
# and inner hyphens, at most 64 characters (issue #179).
NEW_PROJECT_NAME_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")


class InvalidNewProjectName(ValueError):
    """An operator-chosen name for a new project is not a valid slug (#179)."""

    def __init__(self, project_name: str) -> None:
        super().__init__(
            f"Yeni proje adı geçersiz: {project_name!r}. Ad yalnız küçük harf "
            "(a-z), rakam ve aradaki tirelerden oluşmalı, harf veya rakamla "
            "başlayıp bitmeli ve en fazla 64 karakter olmalı."
        )
        self.project_name = project_name


class NewProjectAlreadyExists(ValueError):
    """An operator asked for a new project under a name already taken (#179)."""

    def __init__(self, project_name: str) -> None:
        super().__init__(
            f"'{project_name}' adında bir proje zaten var; görev oluşturulmadı. "
            "Var olan projeyi seçin ya da başka bir ad verin."
        )
        self.project_name = project_name


@dataclass(frozen=True)
class TaskSubmission:
    project: str
    task_id: str
    agent: str
    task_path: Path
    asset_path: Optional[Path] = None


@dataclass(frozen=True)
class TaskDetails:
    state: TaskState
    runs: List[RunState]
    active_run: Optional[RunState] = None
    workspaces: List[WorkspaceState] = field(default_factory=list)
    validations: List[ValidationResult] = field(default_factory=list)
    reviews: List[ReviewRecord] = field(default_factory=list)
    publishes: List[PublishRecord] = field(default_factory=list)
    routings: List[RoutingDecision] = field(default_factory=list)
    requirement_resolutions: List[ResolvedTaskRequirements] = field(default_factory=list)
    suggestions: list = field(default_factory=list)
    suggestion_decisions: list = field(default_factory=list)
    current_source_fingerprint: Optional[str] = None
    advisory_reviews: list = field(default_factory=list)
    reviewer_routings: list = field(default_factory=list)
    artifacts: list = field(default_factory=list)
    incoming_artifact_handoffs: list = field(default_factory=list)
    outgoing_artifact_handoffs: list = field(default_factory=list)
    execution_contexts: list = field(default_factory=list)
    artifact_issues: list = field(default_factory=list)
    delegations: list = field(default_factory=list)
    continuations: list = field(default_factory=list)
    delegation_issues: list = field(default_factory=list)
    run_issues: list = field(default_factory=list)
    requirement_issues: list = field(default_factory=list)

    def to_dict(self):
        payload = self.state.to_dict()
        latest_workspace = max(
            self.workspaces,
            key=lambda item: (item.attempt, item.created_at),
            default=None,
        )
        latest_validation = max(
            self.validations, key=lambda item: item.started_at, default=None
        )
        latest_review = max(
            self.reviews, key=lambda item: item.created_at, default=None
        )
        latest_publish = max(
            self.publishes, key=lambda item: item.created_at, default=None
        )
        decisions_by_suggestion = {
            item.suggestion_id: item for item in self.suggestion_decisions
        }
        suggestion_views = []
        for suggestion in self.suggestions:
            item = suggestion.to_dict()
            decision = decisions_by_suggestion.get(suggestion.suggestion_id)
            linked = bool(
                decision
                and self.state.accepted_requirement_decision_id == decision.decision_id
            )
            fresh = suggestion.source_task_fingerprint == self.current_source_fingerprint
            effective_status = suggestion.status.value
            if decision and (decision.status == SuggestionStatus.REJECTED or linked):
                effective_status = decision.status.value
            elif suggestion.status == SuggestionStatus.GENERATED and (
                not fresh
                or (
                    self.state.accepted_requirement_suggestion_id
                    and self.state.accepted_requirement_suggestion_id
                    != suggestion.suggestion_id
                )
            ):
                effective_status = SuggestionStatus.SUPERSEDED.value
            item.update(
                {
                    "status": effective_status,
                    "fresh": fresh,
                    "decision": decision.to_dict() if decision else None,
                    "authoritative": linked,
                }
            )
            suggestion_views.append(item)
        latest_snapshot = latest_workspace.snapshot_commit if latest_workspace else None
        advisory_views = []
        for suggestion in self.advisory_reviews:
            item = suggestion.to_dict()
            item["fresh"] = bool(
                suggestion.status == AdvisoryReviewStatus.GENERATED
                and suggestion.snapshot_commit == latest_snapshot
                and latest_review
                and latest_review.status in {ReviewStatus.PENDING, ReviewStatus.IN_REVIEW}
                and latest_review.snapshot_commit == suggestion.snapshot_commit
            )
            item["effective_status"] = (
                suggestion.status.value if item["fresh"] else "stale"
            )
            advisory_views.append(item)
        review_workspace = (
            next(
                (
                    item
                    for item in self.workspaces
                    if item.workspace_id == latest_review.workspace_id
                ),
                None,
            )
            if latest_review is not None
            else None
        )
        read_only_publish_na = bool(
            latest_publish is None
            and latest_review is not None
            and latest_review.status == ReviewStatus.ACCEPTED
            and is_read_only_no_changes(
                self.state,
                self.runs,
                self.requirement_resolutions,
                review_workspace,
                run_issues=self.run_issues,
                requirement_issues=self.requirement_issues,
            )
        )
        publish_status = (
            latest_publish.status.value
            if latest_publish is not None
            else (
                PUBLISH_NOT_APPLICABLE_READ_ONLY
                if read_only_publish_na
                else None
            )
        )
        payload.update(
            {
                "requested_agent": self.state.requested_agent,
                "selected_agent": self.state.selected_agent or self.state.agent,
                "current_agent": self.state.agent,
                "routing": self.routings[-1].to_dict() if self.routings else None,
                "routings": [item.to_dict() for item in self.routings],
                "requirement_resolution": (
                    self.requirement_resolutions[-1].to_dict()
                    if self.requirement_resolutions
                    else None
                ),
                "requirement_resolutions": [
                    item.to_dict() for item in self.requirement_resolutions
                ],
                "requirement_suggestions": suggestion_views,
                "accepted_requirement_suggestion_id": (
                    self.state.accepted_requirement_suggestion_id
                ),
                "accepted_requirement_decision_id": (
                    self.state.accepted_requirement_decision_id
                ),
                "advisory_reviews": advisory_views,
                "reviewer_routing": (
                    self.reviewer_routings[-1].to_dict()
                    if self.reviewer_routings else None
                ),
                "reviewer_routings": [
                    item.to_dict() for item in self.reviewer_routings
                ],
                "artifacts": list(self.artifacts),
                "artifact_count": len(self.artifacts),
                "incoming_artifact_handoffs": list(self.incoming_artifact_handoffs),
                "incoming_artifact_count": len(self.incoming_artifact_handoffs),
                "outgoing_artifact_handoffs": list(self.outgoing_artifact_handoffs),
                "execution_contexts": list(self.execution_contexts),
                "execution_context": (
                    self.execution_contexts[-1] if self.execution_contexts else None
                ),
                "artifact_issues": list(self.artifact_issues),
                "delegations": list(self.delegations),
                "delegation_proposal_count": len(self.delegations),
                "active_specialist_count": sum(1 for item in self.delegations if item.get("derived_status") in {"materialized","running","awaiting_artifact"}),
                "continuations": list(self.continuations),
                "delegation_issues": list(self.delegation_issues),
                "attempt_count": self.state.attempt,
                "last_error": self.state.last_error_message or self.state.error,
                "active_pid": self.active_run.pid if self.active_run else None,
                "last_heartbeat": (
                    self.active_run.heartbeat_at if self.active_run else None
                ),
                "runs": [run.to_dict() for run in self.runs],
                "workspace": (
                    latest_workspace.to_dict() if latest_workspace else None
                ),
                "workspaces": [item.to_dict() for item in self.workspaces],
                "validation": latest_validation.to_dict() if latest_validation else None,
                "validations": [item.to_dict() for item in self.validations],
                "review": latest_review.to_dict() if latest_review else None,
                "reviews": [item.to_dict() for item in self.reviews],
                "publish": latest_publish.to_dict() if latest_publish else None,
                "publishes": [item.to_dict() for item in self.publishes],
                "publish_status": publish_status,
                "publish_proposal_available": bool(
                    latest_review
                    and latest_review.status == ReviewStatus.ACCEPTED
                    and latest_review.snapshot_commit
                    and publish_status != PUBLISH_NOT_APPLICABLE_READ_ONLY
                ),
                "publish_ready": bool(
                    latest_publish
                    and latest_publish.status == PublishStatus.READY
                ),
            }
        )
        return payload


def _pull_request_checks_view(values, redactor) -> list:
    """Bounded, redacted single CI checks of one stored PR record (#88 P2-1)."""
    from .remote_delivery import CHECK_LIMIT, CHECK_TEXT_LIMIT

    output = []
    for item in (values if isinstance(values, list) else [])[:CHECK_LIMIT]:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        output.append({
            "name": redactor.redact_text(str(item.get("name") or ""), max_chars=CHECK_TEXT_LIMIT),
            "workflow": redactor.redact_text(str(item.get("workflow") or ""), max_chars=CHECK_TEXT_LIMIT),
            "outcome": str(item.get("outcome") or "unknown"),
            "state": str(item.get("state") or ""),
            "url": url if isinstance(url, str) and url.startswith("https://") else None,
        })
    return output


def _path_within(path: Path, directory: Path) -> bool:
    return path == directory or directory in path.parents


def _validation_python_extra_read_only(projects_root: Path) -> Tuple[Path, ...]:
    """Read-only bind for the service Python prefix when it lies outside
    SYSTEM_PATHS (e.g. a user-installed release venv). Refuses to open
    anything inside projects_root (fail-closed)."""
    executable = Path(sys.executable)
    canonical_parent = Path(os.path.realpath(executable.parent))
    prefix = Path(os.path.realpath(sys.prefix))
    in_system = any(_path_within(prefix, Path(item)) for item in SYSTEM_PATHS)
    if (
        not executable.is_absolute()
        or not prefix.is_dir()
        or in_system
        or not _path_within(canonical_parent, prefix)
    ):
        return ()
    if _path_within(prefix, Path(os.path.realpath(projects_root))):
        return ()
    return (prefix,)


class CoordinationService:
    def __init__(
        self,
        *,
        repository_root: Path,
        projects_root: Path,
        agent_registry: AgentRegistry,
        plugin_roots: Iterable[Path] = (),
        vcs: Optional[VCSAdapter] = None,
        max_upload_bytes: int = 10 * 1024 * 1024,
        lock_timeout_seconds: float = 5.0,
        stale_lock_seconds: float = 3600.0,
        heartbeat_seconds: float = 30.0,
        cancel_grace_seconds: float = 5.0,
        max_retries: int = 0,
        retry_delay_seconds: float = 30.0,
        orphan_policy: str = "blocked",
        event_outbox_retry_seconds: float = 30.0,
        workspace_mode: str = "shared",
        workspace_manager: Optional[TaskWorkspaceManager] = None,
        validation_pipeline: Optional[ValidationPipeline] = None,
        review_mode: str = "operator",
        max_diff_bytes: int = 256 * 1024,
        publish_vcs: Optional[PublishVCS] = None,
        integration_root: Optional[Path] = None,
        allowed_publish_branches: Iterable[str] = (),
        authorization: Optional[AuthorizationService] = None,
        retention_policy: Optional[RetentionPolicy] = None,
        analyzer_registry: Optional[AnalyzerRegistry] = None,
        reviewer_registry: Optional[ReviewerRegistry] = None,
        planner_registry: Optional[PlannerRegistry] = None,
        critic_registry: Optional[CriticRegistry] = None,
        artifact_limits: Optional[ArtifactLimits] = None,
        delegation_limits: Optional[DelegationLimits] = None,
        usage_cost_rates: Optional[UsageCostRates] = None,
        remote_delivery_enabled: bool = False,
        github_pr_enabled: bool = False,
        allowed_remotes=(),
        default_remote: Optional[str] = None,
        remote_operation_timeout_seconds: int = 30,
        remote_git_provider=None,
        remote_pr_provider=None,
        system_config_summary: Optional[dict] = None,
    ) -> None:
        self.repository_root = Path(repository_root).resolve()
        self.projects_root = Path(projects_root).resolve()
        self.projects_root.mkdir(parents=True, exist_ok=True)
        self.agent_registry = agent_registry
        self.agent_router = AgentRouter(agent_registry)
        self.analyzer_registry = analyzer_registry or AnalyzerRegistry()
        self.reviewer_registry = reviewer_registry or ReviewerRegistry()
        self.reviewer_router = ReviewerRouter(
            self.reviewer_registry, self.agent_registry
        )
        self.planner_registry = planner_registry or PlannerRegistry()
        self.critic_registry = critic_registry or CriticRegistry()
        # VIRTUOSO_AGENT_BOX: what the agent registry runs agents under also
        # binds every other command an agent can influence
        # (virtuoso/boxed_runner.py).
        self.agent_box = getattr(agent_registry, "box_policy", None) or unboxed()
        environment_policy = getattr(agent_registry, "environment_policy", None)
        # Advisory CLIs run a model: read-only, no workspace but the
        # critic's project (its cwd, read-only).
        for registry, workspace in (
            (self.analyzer_registry, None), (self.reviewer_registry, None),
            (self.planner_registry, None), (self.critic_registry, "cwd"),
        ):
            registry.use_process_runner(
                BoxedProcessRunner(self.agent_box, environment_policy, workspace=workspace)
            )
        self.script_registry = ScriptRegistry(plugin_roots)
        self.script_registry.discover()
        # Plugin scripts: the task workspace writable, the canonical project
        # read-only.
        self.script_runner = ScriptRunner(BoxedProcessRunner(
            self.agent_box, environment_policy,
            writable=lambda path: path is not None and self._is_task_workspace(path),
        ))
        self.vcs = vcs
        self._snapshot_ignored: Dict[Path, bool] = {}
        self._snapshot_ignored_warned = False
        self.max_upload_bytes = max_upload_bytes
        self.lock_timeout_seconds = lock_timeout_seconds
        self.stale_lock_seconds = stale_lock_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.cancel_grace_seconds = cancel_grace_seconds
        self.max_retries = max_retries
        self.retry_delay_seconds = retry_delay_seconds
        self.orphan_policy = orphan_policy
        self.event_outbox_retry_seconds = event_outbox_retry_seconds
        if workspace_mode not in {"shared", "worktree"}:
            raise ValueError(f"Unsupported workspace mode: {workspace_mode}")
        if workspace_mode == "worktree" and workspace_manager is None:
            raise ValueError("Worktree mode requires a workspace manager")
        self.workspace_mode = workspace_mode
        self.workspace_manager = workspace_manager
        if validation_pipeline is not None and validation_pipeline.check_runner is None:
            # Check commands run in the task worktree's box, writable.
            validation_pipeline.check_runner = BoxedProcessRunner(
                self.agent_box,
                environment_policy,
                writable=True,
                extra_read_only=_validation_python_extra_read_only(self.projects_root),
            )
        self.validation_pipeline = validation_pipeline
        if review_mode != "operator":
            raise ValueError("Only operator review mode is currently supported")
        if max_diff_bytes <= 0:
            raise ValueError("Diff limit must be positive")
        self.review_mode = review_mode
        self.max_diff_bytes = max_diff_bytes
        self.system_config_summary = dict(system_config_summary or {
            "schema_version": 1,
            "supervisor_enabled": True,
            "max_parallel_tasks": 1,
            "workspace_mode": workspace_mode,
            "review_mode": review_mode,
            "remote_delivery_enabled": bool(remote_delivery_enabled),
            "github_pr_enabled": bool(github_pr_enabled),
            "allowed_remote_count": len(tuple(allowed_remotes)),
            "publish_target_count": len(tuple(allowed_publish_branches)),
        })
        self.system_config_summary.setdefault(
            "remote_git_provider_configured", remote_git_provider is not None
        )
        self.system_config_summary.setdefault(
            "remote_pr_provider_configured", remote_pr_provider is not None
        )
        self.runtime = RuntimeStore(self.projects_root)
        self.authorization = authorization or development_authorization()
        limits_for_policy = artifact_limits or ArtifactLimits()
        delegation_for_policy = delegation_limits or DelegationLimits()
        self.policy_service = ProjectPolicyService(
            projects_root=self.projects_root,
            authorization=self.authorization,
            dispatcher_factory=self._dispatcher,
            runtime=self.runtime,
            bounds=SystemPolicyBounds(
                remote_delivery_enabled=remote_delivery_enabled,
                github_pr_enabled=github_pr_enabled,
                allowed_remotes=tuple(allowed_remotes),
                max_delegation_depth=delegation_for_policy.max_delegation_depth,
                max_delegations_per_task=delegation_for_policy.max_delegations_per_task,
                max_delegated_tasks_per_plan=delegation_for_policy.max_delegated_tasks_per_plan,
                max_artifacts_per_task=limits_for_policy.max_artifacts_per_task,
                max_diff_bytes=max_diff_bytes,
            ),
        )
        self.publish_service = (
            PublishService(
                projects_root=self.projects_root,
                integration_root=integration_root
                or self.projects_root / ".virtuoso" / "integration",
                vcs=publish_vcs,
                validation_pipeline=validation_pipeline,
                workspace_manager=workspace_manager,
                allowed_publish_branches=allowed_publish_branches,
                dispatcher_factory=self._dispatcher,
                authorization=self.authorization,
                policy_service=self.policy_service,
            )
            if publish_vcs is not None
            and validation_pipeline is not None
            and workspace_manager is not None
            else None
        )
        self.cleanup_service = (
            CleanupService(
                projects_root=self.projects_root,
                policy=retention_policy or preserve_all_retention_policy(),
                authorization=self.authorization,
                workspace_manager=workspace_manager,
                publish_vcs=publish_vcs,
                dispatcher_factory=self._dispatcher,
            )
            if workspace_manager is not None and publish_vcs is not None
            else None
        )
        self.plan_service = PlanService(
            projects_root=self.projects_root,
            agent_registry=self.agent_registry,
            planner_registry=self.planner_registry,
            authorization=self.authorization,
            dispatcher_factory=self._dispatcher,
            event_retry_seconds=self.event_outbox_retry_seconds,
            policy_service=self.policy_service,
            validation_profile=(validation_pipeline.profile if validation_pipeline else None),
            critic_registry=self.critic_registry,
        )
        self.artifact_service = ArtifactService(
            projects_root=self.projects_root,
            authorization=self.authorization,
            dispatcher_factory=self._dispatcher,
            limits=limits_for_policy,
            policy_service=self.policy_service,
        )
        self.delegation_service = DelegationService(
            projects_root=self.projects_root,
            authorization=self.authorization,
            dispatcher_factory=self._dispatcher,
            artifact_service=self.artifact_service,
            limits=delegation_for_policy,
            policy_service=self.policy_service,
        )
        self.remote_delivery_service = RemoteDeliveryService(
            projects_root=self.projects_root,
            authorization=self.authorization,
            git_provider=remote_git_provider,
            pr_provider=remote_pr_provider,
            dispatcher_factory=self._dispatcher,
            runtime=self.runtime,
            enabled=remote_delivery_enabled,
            github_pr_enabled=github_pr_enabled,
            allowed_remotes=allowed_remotes,
            default_remote=default_remote,
            policy_service=self.policy_service,
        )
        self.observability_service = ObservabilityService(
            projects_root=self.projects_root,
            authorization=self.authorization,
            runtime=self.runtime,
            delegation_service=self.delegation_service,
            dispatcher_factory=self._dispatcher,
            cost_rates=usage_cost_rates or UsageCostRates(),
            policy_service=self.policy_service,
            system_config_summary=self.system_config_summary,
        )
        self.pilot_operations_service = PilotOperationsService(
            projects_root=self.projects_root,
            authorization=self.authorization,
            runtime=self.runtime,
            health_service=self.observability_service,
        )
        self.plan_publish_service = (
            PlanPublishService(
                projects_root=self.projects_root,
                integration_root=integration_root
                or self.projects_root / ".virtuoso" / "integration",
                vcs=publish_vcs,
                validation_pipeline=validation_pipeline,
                authorization=self.authorization,
                dispatcher_factory=self._dispatcher,
                allowed_publish_branches=allowed_publish_branches,
                policy_service=self.policy_service,
            )
            if publish_vcs is not None and validation_pipeline is not None
            else None
        )

    def can(
        self,
        principal: Principal,
        capability: Capability,
        project_name: Optional[str] = None,
    ) -> bool:
        return self.authorization.authorize(
            principal, capability, project_name
        ).allowed

    def authorization_context(self, principal: Principal) -> dict:
        return {
            "principal": principal,
            "roles": self.authorization.roles_for(principal),
            "capabilities": frozenset(
                item.value for item in self.authorization.capabilities_for(principal)
            ),
        }

    def require_capability(
        self,
        principal: Principal,
        capability: Capability,
        project_name: Optional[str] = None,
        *,
        resource_type: Optional[str] = None,
        resource_id: Optional[str] = None,
    ):
        try:
            return self.authorization.require(principal, capability, project_name)
        except AuthorizationDenied as error:
            self._audit_authorization_denied(
                principal,
                error,
                project_name,
                resource_type=resource_type,
                resource_id=resource_id,
            )
            raise

    def _audit_authorization_denied(
        self,
        principal: Principal,
        error: AuthorizationDenied,
        project_name: Optional[str],
        *,
        resource_type: Optional[str],
        resource_id: Optional[str],
    ) -> None:
        if not project_name or not (self.projects_root / project_name).is_dir():
            return
        try:
            project = ProjectStore.from_name(self.projects_root, project_name)
            self._dispatcher(project).emit(
                Event(
                    AUTHORIZATION_DENIED,
                    _utc_now(),
                    project.project_name,
                    payload={
                        "principal_id": principal.principal_id[:128],
                        "principal_type": principal.principal_type.value,
                        "principal_source": principal.source.value,
                        "capability": error.decision.capability.value,
                        "project": project.project_name,
                        "resource_type": (resource_type or "project")[:64],
                        "resource_id": (resource_id or project.project_name)[:128],
                        "reason": error.decision.reason[:128],
                    },
                )
            )
        except (OSError, ValueError):
            LOGGER.exception("Authorization denial audit failed")

    def agent_definitions(self) -> List[AgentDefinition]:
        return self.agent_registry.definitions()

    def analyzer_names(self) -> tuple[str, ...]:
        return self.analyzer_registry.keys()

    def reviewer_names(self) -> tuple[str, ...]:
        return self.reviewer_registry.keys()

    def get_reviewer_routing_policy(self, project_name: str) -> dict:
        project = ProjectStore.from_name(self.projects_root, project_name)
        return ReviewerRoutingPolicyLoader(
            project, self.reviewer_registry
        ).load().to_dict()

    def reviewer_statuses(self, project_name: Optional[str] = None) -> List[dict]:
        preferred, excluded, fingerprint = (), (), None
        if project_name:
            try:
                policy = ReviewerRoutingPolicyLoader(
                    ProjectStore.from_name(self.projects_root, project_name),
                    self.reviewer_registry,
                ).load()
                preferred, excluded, fingerprint = (
                    policy.preferred_reviewers,
                    policy.excluded_reviewers,
                    policy.fingerprint,
                )
            except ReviewerRoutingPolicyError:
                pass
        statuses = []
        for definition in self.reviewer_registry.definitions(enabled_only=False):
            provider_ok, provider_reason = self.reviewer_registry.provider_status(
                definition.name
            )
            available = False
            has_capability = False
            try:
                agent = self.agent_registry.get_definition(definition.agent_key)
                has_capability = AgentTaskCapability.REVIEW_SUGGEST in agent.capabilities
                probe = self.agent_registry.detect(definition.agent_key)
                available = bool(probe.available and probe.supported and provider_ok)
            except (KeyError, ValueError, OSError):
                pass
            statuses.append(
                {
                    "reviewer": definition.name,
                    "agent_key": definition.agent_key,
                    "enabled": definition.enabled,
                    "available": available,
                    "review_suggest": has_capability,
                    "priority": definition.priority,
                    "preferred": definition.name in preferred,
                    "excluded": definition.name in excluded,
                    "policy_fingerprint": fingerprint,
                    "diagnostic": None if available else provider_reason[:160],
                }
            )
        return statuses

    def preview_reviewer_routing(self, project_name, task_id, *, principal, requested_reviewer="auto"):
        self.require_capability(principal,Capability.REVIEW_ADVISORY_READ,project_name,resource_type="reviewer_routing_preview",resource_id=task_id)
        project=ProjectStore.from_name(self.projects_root,project_name); details=self.get_task(project_name,task_id)
        if not details.workspaces: raise InvalidReviewTransition("Task has no workspace to preview")
        workspace=max(details.workspaces,key=lambda item:(item.attempt,item.created_at))
        if not workspace.snapshot_commit: raise InvalidReviewTransition("Snapshot commit is required for reviewer preview")
        implementing=details.state.completed_by or details.state.agent or details.state.selected_agent or "unknown"
        policy=ReviewerRoutingPolicyLoader(project,self.reviewer_registry).load()
        request=ReviewerSelectionRequest(task_id,project_name,workspace.workspace_id,workspace.snapshot_commit,implementing,requested_reviewer,policy.preferred_reviewers,policy.excluded_reviewers)
        decision=self.reviewer_router.route(request,policy_fingerprint=policy.fingerprint)
        value=decision.to_dict(); value["persisted"]=False; return value

    def planner_names(self) -> tuple[str, ...]:
        return self.planner_registry.keys()

    def critic_names(self) -> tuple[str, ...]:
        return self.critic_registry.keys()

    def list_goals(self, project_name, *, principal=None):
        if principal is not None: self.require_capability(principal, Capability.PLAN_READ, project_name, resource_type="goals", resource_id=project_name)
        goals, issues = self.plan_service.list_goals(project_name); self.record_storage_issues(issues); return goals

    def create_goal(self, project_name, title, description, *, principal):
        return self.plan_service.create_goal(project_name, title, description, principal=principal)

    def generate_plan(self, project_name, goal_id, *, principal, planner_name=None):
        return self.plan_service.generate(project_name, goal_id, principal=principal, planner_name=planner_name)

    def review_plan(self, project_name, goal_id, plan_id, *, principal, critic_name=None):
        return self.plan_service.review(project_name, goal_id, plan_id, principal=principal, critic_name=critic_name)

    def request_plan_replan(self, project_name, goal_id, source_version_id, reason, *, principal):
        return self.plan_service.request_replan(project_name, goal_id, source_version_id, reason, principal=principal)

    def get_project_policy(self, project_name, *, principal):
        self.require_capability(principal, Capability.POLICY_READ, project_name, resource_type="project_policy", resource_id=project_name)
        return self.policy_service.details(project_name)

    def create_project_policy_draft(self, project_name, profile, overrides, *, principal):
        return self.policy_service.create_draft(project_name, profile, overrides, principal=principal)

    def activate_project_policy(self, project_name, policy_id, *, principal):
        return self.policy_service.activate(project_name, policy_id, principal=principal)

    def compare_project_policy(self, project_name, policy_id, *, principal):
        self.require_capability(principal, Capability.POLICY_READ, project_name, resource_type="project_policy", resource_id=policy_id)
        return self.policy_service.diff(project_name, policy_id)

    def explain_project_policy(self, project_name, rule, *, principal):
        self.require_capability(principal, Capability.POLICY_READ, project_name, resource_type="project_policy", resource_id=rule)
        return self.policy_service.explain(project_name, rule)

    def generate_replan(self, project_name, goal_id, request_id, *, principal, planner_name=None):
        return self.plan_service.generate_replan(project_name, goal_id, request_id, principal=principal, planner_name=planner_name)

    def compare_plan(self, project_name, goal_id, plan_id, *, principal):
        return self.plan_service.compare(project_name, goal_id, plan_id, principal=principal)

    def decide_plan(self, project_name, goal_id, plan_id, decision, *, principal, reason="", modified_output=None, high_impact_acknowledged=False):
        return self.plan_service.decide(project_name, goal_id, plan_id, decision, principal=principal, reason=reason, modified_output=modified_output,high_impact_acknowledged=high_impact_acknowledged)

    def activate_plan(self, project_name, goal_id, version_id, *, principal):
        return self.plan_service.activate(project_name, goal_id, version_id, principal=principal)

    def get_plan_details(self, project_name, goal_id, *, principal=None):
        if principal is not None: self.require_capability(principal, Capability.PLAN_READ, project_name, resource_type="goal", resource_id=goal_id)
        details = self.plan_service.details(project_name, goal_id)
        current_policy=self.policy_service.resolve(project_name)
        for version in details.get("versions",[]):
            version["policy_stale"]=bool(version.get("policy_fingerprint") and version.get("policy_fingerprint")!=current_policy.fingerprint)
            version["current_policy_fingerprint"]=current_policy.fingerprint
        if principal is None or self.can(principal, Capability.ARTIFACT_READ, project_name):
            for version in details.get("versions", []):
                for node in version.get("nodes", []):
                    if not node.get("task_id"):
                        continue
                    artifact_details = self.artifact_service.details(
                        project_name, node["task_id"]
                    )
                    node["incoming_artifact_handoffs"] = artifact_details["incoming_handoffs"]
                    node["outgoing_artifact_handoffs"] = artifact_details["outgoing_handoffs"]
                    delegation_details=self.delegation_service.details(project_name,node["task_id"])
                    node["support_delegations"]=delegation_details["delegations"]
        if self.plan_publish_service is not None:
            publish_details = self.plan_publish_service.details(project_name, goal_id)
            details["integrations"] = publish_details["integrations"]
            details["plan_publishes"] = publish_details["plan_publishes"]
            details["issues"] = [*details.get("issues", []), *publish_details.get("issues", [])]
        return details

    def get_plan_graph(self, project_name, goal_id, version_id=None, *, principal=None):
        if principal is not None:
            self.require_capability(
                principal, Capability.PLAN_READ, project_name,
                resource_type="goal", resource_id=goal_id,
            )
        return self.plan_service.graph(project_name, goal_id, version_id)

    def get_project_dag(
        self,
        project_name: str,
        *,
        principal: Optional[Principal] = None,
        goal_id: Optional[str] = None,
    ) -> dict:
        if principal is not None:
            self.require_capability(
                principal,
                Capability.TASK_READ,
                project_name,
                resource_type="project_dag",
                resource_id=project_name,
            )
        project = ProjectStore.from_name(self.projects_root, project_name)
        store = PlanStore(project)
        goals, issues = store.scan_goals()
        self.record_storage_issues(issues)

        target_goal_id = goal_id
        if not target_goal_id and goals:
            target_goal_id = goals[-1].goal_id

        if target_goal_id:
            try:
                graph_data = self.plan_service.graph(project_name, target_goal_id)
                nodes = list(graph_data.get("nodes", []))
                edges = list(graph_data.get("edges", []))

                node_ids = {n.get("planned_task_id") or n.get("node_id") for n in nodes if (n.get("planned_task_id") or n.get("node_id"))}
                missing_nodes = []
                for edge in edges:
                    prereq = edge.get("prerequisite") or edge.get("from_node")
                    dep = edge.get("dependent") or edge.get("to_node")
                    if prereq and prereq not in node_ids and prereq not in missing_nodes:
                        missing_nodes.append(prereq)
                    if dep and dep not in node_ids and dep not in missing_nodes:
                        missing_nodes.append(dep)

                # Cycle detection using Kahn's algorithm
                in_degree = {nid: 0 for nid in node_ids}
                adj = {nid: [] for nid in node_ids}
                for edge in edges:
                    prereq = edge.get("prerequisite") or edge.get("from_node")
                    dep = edge.get("dependent") or edge.get("to_node")
                    if prereq in adj and dep in in_degree:
                        adj[prereq].append(dep)
                        in_degree[dep] += 1

                queue = [nid for nid, deg in in_degree.items() if deg == 0]
                visited_count = 0
                while queue:
                    curr = queue.pop(0)
                    visited_count += 1
                    for neighbor in adj.get(curr, []):
                        in_degree[neighbor] -= 1
                        if in_degree[neighbor] == 0:
                            queue.append(neighbor)

                has_cycle = visited_count < len(node_ids)
                cycle_nodes = [nid for nid, deg in in_degree.items() if deg > 0] if has_cycle else []

                return {
                    "project": project_name,
                    "goal_id": target_goal_id,
                    "nodes": nodes,
                    "edges": edges,
                    "epics": graph_data.get("epics", []),
                    "has_cycle": has_cycle,
                    "cycle_nodes": cycle_nodes,
                    "missing_nodes": missing_nodes,
                    "empty": len(nodes) == 0,
                }
            except Exception as e:
                logging.getLogger("virtuoso.dag").warning("Plan graph failed: %s", e)

        # Fallback to projecting canonical tasks as DAG
        task_store = TaskStore(project)
        task_records, task_issues = task_store.scan_tasks()
        self.record_storage_issues(task_issues)

        nodes = []
        edges = []
        node_ids = set()

        for record in task_records:
            st = record.state
            status_val = st.status.value if hasattr(st.status, "value") else str(st.status)
            nid = st.id
            node_ids.add(nid)
            nodes.append({
                "planned_task_id": nid,
                "node_id": nid,
                "node_key": nid,
                "task_id": nid,
                "linked_task_id": nid,
                "title": f"Task: {nid}",
                "description": f"Status: {status_val}",
                "derived_status": status_val,
                "status": status_val,
                "agent": st.agent or st.requested_agent or "-",
                "attempt": st.attempt,
                "active_run_id": st.active_run_id,
                "dependencies": [st.parent_task_id] if st.parent_task_id else [],
            })
            if st.parent_task_id:
                edges.append({
                    "prerequisite": st.parent_task_id,
                    "dependent": nid,
                    "type": "parent",
                })

        missing_nodes = []
        for edge in edges:
            if edge["prerequisite"] not in node_ids and edge["prerequisite"] not in missing_nodes:
                missing_nodes.append(edge["prerequisite"])

        return {
            "project": project_name,
            "goal_id": None,
            "nodes": nodes,
            "edges": edges,
            "epics": [],
            "has_cycle": False,
            "cycle_nodes": [],
            "missing_nodes": missing_nodes,
            "empty": len(nodes) == 0,
        }

    def create_plan_integration(self, project_name, goal_id, version_id, target_branch=None, *, principal):
        if self.plan_publish_service is None: raise ValueError("Plan publish requires worktree mode")
        return self.plan_publish_service.create_integration(project_name, goal_id, version_id, target_branch, principal=principal)

    def validate_plan_integration(self, project_name, goal_id, integration_id, *, principal):
        if self.plan_publish_service is None: raise ValueError("Plan publish requires worktree mode")
        return self.plan_publish_service.validate_integration(project_name, goal_id, integration_id, principal=principal)

    def create_plan_publish_proposal(self, project_name, goal_id, integration_id, *, principal):
        if self.plan_publish_service is None: raise ValueError("Plan publish requires worktree mode")
        self.policy_service.require(project_name,"publish.plan_publish_enabled")
        return self.plan_publish_service.create_publish_proposal(project_name, goal_id, integration_id, principal=principal)

    def preflight_plan_publish(self, project_name, goal_id, publish_id, *, principal):
        if self.plan_publish_service is None: raise ValueError("Plan publish requires worktree mode")
        return self.plan_publish_service.preflight(project_name, goal_id, publish_id, principal=principal)

    def publish_plan(self, project_name, goal_id, publish_id, *, principal):
        if self.plan_publish_service is None: raise ValueError("Plan publish requires worktree mode")
        self.policy_service.require(project_name,"publish.plan_publish_enabled")
        return self.plan_publish_service.publish(project_name, goal_id, publish_id, principal=principal)

    def cancel_plan(self, project_name, goal_id, version_id, *, principal):
        return self.plan_service.cancel(project_name, goal_id, version_id, principal=principal)

    def reconcile_plans(self, project_name=None):
        projects=[project_name] if project_name else self.list_projects(); output=[]
        for name in projects: output.extend(self.plan_service.reconcile_project(name))
        return output

    def reconcile_delegations(self,project_name=None):
        projects=[project_name] if project_name else self.list_projects();results=[]
        for name in projects:
            completed,issues=self.delegation_service.reconcile_project(name);results.extend(completed)
            for path,kind,error in issues:self.runtime.record_issue(project=name,path=str(path),record_type=kind,error=error)
        return results

    def agent_statuses(self) -> List[dict]:
        statuses = []
        for definition in self.agent_registry.definitions(enabled_only=False):
            available = False
            supported = False
            version = None
            reason = "disabled" if not definition.enabled else None
            if definition.enabled:
                try:
                    probe = self.agent_registry.detect(definition.key)
                    available = probe.available
                    supported = probe.supported
                    version = probe.version
                    reason = (
                        None
                        if probe.available and probe.supported
                        else "unsupported" if probe.available else "unavailable"
                    )
                except (KeyError, ValueError, OSError) as error:
                    reason = str(error)[:160]
            statuses.append(
                {
                    "key": definition.key,
                    "display_name": definition.display_name,
                    "enabled": definition.enabled,
                    "available": available and supported,
                    "version": version,
                    "capabilities": [item.value for item in definition.capabilities],
                    "roles": [item.value for item in definition.roles],
                    "priority": definition.priority,
                    "reason": reason,
                }
            )
        return statuses

    def get_project_routing_policy(self, project_name: str) -> dict:
        if project_name not in self.list_projects():
            raise ValueError(f"Unknown project: {project_name}")
        project = ProjectStore.from_name(self.projects_root, project_name)
        return ProjectRoutingPolicyLoader(project, self.agent_registry).load().to_dict()

    def preview_routing(
        self,
        project_name: str,
        *,
        principal: Optional[Principal] = None,
        requested_agent: str = "auto",
        required_capabilities: Iterable[str | AgentTaskCapability] = (),
        preferred_capabilities: Iterable[str | AgentTaskCapability] = (),
        excluded_agents: Iterable[str] = (),
    ) -> dict:
        if principal is not None:
            self.require_capability(
                principal,
                Capability.TASK_READ,
                project_name,
                resource_type="routing_preview",
                resource_id=project_name,
            )
        if project_name not in self.list_projects():
            raise ValueError(f"Unknown project: {project_name}")
        if requested_agent != "auto":
            self.agent_registry.get_definition(requested_agent)
        excluded = self._validated_task_agents(excluded_agents)
        project = ProjectStore.from_name(self.projects_root, project_name)
        resolution = CompositeTaskRequirementResolver(
            ProjectRoutingPolicyLoader(project, self.agent_registry)
        ).resolve(
            TaskRequirementContext(
                task_id="preview",
                project=project_name,
                outer_attempt=0,
                required_capabilities=parse_agent_capabilities(
                    required_capabilities,
                    field_name="required_capabilities",
                    allow_empty=True,
                ),
                preferred_capabilities=parse_agent_capabilities(
                    preferred_capabilities,
                    field_name="preferred_capabilities",
                    allow_empty=True,
                ),
                excluded_agents=excluded,
            )
        )
        decision = self.agent_router.route(
            RoutingRequest.from_requirements(requested_agent, resolution),
            attempt=0,
        )
        return {
            "requirements": resolution.to_dict(),
            "routing": decision.to_dict(),
            "persisted": False,
        }

    def list_projects(self) -> List[str]:
        names = sorted(
            path.name
            for path in self.projects_root.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        )
        for name in names:
            ProjectStore.from_name(self.projects_root, name)
        return names

    def validate_new_project_name(self, project_name: str) -> str:
        """Return ``project_name`` stripped if it may name a new project.

        Refuses a name that is not a slug or that is already taken by any
        entry under the projects root, so an operator-named project never
        silently reuses an existing one (#179).
        """
        name = project_name.strip()
        if not NEW_PROJECT_NAME_PATTERN.fullmatch(name):
            raise InvalidNewProjectName(name)
        if (self.projects_root / name).exists():
            raise NewProjectAlreadyExists(name)
        return name

    def _require_project_repository_root(self, project_path: Path, project_name: str) -> None:
        """Refuse an existing project that is not the root of its own Git
        repository (#44) or whose repository has no commit yet (#119); the
        task worktree would otherwise block it later."""

        def git(arguments: list[str]):
            return run_git(
                ProcessRunner(),
                arguments,
                actor="git:project-check",
                cwd=project_path,
                executable=getattr(self.workspace_manager, "executable", None),
                timeout_seconds=30,
            )

        result = git(["rev-parse", "--show-toplevel"])
        if result.error_type == "git_config_refused":
            # A refused repository config is reported by the workspace
            # manager with its own reason; do not mislabel it here.
            return
        root = result.stdout.strip() if result.success else ""
        if not root or Path(root).resolve() != project_path.resolve():
            raise ProjectNotGitRepository(project_name)
        head = git(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"])
        if head.error_type == "git_config_refused":
            return
        if not head.success:
            raise ProjectHasNoCommits(project_name)

    def ensure_project_repository(self, project: ProjectStore) -> None:
        git_dir = project.project_path / ".git"
        runner = ProcessRunner()
        if not git_dir.exists():
            init_res = run_git(
                runner, ["init", "-b", "main", str(project.project_path)],
                actor="git:init",
                timeout_seconds=30,
            )
            if not init_res.success:
                run_git(
                    runner, ["init", str(project.project_path)],
                    actor="git:init",
                    timeout_seconds=30,
                )
        check_name = run_git(
            runner, ["-C", str(project.project_path), "config", "user.name"],
            actor="git:config",
            timeout_seconds=10,
        )
        if not check_name.success or not check_name.stdout.strip():
            run_git(
                runner, ["-C", str(project.project_path), "config", "user.name", "Virtuoso"],
                actor="git:config",
                timeout_seconds=10,
            )
        check_email = run_git(
            runner, ["-C", str(project.project_path), "config", "user.email"],
            actor="git:config",
            timeout_seconds=10,
        )
        if not check_email.success or not check_email.stdout.strip():
            run_git(
                runner, ["-C", str(project.project_path), "config", "user.email", "virtuoso@local"],
                actor="git:config",
                timeout_seconds=10,
            )
        gitignore_path = project.project_path / ".gitignore"
        if not gitignore_path.exists():
            gitignore_path.write_text(".ai/\n", encoding="utf-8")
        else:
            try:
                content = gitignore_path.read_text(encoding="utf-8")
                if ".ai" not in content:
                    gitignore_path.write_text(content.rstrip() + "\n.ai/\n", encoding="utf-8")
            except OSError:
                pass
        head_res = run_git(
            runner, ["-C", str(project.project_path), "rev-parse", "HEAD"],
            actor="git:head",
            timeout_seconds=10,
        )
        if not head_res.success or not head_res.stdout.strip():
            readme_path = project.project_path / "README.md"
            if not readme_path.exists():
                readme_path.write_text(f"# {project.project_name}\n", encoding="utf-8")
            run_git(
                runner, ["-C", str(project.project_path), "add", ".gitignore", "README.md"],
                actor="git:add",
                timeout_seconds=10,
            )
            run_git(
                runner, ["-C", str(project.project_path), "commit", "-m", "chore: initialize project repository"],
                actor="git:commit",
                timeout_seconds=30,
            )

    def ensure_project(self, project_name: str) -> str:
        project = ProjectStore.from_name(self.projects_root, project_name)
        self.ensure_project_repository(project)
        return project.project_name

    def read_context(self, project_name: str) -> str:
        project = ProjectStore.from_name(self.projects_root, project_name)
        return project.read_context()

    def list_tasks(self, project_name: Optional[str] = None) -> List[TaskDetails]:
        projects = [project_name] if project_name else self.list_projects()
        details: List[TaskDetails] = []
        for name in projects:
            project = ProjectStore.from_name(self.projects_root, name)
            tasks = TaskStore(project)
            records, issues = tasks.scan_tasks()
            self.record_storage_issues(issues)
            for record in records:
                details.append(self._task_details(tasks, record.state.id))
        return sorted(
            details,
            key=lambda item: item.state.updated_at or item.state.created_at,
            reverse=True,
        )

    def get_task(self, project_name: str, task_id: str) -> TaskDetails:
        project = ProjectStore.from_name(self.projects_root, project_name)
        return self._task_details(TaskStore(project), task_id)

    def get_read_only_report(
        self, details: TaskDetails, *, principal: Principal
    ) -> Optional[ReadOnlyReport]:
        """Redacted latest-attempt stdout of a succeeded read-only task, else None."""
        project_name = details.state.project
        task_id = details.state.id
        self.require_capability(
            principal,
            Capability.TASK_READ,
            project_name,
            resource_type="task_report",
            resource_id=task_id,
        )
        attempt = read_only_report_attempt(details)
        if attempt is None:
            return None
        tasks = TaskStore(ProjectStore.from_name(self.projects_root, project_name))
        try:
            payload = tasks.get_attempt(task_id, attempt)
        except (OSError, ValueError, TypeError) as error:
            # Fail closed: an unreadable or mismatched record shows no report.
            LOGGER.warning(
                "Read-only report unavailable for %s/%s attempt %s: %s",
                project_name, task_id, attempt, error,
            )
            return None
        return build_read_only_report(payload, attempt)

    def get_task_logs(
        self,
        project_name: str,
        task_id: str,
        *,
        principal: Optional[Principal] = None,
        tail: int = 1000,
    ) -> dict:
        if not isinstance(tail, int) or tail <= 0:
            raise ValueError("tail parametresi pozitif bir tam sayı olmalıdır.")

        max_log_tail = 5000
        bounded_tail = min(tail, max_log_tail)

        if principal is not None:
            self.require_capability(
                principal,
                Capability.TASK_READ,
                project_name,
                resource_type="task_logs",
                resource_id=task_id,
            )
        project = ProjectStore.from_name(self.projects_root, project_name)
        tasks = TaskStore(project)
        task = tasks.get_task(task_id)
        attempts, issues = tasks.scan_attempts(task_id)
        self.record_storage_issues(issues)

        from virtuoso.core.redaction import ConservativeContextRedactor
        redactor = ConservativeContextRedactor()
        redacted_attempts: List[dict] = []
        total_lines = 0
        tail_lines: List[str] = []

        if attempts:
            remaining_tail = bounded_tail
            tail_lines_reversed: List[str] = []
            tail_attempts_map: Dict[int, Dict[str, Any]] = {}

            # Process in reverse chronological order
            for idx in reversed(range(len(attempts))):
                item = attempts[idx]
                att_num = item.get("attempt", idx + 1)
                agent = str(item.get("agent") or "unknown")[:128]
                started = str(item.get("started_at") or "")[:64]
                exit_code = item.get("exit_code")
                error_type = item.get("error_type")
                raw_stdout = item.get("stdout") or ""
                raw_stderr = item.get("stderr") or ""

                att_header = f"=== Attempt {att_num} | Agent: {agent} | Started: {started} | Exit: {exit_code} ==="

                s_lines = raw_stdout.splitlines() if raw_stdout else []
                e_lines = raw_stderr.splitlines() if raw_stderr else []

                # Count lines accurately for total_lines
                att_line_count = 1 + len(s_lines)
                if e_lines:
                    att_line_count += 1 + len(e_lines)
                if error_type:
                    att_line_count += 1
                if idx > 0:
                    att_line_count += 1
                total_lines += att_line_count

                touched = False
                matched_stdout: List[str] = []
                matched_stderr: List[str] = []

                # 1. Error line
                if error_type:
                    err_line = f"ERROR: {error_type}"
                    if remaining_tail > 0:
                        tail_lines_reversed.append(err_line)
                        remaining_tail -= 1
                        touched = True

                # 2. Stderr lines + "STDERR:" line
                if e_lines:
                    take_e = min(len(e_lines), remaining_tail) if remaining_tail > 0 else 0
                    if take_e > 0:
                        matched_stderr = e_lines[len(e_lines) - take_e:]
                        tail_lines_reversed.extend(reversed(matched_stderr))
                        remaining_tail -= take_e
                        touched = True
                    if remaining_tail > 0:
                        tail_lines_reversed.append("STDERR:")
                        remaining_tail -= 1
                        touched = True

                # 3. Stdout lines
                if s_lines:
                    take_s = min(len(s_lines), remaining_tail) if remaining_tail > 0 else 0
                    if take_s > 0:
                        matched_stdout = s_lines[len(s_lines) - take_s:]
                        tail_lines_reversed.extend(reversed(matched_stdout))
                        remaining_tail -= take_s
                        touched = True

                # 4. Attempt Header
                if remaining_tail > 0:
                    tail_lines_reversed.append(att_header)
                    remaining_tail -= 1
                    touched = True

                # 5. Separator between attempts (if idx > 0)
                if idx > 0 and remaining_tail > 0:
                    tail_lines_reversed.append("")
                    remaining_tail -= 1

                # If this attempt was touched by the tail, record its bounded stream lines
                if touched or (idx == len(attempts) - 1 and not tail_attempts_map):
                    tail_attempts_map[idx] = {
                        "stdout_lines": matched_stdout,
                        "stderr_lines": matched_stderr,
                    }

            tail_lines = list(reversed(tail_lines_reversed))

            max_stream_chars = max(50_000, bounded_tail * 2000)
            for idx in sorted(tail_attempts_map.keys()):
                item = attempts[idx]
                tinfo = tail_attempts_map[idx]
                st_text = "\n".join(tinfo["stdout_lines"])
                se_text = "\n".join(tinfo["stderr_lines"])

                err_msg = item.get("error_message")
                bounded_err_msg = (
                    redactor.redact_text(str(err_msg), max_chars=1000)
                    if err_msg else None
                )

                raw_box_evidence = item.get("box_evidence")
                try:
                    from virtuoso.core.models import normalize_box_evidence
                    parsed_box_evidence = normalize_box_evidence(raw_box_evidence)
                except ValueError:
                    parsed_box_evidence = None

                redacted_attempts.append({
                    "attempt": item.get("attempt", idx + 1),
                    "agent": str(item.get("agent") or "unknown")[:128],
                    "started_at": str(item.get("started_at") or "")[:64],
                    "finished_at": str(item.get("finished_at") or "")[:64],
                    "exit_code": item.get("exit_code"),
                    "error_type": str(item.get("error_type"))[:128] if item.get("error_type") else None,
                    "error_message": bounded_err_msg,
                    "stdout": redactor.redact_text(st_text, max_chars=max_stream_chars) if st_text else "",
                    "stderr": redactor.redact_text(se_text, max_chars=max_stream_chars) if se_text else "",
                    "run_id": str(item.get("run_id") or "")[:128],
                    "workspace": str(item.get("workspace") or item.get("workspace_path") or "")[:256],
                    "box_evidence": parsed_box_evidence,
                })
        else:
            state = task.state
            status_text = state.status.value if hasattr(state.status, "value") else str(state.status)
            sec_lines = [f"=== Task: {state.id} | Status: {status_text} ==="]
            if state.agent:
                sec_lines.append(f"Agent: {state.agent}")
            if state.started_at:
                sec_lines.append(f"Started at: {state.started_at}")
            if state.completed_at:
                sec_lines.append(f"Completed at: {state.completed_at}")
            if state.result:
                sec_lines.append(f"Result: {state.result}")
            if state.error:
                sec_lines.append(f"Error: {state.error}")

            total_lines = len(sec_lines)
            tail_lines = sec_lines[-bounded_tail:]

        bounded_content = "\n".join(tail_lines)
        redacted = redactor.redact_text(bounded_content, max_chars=1_000_000)
        final_lines = redacted.splitlines()

        return {
            "task_id": task_id,
            "project": project_name,
            "total_lines": total_lines,
            "returned_lines": len(final_lines),
            "attempts_count": len(attempts),
            "content": redacted,
            "attempts": redacted_attempts,
        }

    def get_task_artifacts(
        self, project_name: str, task_id: str, *, principal: Principal
    ) -> dict:
        self.require_capability(
            principal,
            Capability.ARTIFACT_READ,
            project_name,
            resource_type="task_artifacts",
            resource_id=task_id,
        )
        return self.artifact_service.details(project_name, task_id)

    def decide_artifact(
        self,
        project_name: str,
        task_id: str,
        artifact_id: str,
        decision: str,
        *,
        principal: Principal,
        reason: str = "",
    ):
        return self.artifact_service.decide(
            project_name,
            task_id,
            artifact_id,
            decision,
            principal=principal,
            reason=reason,
        )

    def handoff_artifact(
        self,
        project_name: str,
        source_task_id: str,
        artifact_id: str,
        target_task_id: str,
        *,
        principal: Principal,
    ):
        return self.artifact_service.handoff(
            project_name,
            source_task_id,
            artifact_id,
            target_task_id,
            principal=principal,
        )

    def get_delegations(self, project_name, task_id, *, principal):
        self.require_capability(principal,Capability.DELEGATION_READ,project_name,resource_type="delegations",resource_id=task_id)
        return self.delegation_service.details(project_name,task_id)

    def decide_delegation(self,project_name,task_id,delegation_id,decision,*,principal,reason="",modified=None,allow_parent_agent=False):
        return self.delegation_service.decide(project_name,task_id,delegation_id,decision,principal=principal,reason=reason,modified=modified,allow_parent_agent=allow_parent_agent)

    def continue_parent_with_delegation(self,project_name,task_id,delegation_id,artifact_ids,*,principal,instruction=None,carry_source_snapshot=False):
        return self.delegation_service.continue_parent(project_name,task_id,delegation_id,artifact_ids,principal=principal,instruction=instruction,carry_source_snapshot=carry_source_snapshot)

    def get_task_observability(self,project_name,task_id,*,principal,cursor=None,limit=50):
        return self.observability_service.task_view(project_name,task_id,principal=principal,cursor=cursor,limit=limit)

    def get_goal_observability(self,project_name,goal_id,*,principal,cursor=None,limit=50):
        return self.observability_service.goal_view(project_name,goal_id,principal=principal,cursor=cursor,limit=limit)

    def get_observability_analytics(self,project_name,*,principal):
        return self.observability_service.analytics(project_name,principal=principal)

    def get_operations_dashboard(self,*,principal):
        return self.observability_service.operations(principal=principal)

    def get_system_health_report(self, *, principal):
        return self.observability_service.system_health(principal=principal).to_dict()

    def get_maintenance_state(self, *, principal):
        value = self.pilot_operations_service.maintenance(principal=principal)
        return value.to_dict() if value else None

    def set_maintenance_state(self, enabled, reason, *, principal):
        return self.pilot_operations_service.set_maintenance(
            enabled, reason, principal=principal
        ).to_dict()

    def get_pilot_readiness_report(
        self, *, principal, preflight=None, configuration=None, smoke_results=None
    ):
        return self.pilot_operations_service.readiness(
            principal=principal,
            preflight=preflight,
            configuration=configuration,
            smoke_results=smoke_results,
        ).to_dict()

    def export_support_bundle(self, *, principal, limit=50):
        return self.observability_service.export_support_bundle(
            principal=principal, limit=limit
        ).to_dict()

    def export_execution_replay(self,project_name,task_id,attempt,*,principal,format="json"):
        self.policy_service.require(project_name,"observability.replay_export_enabled")
        return self.observability_service.export_replay(project_name,task_id,attempt,principal=principal,format=format)

    def export_plan_replay(self,project_name,goal_id,version_id,*,principal):
        self.policy_service.require(project_name,"observability.replay_export_enabled")
        return self.observability_service.export_plan_replay(project_name,goal_id,version_id,principal=principal)

    def get_operation_journal(self,project_name,*,principal):
        return self.observability_service.journal_view(project_name,principal=principal)

    def retry_quarantined_operation(self,project_name,issue_id,operation_id,*,principal):
        return self.observability_service.retry_quarantined_operation(project_name,issue_id,operation_id,principal=principal)

    def get_remote_delivery_records(self, project_name, *, principal):
        return self.remote_delivery_service.records(project_name, principal)

    def discover_remote_repositories(self, project_name, *, principal):
        return self.remote_delivery_service.discover_remotes(project_name, principal)

    def create_remote_delivery(self, project_name, subject_type, source_publish_id,
                               *, principal, remote_name=None, remote_branch=None,
                               target_branch=None):
        return self.remote_delivery_service.create_delivery(
            project_name, subject_type, source_publish_id, principal,
            remote_name=remote_name, remote_branch=remote_branch,
            target_branch=target_branch,
        )

    def preflight_remote_delivery(self, project_name, delivery_id, *, principal):
        return self.remote_delivery_service.preflight_delivery(
            project_name, delivery_id, principal
        )

    def push_remote_delivery(self, project_name, delivery_id, *, principal):
        return self.remote_delivery_service.push(project_name, delivery_id, principal)

    def propose_remote_pull_request(self, project_name, delivery_id, *, principal,
                                    title=None, body=None):
        return self.remote_delivery_service.propose_pull_request(
            project_name, delivery_id, principal, title=title, body=body
        )

    def preflight_remote_pull_request(self, project_name, pr_record_id, *, principal,
                                      title=None, body=None):
        return self.remote_delivery_service.preflight_pull_request(
            project_name, pr_record_id, principal, title=title, body=body
        )

    def create_remote_pull_request(self, project_name, pr_record_id, *, principal):
        return self.remote_delivery_service.create_pull_request(
            project_name, pr_record_id, principal
        )

    def refresh_remote_pull_request(self, project_name, pr_record_id, *, principal):
        return self.remote_delivery_service.refresh_pull_request(
            project_name, pr_record_id, principal
        )

    def inspect_target_sync(self, project_name, *, principal, remote_name=None):
        return self.remote_delivery_service.inspect_target_sync(
            project_name, principal, remote_name=remote_name
        )

    def sync_target(
        self, project_name, *, principal, expected_local_head, expected_remote_head,
        remote_name=None,
    ):
        return self.remote_delivery_service.sync_target(
            project_name, principal, expected_local_head=expected_local_head,
            expected_remote_head=expected_remote_head, remote_name=remote_name,
        )

    def reconcile_remote_delivery(self, project_name, *, principal):
        return self.remote_delivery_service.reconcile(project_name, principal)

    def cancel_remote_delivery(self,project_name,delivery_id,reason,*,principal):
        return self.remote_delivery_service.cancel_delivery(project_name,delivery_id,principal,reason)

    def cancel_remote_pull_request(self,project_name,pr_record_id,reason,*,principal):
        return self.remote_delivery_service.cancel_pull_request(project_name,pr_record_id,principal,reason)

    def get_remote_uncertainty(self,project_name,*,principal):
        return self.remote_delivery_service.uncertainty_view(project_name,principal)

    def find_task(self, task_id: str) -> TaskDetails:
        for project_name in self.list_projects():
            try:
                return self.get_task(project_name, task_id)
            except TaskNotFoundError:
                continue
        raise TaskNotFoundError(task_id)

    def _task_details(self, tasks: TaskStore, task_id: str) -> TaskDetails:
        record = tasks.get_task(task_id)
        run_records, issues = tasks.scan_runs(task_id)
        self.record_storage_issues(issues)
        runs = [item.state for item in run_records]
        active = next(
            (
                run
                for run in runs
                if run.run_id == record.state.active_run_id
            ),
            None,
        )
        workspace_records, workspace_issues = WorkspaceStore(
            tasks.project
        ).scan(task_id)
        self.record_storage_issues(workspace_issues)
        validations, validation_issues = ValidationStore(tasks.project).scan(task_id)
        reviews, review_issues = ReviewStore(tasks.project).scan(task_id)
        publishes, publish_issues = PublishStore(tasks.project).scan(task_id)
        routings, routing_issues = RoutingStore(tasks.project).scan(task_id)
        resolutions, requirement_issues = RequirementStore(tasks.project).scan(task_id)
        suggestions, suggestion_decisions, suggestion_issues = SuggestionStore(
            tasks.project
        ).scan(task_id)
        advisory_reviews, advisory_review_issues = AdvisoryReviewStore(
            tasks.project
        ).scan(task_id)
        reviewer_routings, reviewer_routing_issues = ReviewerRoutingStore(
            tasks.project
        ).scan(task_id)
        self.record_storage_issues(validation_issues)
        self.record_storage_issues(review_issues)
        self.record_storage_issues(publish_issues)
        self.record_storage_issues(routing_issues)
        self.record_storage_issues(requirement_issues)
        self.record_storage_issues(suggestion_issues)
        self.record_storage_issues(advisory_review_issues)
        self.record_storage_issues(reviewer_routing_issues)
        self._record_advisory_link_issues(
            tasks.project,
            record.state,
            suggestion_decisions,
            reviews,
            advisory_reviews,
        )
        fingerprint = task_source_fingerprint(
            record.task_path.read_text(encoding="utf-8"), record.state
        )
        artifact_details = self.artifact_service.details(
            tasks.project.project_name, task_id
        )
        delegation_details = self.delegation_service.details(
            tasks.project.project_name, task_id
        )
        for error in artifact_details["issues"]:
            self.runtime.record_issue(
                project=tasks.project.project_name,
                path=tasks.project.runtime_reference(tasks.project.tasks_dir / task_id),
                record_type="artifact_metadata",
                error=error,
            )
        return TaskDetails(
            record.state,
            runs,
            active,
            workspace_records,
            validations,
            reviews,
            publishes,
            routings,
            resolutions,
            suggestions,
            suggestion_decisions,
            fingerprint,
            advisory_reviews,
            reviewer_routings,
            artifact_details["artifacts"],
            artifact_details["incoming_handoffs"],
            artifact_details["outgoing_handoffs"],
            artifact_details["execution_contexts"],
            artifact_details["issues"],
            delegation_details["delegations"],
            delegation_details["continuations"],
            delegation_details["issues"],
            run_issues=issues,
            requirement_issues=requirement_issues,
        )

    def _record_advisory_link_issues(
        self,
        project: ProjectStore,
        state: TaskState,
        requirement_decisions,
        reviews,
        advisory_reviews,
    ) -> None:
        """Expose append-before-link crash windows without guessing or rewriting."""
        if not state.accepted_requirement_decision_id:
            required = tuple(state.required_capabilities)
            preferred = tuple(state.preferred_capabilities)
            for decision in requirement_decisions:
                if (
                    decision.status in {SuggestionStatus.ACCEPTED, SuggestionStatus.MODIFIED}
                    and tuple(item.value for item in decision.required_capabilities) == required
                    and tuple(item.value for item in decision.preferred_capabilities) == preferred
                ):
                    self.runtime.record_issue(
                        project=project.project_name,
                        path=project.runtime_reference(
                            project.tasks_dir / state.id / "suggestions"
                            / f"{decision.decision_id}.json"
                        ),
                        record_type="advisory_orphan_decision",
                        error=(
                            "Requirement suggestion decision exists without an "
                            "authoritative task-state link; no automatic repair was attempted"
                        ),
                    )
        known_reviews = {item.suggestion_id for item in advisory_reviews}
        for review in reviews:
            suggestion_id = review.advisory_suggestion_id
            if suggestion_id and suggestion_id not in known_reviews:
                self.runtime.record_issue(
                    project=project.project_name,
                    path=project.runtime_reference(
                        project.tasks_dir / state.id / "reviews"
                        / f"{review.review_id}.json"
                    ),
                    record_type="advisory_review_link",
                    error=(
                        f"Human review references missing advisory suggestion {suggestion_id}; "
                        "no automatic repair was attempted"
                    ),
                )

    def list_workspaces(
        self,
        project_name: Optional[str] = None,
        task_id: Optional[str] = None,
    ):
        projects = [project_name] if project_name else self.list_projects()
        records = []
        for name in projects:
            project = ProjectStore.from_name(self.projects_root, name)
            selected, issues = WorkspaceStore(project).scan(task_id=task_id)
            self.record_storage_issues(issues)
            records.extend(selected)
        return sorted(
            records,
            key=lambda item: (item.created_at, item.workspace_id),
            reverse=True,
        )

    def get_agent_telemetry(self, *, principal: Optional[Principal] = None) -> dict:
        """Fleet telemetry over the projects the principal may read (#91).

        Reads runs, attempts and routing decisions through the stores under
        ``projects_root``; attempt stdout/stderr never leaves this method raw.
        """
        from virtuoso.core.agent_telemetry import (
            TaskTelemetryInput,
            aggregate_agent_telemetry,
        )

        projects = self.list_projects()
        if principal is not None:
            projects = [p for p in projects if self.can(principal, Capability.TASK_READ, p)]
        inputs = []
        for name in projects:
            project = ProjectStore.from_name(self.projects_root, name)
            tasks = TaskStore(project)
            routing_store = RoutingStore(project)
            records, task_issues = tasks.scan_tasks()
            self.record_storage_issues(task_issues)
            for record in records:
                task_id = record.state.id
                runs, run_issues = tasks.scan_runs(task_id)
                attempts, attempt_issues = tasks.scan_attempts(task_id)
                routings, routing_issues = routing_store.scan(task_id)
                self.record_storage_issues(run_issues)
                self.record_storage_issues(attempt_issues)
                self.record_storage_issues(routing_issues)
                inputs.append(
                    TaskTelemetryInput(
                        task_id=task_id,
                        project=name,
                        runs=[
                            {
                                "run_id": run.state.run_id,
                                "agent": run.state.agent,
                                "status": getattr(run.state.status, "value", str(run.state.status)),
                                "started_at": run.state.started_at,
                                "finished_at": run.state.finished_at,
                                "error_type": run.state.error_type,
                            }
                            for run in runs
                        ],
                        attempts=attempts,
                        routing=[routing.to_dict() for routing in routings],
                    )
                )
        payload = aggregate_agent_telemetry(inputs)
        payload["projects"] = projects
        return payload

    def probe_agent_cli(self, agent: str, *, principal: Optional[Principal] = None) -> dict:
        """Daemon-side CLI presence/login probe; never calls a model (#91)."""
        from virtuoso.core.agent_telemetry import (
            AGENT_KEYS,
            apply_registry_state,
            apply_run_home_login,
            probe_agent_cli,
        )

        key = (agent or "").lower().replace("_", "-")
        if principal is not None:
            self.require_capability(
                principal,
                Capability.SUPERVISOR_READ,
                resource_type="agent_probe",
                resource_id=key or "unknown",
            )
        if key not in AGENT_KEYS:
            raise ValueError(f"Unknown agent: {agent!r}")
        policy = getattr(self.agent_registry, "environment_policy", None)
        result = apply_run_home_login(probe_agent_cli(key), key, policy)
        return {"agent": key, **apply_registry_state(result, key, self.agent_registry)}

    def list_agent_sessions(
        self,
        project_name: Optional[str] = None,
        *,
        principal: Optional[Principal] = None,
        task_id: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict:
        if limit <= 0:
            limit = 100
        limit = min(limit, 500)
        offset = max(offset, 0)

        if project_name:
            if principal is not None:
                self.require_capability(
                    principal,
                    Capability.TASK_READ,
                    project_name,
                    resource_type="sessions",
                    resource_id=project_name,
                )
            projects = [project_name]
        else:
            projects = self.list_projects()
            if principal is not None:
                projects = [p for p in projects if self.can(principal, Capability.TASK_READ, p)]

        from virtuoso.core.redaction import ConservativeContextRedactor
        redactor = ConservativeContextRedactor()

        all_sessions = []
        for name in projects:
            try:
                project = ProjectStore.from_name(self.projects_root, name)
                tasks = TaskStore(project)
                if task_id:
                    try:
                        task_records = [tasks.get_task(task_id)]
                    except TaskNotFoundError:
                        continue
                else:
                    task_records, t_issues = tasks.scan_tasks()
                    self.record_storage_issues(t_issues)

                for trec in task_records:
                    tid = trec.state.id
                    runs, r_issues = tasks.scan_runs(tid)
                    attempts, a_issues = tasks.scan_attempts(tid)
                    self.record_storage_issues(r_issues)
                    self.record_storage_issues(a_issues)

                    att_map = {}
                    for a in attempts:
                        att_num = a.get("attempt")
                        if att_num is not None:
                            att_map[att_num] = a

                    seen_attempts = set()
                    for r in runs:
                        st = r.state
                        att_num = st.attempt
                        seen_attempts.add(att_num)
                        matching_att = att_map.get(att_num, {})

                        status_val = st.status.value if hasattr(st.status, "value") else str(st.status)
                        is_active = status_val in {"starting", "running"}
                        if is_active and trec.state.status.value not in {"running", "starting"}:
                            is_active = False

                        log_preview = ""
                        stdout_str = matching_att.get("stdout") or ""
                        stderr_str = matching_att.get("stderr") or ""
                        combined_recent = (stderr_str or stdout_str).strip().splitlines()
                        if combined_recent:
                            log_preview = "\n".join(combined_recent[-3:])
                            log_preview = redactor.redact_text(log_preview, max_chars=300)

                        err_msg = matching_att.get("error_message") or (f"exit {st.exit_code}" if st.exit_code not in (None, 0) else "")
                        if err_msg:
                            err_msg = redactor.redact_text(str(err_msg), max_chars=300)

                        all_sessions.append({
                            "session_id": st.run_id,
                            "run_id": st.run_id,
                            "task_id": tid,
                            "project": name,
                            "agent": st.agent or matching_att.get("agent") or trec.state.agent or "unknown",
                            "attempt": att_num,
                            "status": status_val,
                            "is_active": is_active,
                            "started_at": st.started_at or matching_att.get("started_at") or "",
                            "completed_at": getattr(st, "finished_at", None) or getattr(st, "finalized_at", None) or matching_att.get("finished_at") or "",
                            "exit_code": st.exit_code,
                            "error": err_msg or st.error_type or "",
                            "workspace_id": st.workspace_id or "",
                            "workspace_path": st.workspace_path or matching_att.get("workspace") or "",
                            "log_preview": log_preview,
                        })

                    for att_num, a in att_map.items():
                        if att_num in seen_attempts:
                            continue
                        exit_code = a.get("exit_code")
                        is_active = a.get("finished_at") is None and trec.state.status.value == "running"
                        if is_active:
                            status_val = "running"
                        elif exit_code == 0:
                            status_val = "succeeded"
                        elif exit_code is not None:
                            status_val = "failed"
                        else:
                            status_val = "completed"

                        log_preview = ""
                        combined_recent = (a.get("stderr") or a.get("stdout") or "").strip().splitlines()
                        if combined_recent:
                            log_preview = "\n".join(combined_recent[-3:])
                            log_preview = redactor.redact_text(log_preview, max_chars=300)

                        err_msg = a.get("error_message") or (f"exit {exit_code}" if exit_code not in (None, 0) else "")
                        if err_msg:
                            err_msg = redactor.redact_text(str(err_msg), max_chars=300)

                        all_sessions.append({
                            "session_id": f"{tid}#att_{att_num}",
                            "run_id": a.get("run_id") or "",
                            "task_id": tid,
                            "project": name,
                            "agent": a.get("agent") or trec.state.agent or "unknown",
                            "attempt": att_num,
                            "status": status_val,
                            "is_active": is_active,
                            "started_at": a.get("started_at") or "",
                            "completed_at": a.get("finished_at") or "",
                            "exit_code": exit_code,
                            "error": err_msg or a.get("error_type") or "",
                            "workspace_id": "",
                            "workspace_path": a.get("workspace") or "",
                            "log_preview": log_preview,
                        })

                    if not runs and not attempts and trec.state.status.value == "running":
                        all_sessions.append({
                            "session_id": f"{tid}#active",
                            "run_id": trec.state.active_run_id or "",
                            "task_id": tid,
                            "project": name,
                            "agent": trec.state.agent or "unknown",
                            "attempt": trec.state.attempt,
                            "status": "running",
                            "is_active": True,
                            "started_at": trec.state.started_at or "",
                            "completed_at": "",
                            "exit_code": None,
                            "error": "",
                            "workspace_id": "",
                            "workspace_path": "",
                            "log_preview": "",
                        })
            except Exception as e:
                logging.getLogger("virtuoso.sessions").warning("Session scan error on %s: %s", name, e)

        def _sort_key(s):
            return (
                1 if s.get("is_active") else 0,
                s.get("started_at") or "",
                s.get("attempt") or 0,
            )
        all_sessions.sort(key=_sort_key, reverse=True)

        total = len(all_sessions)
        paged = all_sessions[offset : offset + limit]

        return {
            "sessions": paged,
            "total": total,
            "limit": limit,
            "offset": offset,
            "project": project_name,
            "task_id": task_id,
        }

    def get_project_pr_and_reviews(
        self,
        project_name: str,
        *,
        principal: Optional[Principal] = None,
        task_id: Optional[str] = None,
    ) -> dict:
        if principal is not None:
            self.require_capability(
                principal,
                Capability.TASK_READ,
                project_name,
                resource_type="project_reviews",
                resource_id=project_name,
            )
        project = ProjectStore.from_name(self.projects_root, project_name)

        reviews = []
        task_store = TaskStore(project)
        review_store = ReviewStore(project)
        from virtuoso.core.redaction import ConservativeContextRedactor
        redactor = ConservativeContextRedactor()

        if task_id:
            task_ids = [task_id]
        else:
            task_records, t_issues = task_store.scan_tasks()
            self.record_storage_issues(t_issues)
            task_ids = [t.state.id for t in task_records]

        for tid in task_ids:
            task_reviews, r_issues = review_store.scan(tid)
            self.record_storage_issues(r_issues)
            for r in task_reviews:
                r_dict = r.to_dict()
                if r_dict.get("reason"):
                    r_dict["reason"] = redactor.redact_text(r_dict["reason"], max_chars=1000)
                if r_dict.get("validation_summary"):
                    r_dict["validation_summary"] = redactor.redact_text(r_dict["validation_summary"], max_chars=1000)
                reviews.append(r_dict)

        reviews.sort(key=lambda x: (x.get("created_at") or "", x.get("review_id") or ""), reverse=True)

        pull_requests = []
        deliveries = []
        enabled = False
        github_pr_enabled = False
        provider_status = {
            "available": False,
            "reason": "disabled",
            "message": "GitHub PR entegrasyonu sistem ayarlarında devre dışı veya yetkisiz.",
        }

        can_remote = principal is None or self.can(principal, Capability.REMOTE_READ, project_name)
        if can_remote:
            try:
                remote_data = self.get_remote_delivery_records(project_name, principal=principal)
                enabled = bool(remote_data.get("enabled", False))
                github_pr_enabled = bool(remote_data.get("github_pr_enabled", False))
                deliveries = remote_data.get("deliveries", [])
                raw_prs = remote_data.get("pull_requests", [])

                if task_id:
                    task_deliv_ids = {
                        d.get("delivery_id")
                        for d in deliveries
                        if (d.get("source_provenance") or {}).get("task_id") == task_id
                    }
                    pull_requests = [
                        pr for pr in raw_prs if pr.get("delivery_id") in task_deliv_ids
                    ]
                else:
                    pull_requests = raw_prs

                for pr in pull_requests:
                    if pr.get("body_summary"):
                        pr["body_summary"] = redactor.redact_text(pr["body_summary"], max_chars=2000)
                    if pr.get("failure_reason"):
                        pr["failure_reason"] = redactor.redact_text(pr["failure_reason"], max_chars=500)
                    pr["checks"] = _pull_request_checks_view(pr.get("checks"), redactor)

                if github_pr_enabled:
                    try:
                        provider = getattr(self.remote_delivery_service, "pr_provider", None)
                        if provider is not None:
                            contract = provider.verify_contract("github.com")
                            if getattr(contract, "success", False):
                                provider_status = {
                                    "available": True,
                                    "reason": "ok",
                                    "message": "GitHub CLI sağlayıcısı hazır ve kimlik doğrulandı.",
                                }
                            else:
                                reason_code = getattr(contract, "reason", "unavailable")
                                provider_status = {
                                    "available": False,
                                    "reason": reason_code or "unavailable",
                                    "message": f"GitHub sağlayıcısı bağlanılamadı: {reason_code or 'kimlik doğrulanamadı'}",
                                }
                        else:
                            provider_status = {
                                "available": False,
                                "reason": "github_provider_unconfigured",
                                "message": "GitHub PR sağlayıcısı yapılandırılmamış.",
                            }
                    except Exception as pe:
                        provider_status = {
                            "available": False,
                            "reason": "provider_error",
                            "message": f"GitHub sağlayıcı kontrolü başarısız: {str(pe)[:100]}",
                        }
                else:
                    provider_status = {
                        "available": False,
                        "reason": "github_pr_disabled",
                        "message": "GitHub PR özelliği devre dışı (VIRTUOSO_GITHUB_PR_ENABLED=false). Sahte veri sunulmaz.",
                    }
            except Exception as e:
                logging.getLogger("virtuoso.pr").warning("Remote delivery records failed: %s", e)

        return {
            "project": project_name,
            "task_id": task_id,
            "enabled": enabled,
            "github_pr_enabled": github_pr_enabled,
            # The desktop offers "refresh CI" only when the daemon would accept it.
            "can_refresh_pull_requests": bool(can_remote and (
                principal is None
                or self.can(principal, Capability.REMOTE_PR_READ, project_name)
            )),
            "provider_status": provider_status,
            "pull_requests": pull_requests,
            "reviews": reviews,
            "deliveries_count": len(deliveries),
            "prs_count": len(pull_requests),
            "reviews_count": len(reviews),
        }

    def validate_run_workspace(
        self, project: ProjectStore, run: RunState
    ) -> bool:
        if self.workspace_mode != "worktree" or not run.workspace_id:
            return True
        records, issues = WorkspaceStore(project).scan(run.task_id)
        self.record_storage_issues(issues)
        workspace = next(
            (item for item in records if item.workspace_id == run.workspace_id),
            None,
        )
        if workspace is None:
            self.runtime.record_issue(
                project=project.project_name,
                path=project.runtime_reference(
                    project.tasks_dir / run.task_id / "workspaces"
                ),
                record_type="workspace_state",
                error=f"Workspace record missing for active run {run.run_id}",
            )
            return False
        manager = self.workspace_manager
        if manager is None:
            return False
        try:
            manager.validate_workspace(project, workspace)
        except WorkspaceError as error:
            self.runtime.record_issue(
                project=project.project_name,
                path=workspace.path,
                record_type="workspace_state",
                error=str(error),
            )
            return False
        return True

    def list_issues(self):
        self.list_tasks()
        deliveries = self.list_outbox_events()
        issues = self.runtime.read_issues()
        issues.extend(
            {
                "schema_version": 1,
                "issue_id": f"outbox:{item['event_id']}",
                "key": f"{item['project']}:event_delivery:{item['event_id']}",
                "project": item["project"],
                "path": item["path"],
                "record_type": "event_delivery",
                "error": item["last_error"],
                "first_seen_at": item["created_at"],
                "last_seen_at": item["last_attempt_at"] or item["created_at"],
            }
            for item in deliveries
            if item["delivery_status"] == "pending" and item["last_error"]
        )
        return sorted(
            issues,
            key=lambda item: item.get("last_seen_at", ""),
            reverse=True,
        )

    def list_reviewer_routing_issues(self):
        return [item for item in self.list_issues() if item.get("record_type")=="reviewer_routing_state"]

    def list_artifact_quarantine(self, *, principal):
        self.require_capability(principal,Capability.ARTIFACT_READ,resource_type="artifact_quarantine",resource_id="artifact")
        acknowledgements={item.get("payload",{}).get("issue_id"):item for item in self.runtime.read_events() if item.get("event")=="artifact.quarantine_acknowledged"}
        output=[]
        for issue in self.list_issues():
            if not str(issue.get("record_type") or "").startswith("artifact_"):continue
            item=dict(issue);item["acknowledged"]=item.get("issue_id") in acknowledgements;output.append(item)
        return output

    def acknowledge_artifact_quarantine(self,issue_id,*,principal,reason=""):
        self.require_capability(principal,Capability.QUARANTINE_ACKNOWLEDGE,resource_type="artifact_quarantine",resource_id=issue_id)
        issue=next((x for x in self.list_artifact_quarantine(principal=principal) if x.get("issue_id")==issue_id),None)
        if issue is None:raise ValueError("Artifact quarantine issue not found")
        return self.runtime.append_event("artifact.quarantine_acknowledged",owner_id=principal.principal_id,payload={"issue_id":issue_id,"reason":str(reason)[:2000]})

    def resolve_runtime_issue(self, issue_id, *, principal, reason):
        """Operator resolve for a non-artifact runtime issue (ADR 0033).

        The record is kept, marked resolved and audited; it reopens if it recurs.
        """
        self.require_capability(
            principal, Capability.QUARANTINE_ACKNOWLEDGE,
            resource_type="runtime_issue", resource_id=issue_id,
        )
        reason = str(reason or "").strip()
        if not reason:
            raise ValueError("A resolution reason is required")
        issue = next((x for x in self.runtime.read_issues() if x.get("issue_id") == issue_id), None)
        if issue is None:
            raise ValueError("Runtime issue not found")
        if str(issue.get("record_type") or "").startswith("artifact_"):
            raise ValueError("Artifact quarantine uses its own acknowledge flow")
        resolved = self.runtime.resolve_issue(
            issue_id, resolved_by=principal.principal_id, reason=reason,
        )
        self.runtime.append_event(
            "runtime.issue_resolved",
            owner_id=principal.principal_id,
            payload={
                "issue_id": issue_id,
                "record_type": resolved.get("record_type"),
                "project": resolved.get("project"),
                "last_seen_at": resolved.get("last_seen_at"),
                "reason": reason[:2000],
            },
        )
        return resolved

    def export_artifact_quarantine(self,issue_id,*,principal):
        self.require_capability(principal,Capability.QUARANTINE_EXPORT,resource_type="artifact_quarantine",resource_id=issue_id)
        issue=next((x for x in self.list_artifact_quarantine(principal=principal) if x.get("issue_id")==issue_id),None)
        if issue is None:raise ValueError("Artifact quarantine issue not found")
        return {"schema_version":1,"exported_at":_utc_now(),"exported_by":principal.principal_id,"issue":issue,"source_record_mutated":False}

    def list_outbox_events(self, project_name: Optional[str] = None):
        projects = [project_name] if project_name else self.list_projects()
        summaries = []
        for name in projects:
            project = ProjectStore.from_name(self.projects_root, name)
            records, issues = OutboxStore(project).scan()
            self.record_storage_issues(issues)
            for record in records:
                summaries.append(
                    {
                        "event_id": record.event_id,
                        "event_name": record.event_name,
                        "project": record.project,
                        "task_id": record.task_id,
                        "run_id": record.run_id,
                        "delivery_status": record.delivery_status,
                        "delivery_attempts": record.delivery_attempts,
                        "created_at": record.created_at,
                        "last_attempt_at": record.last_attempt_at,
                        "delivered_at": record.delivered_at,
                        "last_error": record.last_error,
                        "path": (
                            project.ai_dir
                            / "outbox"
                            / f"{record.event_id}.json"
                        ).relative_to(self.projects_root).as_posix(),
                    }
                )
        return sorted(
            summaries, key=lambda item: item["created_at"], reverse=True
        )

    def get_outbox_health(self, project_name: Optional[str] = None):
        records = self.list_outbox_events(project_name)
        pending = [item for item in records if item["delivery_status"] == "pending"]
        failed = [item for item in pending if item["last_error"]]
        return {
            "pending_events": len(pending),
            "failed_deliveries": len(failed),
            "oldest_pending": min(
                (item["created_at"] for item in pending), default=None
            ),
        }

    def get_supervisor_health(self):
        health = self.runtime.read_health()
        observer = SupervisorLease(
            self.runtime.lease_path,
            owner_id="health-observer",
            timeout_seconds=1,
        )
        lease = observer.inspect()
        if lease is not None and SupervisorLease.is_healthy(lease):
            state = health.get("state", "active")
            if health.get("owner_id") != lease.owner_id:
                state = "active"
            health.update(
                {
                    "state": state,
                    "owner_id": lease.owner_id,
                    "pid": lease.pid,
                    "started_at": lease.started_at,
                    "heartbeat_at": lease.heartbeat_at,
                    "lease_expires_at": lease.lease_expires_at,
                }
            )
        else:
            health["state"] = "offline"
            health["lease_expires_at"] = (
                lease.lease_expires_at if lease else None
            )
        health["queued_count"] = sum(
            item.state.status == TaskStatus.QUEUED for item in self.list_tasks()
        )
        return health

    def record_storage_issues(self, issues) -> None:
        for issue in issues:
            try:
                display_path = issue.path.relative_to(self.projects_root).as_posix()
            except ValueError:
                display_path = issue.path.name
            self.runtime.record_issue(
                project=issue.project,
                path=display_path,
                record_type=issue.record_type,
                error=issue.error,
            )

    def submit_task(
        self,
        description: str,
        *,
        principal: Optional[Principal] = None,
        agent: Optional[str] = None,
        project_name: Optional[str] = None,
        source: str = "CLI",
        asset_name: Optional[str] = None,
        asset_content: Optional[bytes] = None,
        required_capabilities: Iterable[str | AgentTaskCapability] = (),
        preferred_capabilities: Iterable[str | AgentTaskCapability] = (),
        excluded_agents: Iterable[str] = (),
    ) -> TaskSubmission:
        if not description.strip():
            raise ValueError("Task description must not be empty")
        agent_key = agent or self.agent_registry.default_agent
        routing_mode = "automatic" if agent_key == "auto" else "explicit"
        if routing_mode == "explicit":
            self.agent_registry.get_definition(agent_key)
        required = parse_agent_capabilities(
            required_capabilities,
            field_name="required_capabilities",
            allow_empty=True,
        )
        preferred = parse_agent_capabilities(
            preferred_capabilities,
            field_name="preferred_capabilities",
            allow_empty=True,
        )
        excluded = self._validated_task_agents(excluded_agents)
        if asset_content is not None and len(asset_content) > self.max_upload_bytes:
            raise ValueError(f"Upload exceeds {self.max_upload_bytes} byte limit")
        selected_project = project_name or generate_project_slug(description)
        if principal is not None:
            self.require_capability(
                principal,
                Capability.TASK_SUBMIT,
                selected_project,
                resource_type="project",
                resource_id=selected_project,
            )
        project_path = self.projects_root / selected_project
        project_existed = project_path.exists()
        if project_existed and self.workspace_mode == "worktree":
            # Checked before ProjectStore touches the directory, so a refused
            # project is left exactly as the user had it.
            self._require_project_repository_root(project_path, selected_project)
        project = ProjectStore.from_name(self.projects_root, selected_project)
        if not project_existed:
            self.ensure_project_repository(project)
        tasks = TaskStore(project)
        task_id = tasks.generate_task_id()
        lock_manager = LockManager(project.ai_dir)

        with lock_manager.project_lock(
            owner=f"submit:{task_id}",
            timeout_seconds=self.lock_timeout_seconds,
            stale_after_seconds=self.stale_lock_seconds,
        ):
            stored_asset = None
            if asset_content is not None:
                safe_name = Path(asset_name or "upload.bin").name
                stored_asset = project.resolve_asset(f"{task_id}_{safe_name}")
                atomic_write_bytes(stored_asset, asset_content)

            asset_reference = (
                project.runtime_reference(stored_asset)
                if stored_asset
                else "Yok"
            )
            markdown = (
                f"# Task {task_id}\n"
                f"- **Project:** {project.project_name}\n"
                f"- **Agent:** {agent_key}\n"
                f"- **Required capabilities:** {', '.join(item.value for item in required)}\n"
                f"- **Preferred capabilities:** {', '.join(item.value for item in preferred) or 'Yok'}\n"
                f"- **Asset:** {asset_reference}\n"
                f"- **Source:** {source}\n\n"
                f"## Görev\n{description}\n"
            )
            record = tasks.create_task(
                markdown,
                agent=agent_key,
                task_id=task_id,
                max_retries=self.max_retries,
                routing_mode=routing_mode,
                required_capabilities=(item.value for item in required),
                preferred_capabilities=(item.value for item in preferred),
                excluded_agents=excluded,
            )
            dispatcher = self._dispatcher(project)
            if not project_existed:
                dispatcher.emit(
                    Event(PROJECT_CREATED, _utc_now(), project.project_name)
                )
            dispatcher.emit(
                Event(
                    TASK_CREATED,
                    _utc_now(),
                    project.project_name,
                    task_id=task_id,
                    agent=agent_key,
                    payload={
                        "source": source,
                        "asset": asset_reference,
                        **(
                            self._principal_payload(
                                principal, Capability.TASK_SUBMIT
                            )
                            if principal is not None
                            else {}
                        ),
                    },
                )
            )
        return TaskSubmission(
            project.project_name,
            task_id,
            agent_key,
            record.task_path,
            stored_asset,
        )

    def execute_task(
        self,
        project_name: str,
        task_id: str,
        agent: Optional[str] = None,
        *,
        supervisor_id: Optional[str] = None,
        on_run_started: Optional[Callable[[str], None]] = None,
        on_process_started: Optional[Callable[[str, int], None]] = None,
        is_shutdown_requested: Optional[Callable[[], bool]] = None,
    ) -> OrchestrationOutcome:
        if not self.pilot_operations_service.admission_allowed():
            selected = agent or self.agent_registry.default_agent
            now = _utc_now()
            result = ExecutionResult(
                False,
                selected,
                None,
                stderr="pilot_maintenance_mode",
                error_type="maintenance_mode",
                started_at=now,
                finished_at=now,
            )
            return OrchestrationOutcome(False, selected, None, result, [result])
        project = ProjectStore.from_name(self.projects_root, project_name)
        tasks = TaskStore(project)
        record = tasks.get_task(task_id)
        execution_policy=self.policy_service.resolve(project_name).rules.execution
        if record.state.attempt>=execution_policy.max_task_attempts:
            if record.state.status==TaskStatus.QUEUED:tasks.mark_blocked(task_id,"project_policy_max_task_attempts")
            return self._not_runnable_outcome(tasks,task_id,record.state.agent or "auto")
        running=sum(item.state.status==TaskStatus.RUNNING for item in tasks.scan_tasks()[0])
        if record.state.status==TaskStatus.QUEUED and running>=execution_policy.max_parallel_tasks:
            result=ExecutionResult(False,record.state.agent or "auto",None,stderr="project_policy_parallel_task_limit",error_type="project_parallel_task_limit",started_at=_utc_now(),finished_at=_utc_now())
            return OrchestrationOutcome(False,record.state.agent or "auto",None,result,[result])
        if record.state.task_category == "support_task":
            try:
                parent_task_id = record.state.parent_task_id
                if not parent_task_id:  # TaskStore._validate_routing_state rejects this on load
                    raise ValueError("Support task linkage is incomplete")
                parent = tasks.get_task(parent_task_id).state
                self.delegation_service._require_plan_active(project, parent)
            except (OSError, ValueError):
                if record.state.status == TaskStatus.QUEUED:
                    tasks.mark_blocked(task_id, "delegation_parent_plan_not_active")
                return self._not_runnable_outcome(
                    tasks, task_id, record.state.agent or "auto"
                )
        agent_key = agent or record.state.agent or self.agent_registry.default_agent
        requested_agent = agent or record.state.requested_agent or self.agent_registry.default_agent
        dispatcher = self._dispatcher(project)
        if self.workspace_mode == "worktree":
            try:
                with FileLock(
                    project.ai_dir / "locks" / "policy-execution-admission.lock",
                    owner=f"policy-admission:{task_id}",
                    timeout_seconds=self.lock_timeout_seconds,
                    stale_after_seconds=self.stale_lock_seconds,
                ):
                    current = tasks.get_task(task_id)
                    if not self._plan_execution_admitted(project_name,tasks,current.state):
                        return self._not_runnable_outcome(tasks,task_id,current.state.agent or "auto")
                    execution_policy = self.policy_service.resolve(project_name).rules.execution
                    if current.state.attempt >= execution_policy.max_task_attempts:
                        if current.state.status == TaskStatus.QUEUED:
                            tasks.mark_blocked(task_id, "project_policy_max_task_attempts")
                        return self._not_runnable_outcome(tasks, task_id, current.state.agent or "auto")
                    running = sum(item.state.status == TaskStatus.RUNNING for item in tasks.scan_tasks()[0])
                    if current.state.status == TaskStatus.QUEUED and running >= execution_policy.max_parallel_tasks:
                        result = ExecutionResult(False,current.state.agent or "auto",None,stderr="project_policy_parallel_task_limit",error_type="project_parallel_task_limit",started_at=_utc_now(),finished_at=_utc_now())
                        return OrchestrationOutcome(False,current.state.agent or "auto",None,result,[result])
                    claimed = tasks.claim_for_execution(task_id)
            except InvalidTaskTransition:
                return self._not_runnable_outcome(tasks, task_id, requested_agent)
            except LockTimeoutError as error:
                result = ExecutionResult(False,requested_agent,None,stderr=str(error),error_type="lock_timeout",started_at=_utc_now(),finished_at=_utc_now())
                return OrchestrationOutcome(False,requested_agent,None,result,[result])
            return self._execute_worktree_task(
                project,
                tasks,
                record,
                requested_agent,
                dispatcher,
                claimed=claimed,
                supervisor_id=supervisor_id,
                on_run_started=on_run_started,
                on_process_started=on_process_started,
                is_shutdown_requested=is_shutdown_requested,
            )
        lock_manager = LockManager(project.ai_dir)
        try:
            with lock_manager.project_lock(
                owner=f"execute:{task_id}:{agent_key}",
                timeout_seconds=self.lock_timeout_seconds,
                stale_after_seconds=self.stale_lock_seconds,
            ):
                current = tasks.get_task(task_id)
                if current.state.status != TaskStatus.QUEUED:
                    result = ExecutionResult(
                        False,
                        agent_key,
                        None,
                        stderr=(
                            "Task is not runnable: "
                            f"{current.state.status.value}"
                        ),
                        error_type="task_not_runnable",
                        started_at=_utc_now(),
                        finished_at=_utc_now(),
                    )
                    return OrchestrationOutcome(False, requested_agent, None, result, [result])
                if not self._plan_execution_admitted(project_name,tasks,current.state):
                    return self._not_runnable_outcome(tasks,task_id,current.state.agent or "auto")
                claimed = tasks.claim_for_execution(task_id)
                routed = self._route_claimed_task(
                    project, tasks, claimed, requested_agent, dispatcher
                )
                if isinstance(routed, OrchestrationOutcome):
                    return routed
                decision, selected_agent = routed
                return self._run_claimed_task(
                    project,
                    tasks,
                    record,
                    selected_agent,
                    dispatcher,
                    supervisor_id=supervisor_id,
                    on_run_started=on_run_started,
                    on_process_started=on_process_started,
                    is_shutdown_requested=is_shutdown_requested,
                    required_capabilities=decision.required_capabilities,
                )
        except LockTimeoutError as error:
            current = tasks.get_task(task_id)
            if current.state.status == TaskStatus.QUEUED:
                tasks.mark_blocked(task_id, str(error))
            result = ExecutionResult(
                False,
                agent_key,
                None,
                stderr=str(error),
                error_type="lock_timeout",
                started_at=_utc_now(),
                finished_at=_utc_now(),
            )
            dispatcher.emit(
                Event(
                    TASK_FAILED,
                    _utc_now(),
                    project.project_name,
                    task_id=task_id,
                    agent=agent_key,
                    payload={"status": "blocked", "error_type": "lock_timeout"},
                )
            )
            return OrchestrationOutcome(False, agent_key, None, result, [result])

    def _execute_worktree_task(
        self,
        project: ProjectStore,
        tasks: TaskStore,
        record,
        agent_key: str,
        dispatcher: EventDispatcher,
        *,
        claimed=None,
        supervisor_id: Optional[str],
        on_run_started: Optional[Callable[[str], None]],
        on_process_started: Optional[Callable[[str, int], None]],
        is_shutdown_requested: Optional[Callable[[], bool]],
    ) -> OrchestrationOutcome:
        if claimed is None:
            try:
                claimed = tasks.claim_for_execution(record.state.id)
            except InvalidTaskTransition:
                return self._not_runnable_outcome(
                    tasks, record.state.id, agent_key
                )
        routed = self._route_claimed_task(
            project, tasks, claimed, agent_key, dispatcher
        )
        if isinstance(routed, OrchestrationOutcome):
            return routed
        decision, agent_key = routed
        manager = self.workspace_manager
        if manager is None:  # validated at construction; defensive boundary
            raise RuntimeError("Workspace manager is unavailable")
        try:
            dependency_snapshots, composition_order = self.plan_service.dependency_context(
                project.project_name, claimed.state
            )
            carry_options = {}
            try:
                continuation = self.delegation_service.continuation_for_execution(
                    project, claimed.state
                )
                carried = (
                    self.delegation_service.verified_carry(
                        project, claimed.state, continuation
                    )
                    if continuation is not None
                    else None
                )
            except (DelegationTransitionError, OSError) as error:
                raise WorkspaceError(
                    str(error), error_type="continuation_snapshot_invalid"
                ) from error
            if carried is not None:
                carry_options["carried_snapshot"] = carried
            workspace = manager.create_workspace(
                project,
                record.state.id,
                claimed.state.attempt + 1,
                owner_supervisor_id=supervisor_id,
                dependency_snapshots=dependency_snapshots,
                composition_order=composition_order,
                **carry_options,
            )
        except (WorkspaceError, InvalidPlanTransition) as error:
            error_type = getattr(error, "error_type", "dependency_not_ready")
            tasks.block_workspace_failure(
                record.state.id, str(error), error_type
            )
            result = ExecutionResult(
                False,
                agent_key,
                None,
                stderr=str(error),
                error_type=error_type,
                started_at=_utc_now(),
                finished_at=_utc_now(),
            )
            dispatcher.emit(
                Event(
                    TASK_FAILED,
                    _utc_now(),
                    project.project_name,
                    task_id=record.state.id,
                    agent=agent_key,
                    payload={
                        "status": "blocked",
                        "error_type": error_type,
                    },
                )
            )
            return OrchestrationOutcome(False, agent_key, None, result, [result])
        return self._run_claimed_task(
            project,
            tasks,
            record,
            agent_key,
            dispatcher,
            supervisor_id=supervisor_id,
            on_run_started=on_run_started,
            on_process_started=on_process_started,
            is_shutdown_requested=is_shutdown_requested,
            workspace=workspace,
            required_capabilities=decision.required_capabilities,
        )

    def _route_claimed_task(
        self,
        project: ProjectStore,
        tasks: TaskStore,
        claimed,
        requested_agent: str,
        dispatcher: EventDispatcher,
    ) -> Union[OrchestrationOutcome, Tuple[RoutingDecision, str]]:
        outer_attempt = claimed.state.attempt + 1
        governance = self.policy_service.resolve(project.project_name).rules.execution
        known_agents = set(self.agent_registry.keys(enabled_only=False))
        policy_excluded = set(governance.denied_agent_keys)
        if governance.allowed_agent_keys:
            policy_excluded.update(known_agents - set(governance.allowed_agent_keys))
        try:
            resolution = CompositeTaskRequirementResolver(
                ProjectRoutingPolicyLoader(project, self.agent_registry)
            ).resolve(
                TaskRequirementContext(
                    task_id=claimed.state.id,
                    project=project.project_name,
                    outer_attempt=outer_attempt,
                    required_capabilities=parse_agent_capabilities(
                        claimed.state.required_capabilities,
                        field_name="required_capabilities",
                        allow_empty=True,
                    ),
                    preferred_capabilities=parse_agent_capabilities(
                        claimed.state.preferred_capabilities,
                        field_name="preferred_capabilities",
                        allow_empty=True,
                    ),
                    excluded_agents=tuple(sorted(set(claimed.state.excluded_agents) | policy_excluded)),
                    accepted_advisory_id=(
                        claimed.state.accepted_requirement_suggestion_id
                    ),
                )
            )
        except (ProjectRoutingPolicyError, ValueError) as error:
            message = str(error)[:500]
            dispatcher.emit(
                Event(
                    REQUIREMENTS_FAILED,
                    _utc_now(),
                    project.project_name,
                    task_id=claimed.state.id,
                    payload={"outer_attempt": outer_attempt, "reason": message},
                )
            )
            self.runtime.record_issue(
                project=project.project_name,
                path=f"{project.project_name}/.ai/routing.json",
                record_type="routing_policy",
                error=message,
            )
            tasks.block_workspace_failure(
                claimed.state.id, message, "requirement_resolution_failed"
            )
            result = ExecutionResult(
                False,
                requested_agent,
                None,
                stderr=message,
                error_type="requirement_resolution_failed",
                started_at=_utc_now(),
                finished_at=_utc_now(),
            )
            return OrchestrationOutcome(False, requested_agent, None, result, [result])
        RequirementStore(project).create(resolution)
        tasks.record_requirement_resolution(
            claimed.state.id, resolution.resolution_id
        )
        dispatcher.emit(
            Event(
                REQUIREMENTS_RESOLVED,
                resolution.created_at,
                project.project_name,
                task_id=claimed.state.id,
                event_id=resolution.event_id,
                payload={
                    "resolution_id": resolution.resolution_id,
                    "outer_attempt": resolution.outer_attempt,
                    "required_capabilities": [
                        item.value for item in resolution.required_capabilities
                    ],
                    "preferred_capabilities": [
                        item.value for item in resolution.preferred_capabilities
                    ],
                    "excluded_agents": list(resolution.excluded_agents),
                    "preferred_agents": list(resolution.preferred_agents),
                    "policy_fingerprint": resolution.policy_fingerprint,
                    "composition_version": resolution.composition_version,
                    "accepted_advisory_id": (
                        claimed.state.accepted_requirement_suggestion_id
                    ),
                },
            )
        )
        request = RoutingRequest.from_requirements(requested_agent, resolution)
        request = replace(request,preferred_roles=parse_agent_roles(claimed.state.preferred_roles,field_name="preferred_roles"))
        decision = self.agent_router.route(request, attempt=outer_attempt)
        RoutingStore(project).create(decision)
        event_name = ROUTING_SELECTED if decision.succeeded else ROUTING_FAILED
        dispatcher.emit(
            Event(
                event_name,
                decision.created_at,
                project.project_name,
                task_id=claimed.state.id,
                agent=decision.selected_agent,
                event_id=decision.event_id,
                payload={
                    "routing_id": decision.routing_id,
                    "mode": decision.mode,
                    "selected_agent": decision.selected_agent,
                    "required_capabilities": list(decision.required_capabilities),
                    "reason": decision.reason[:200],
                },
            )
        )
        if decision.selected_agent is None:
            tasks.block_routing_failure(claimed.state.id, decision.reason)
            result = ExecutionResult(
                False,
                requested_agent,
                None,
                stderr=decision.reason,
                error_type="no_eligible_agent",
                started_at=decision.created_at,
                finished_at=_utc_now(),
            )
            return OrchestrationOutcome(False, requested_agent, None, result, [result])
        tasks.record_routing(
            claimed.state.id,
            routing_decision_id=decision.routing_id,
            selected_agent=decision.selected_agent,
            routing_mode=decision.mode,
        )
        return decision, decision.selected_agent

    def _run_claimed_task(
        self,
        project: ProjectStore,
        tasks: TaskStore,
        record,
        agent_key: str,
        dispatcher: EventDispatcher,
        *,
        supervisor_id: Optional[str],
        on_run_started: Optional[Callable[[str], None]],
        on_process_started: Optional[Callable[[str, int], None]],
        is_shutdown_requested: Optional[Callable[[], bool]],
        workspace: Optional[WorkspaceState] = None,
        required_capabilities: Iterable[str] = (),
    ) -> OrchestrationOutcome:
        manager = self.workspace_manager
        required_capabilities = tuple(required_capabilities)

        def run_started(run_id: str) -> None:
            if workspace is not None and manager is not None:
                manager.mark_in_use(
                    project, record.state.id, workspace.workspace_id, run_id
                )
            if on_run_started:
                on_run_started(run_id)

        execution_path = (
            manager.workspace_path(workspace)
            if workspace is not None and manager is not None
            else None
        )
        tracker = DurableRunTracker(
            heartbeat_seconds=self.heartbeat_seconds,
            cancel_grace_seconds=self.cancel_grace_seconds,
            supervisor_id=supervisor_id,
            workspace_id=workspace.workspace_id if workspace else None,
            workspace_path=workspace.path if workspace else None,
            workspace_branch=workspace.branch if workspace else None,
            workspace_base_revision=workspace.base_revision if workspace else None,
            on_run_started=run_started,
            on_process_started=on_process_started,
            is_shutdown_requested=is_shutdown_requested,
        )
        completed_workspace = None
        artifact_manifest = None
        delegation_manifest = None
        required_capability_names = {
            item.value if isinstance(item, AgentTaskCapability) else str(item)
            for item in required_capabilities
        }
        test_guidance = None
        if self.validation_pipeline is not None and required_capability_names & {
            AgentTaskCapability.TEST_WRITE.value,
            AgentTaskCapability.TEST_FIX.value,
        }:
            test_guidance = (
                self.validation_pipeline.profile.test_generation_guidance()
            )

        def create_execution_context(attempt: int, run_id: str, selected_agent: str):
            return self.artifact_service.create_execution_context_delivery(
                project,
                record.state.id,
                attempt,
                run_id,
                selected_agent,
                workspace=workspace,
                validation_guidance=test_guidance,
            )

        def collect_completion_evidence(result: ExecutionResult):
            nonlocal artifact_manifest, delegation_manifest, completed_workspace
            if execution_path is None or workspace is None or manager is None:
                return CompletionEvidence(
                    1,
                    bool(result.process_success),
                    False,
                    WorkspaceEffect.NOT_EVALUATED,
                    EffectiveExecutionOutcome.COMPLETED,
                    (),
                    "workspace_effect_not_applicable",
                )
            artifact_manifest = self._take_artifact_manifest(project, execution_path)
            delegation_manifest = self._take_delegation_manifest(project, execution_path)
            completed_workspace = manager.complete_workspace(
                project, record.state.id, workspace.workspace_id
            )
            if completed_workspace.status.value != "completed":
                self.runtime.record_issue(
                    project=project.project_name,
                    path=completed_workspace.path,
                    record_type="workspace_state",
                    error=(
                        completed_workspace.last_error
                        or "Workspace diff collection failed"
                    ),
                )
                raise ValueError(
                    completed_workspace.last_error or "workspace_completion_failed"
                )
            changed_files = tuple(sorted(completed_workspace.changed_files))
            mutation_required = requires_workspace_mutation(required_capabilities)
            # A continuation workspace starts from the carried prior-attempt
            # snapshot; only this attempt's own delta proves new work.
            if mutation_required and not _own_changed_files(completed_workspace):
                return CompletionEvidence(
                    1,
                    bool(result.process_success),
                    True,
                    WorkspaceEffect.NO_CHANGES,
                    EffectiveExecutionOutcome.INCOMPLETE,
                    (),
                    "required code modification produced no workspace changes",
                )
            return CompletionEvidence(
                1,
                bool(result.process_success),
                mutation_required,
                (
                    WorkspaceEffect.CHANGES_PRESENT
                    if changed_files
                    else WorkspaceEffect.NO_CHANGES
                ),
                EffectiveExecutionOutcome.COMPLETED,
                changed_files,
                (
                    "required workspace changes are present"
                    if mutation_required
                    else "workspace mutation was not required"
                ),
            )

        try:
            outcome = Orchestrator(
                self.agent_registry,
                event_dispatcher=dispatcher,
                run_tracker=tracker,
            ).execute_task(
                tasks,
                record.state.id,
                agent_key,
                execution_path=execution_path,
                required_capabilities=required_capabilities,
                execution_context_factory=create_execution_context,
                completion_evidence_factory=(
                    collect_completion_evidence if workspace is not None else None
                ),
            )
            if execution_path is not None:
                if artifact_manifest is None:
                    artifact_manifest = self._take_artifact_manifest(
                        project, execution_path
                    )
                if delegation_manifest is None:
                    delegation_manifest = self._take_delegation_manifest(
                        project, execution_path
                    )
        finally:
            if (
                workspace is not None
                and manager is not None
                and completed_workspace is None
            ):
                try:
                    completed_workspace = manager.complete_workspace(
                        project, record.state.id, workspace.workspace_id
                    )
                    if completed_workspace.status.value == "invalid":
                        self.runtime.record_issue(
                            project=project.project_name,
                            path=completed_workspace.path,
                            record_type="workspace_state",
                            error=(
                                completed_workspace.last_error
                                or "Workspace diff collection failed"
                            ),
                        )
                except WorkspaceError as error:
                    LOGGER.exception(
                        "Workspace finalization failed for %s", workspace.workspace_id
                    )
                    self.runtime.record_issue(
                        project=project.project_name,
                        path=workspace.path,
                        record_type="workspace_state",
                        error=str(error),
                    )
        if artifact_manifest is not None and execution_path is not None:
            try:
                if not outcome.success or not outcome.completed_by:
                    raise ArtifactValidationError(
                        "artifact_source_execution_not_successful"
                    )
                self.artifact_service.create_from_manifest(
                    project.project_name,
                    record.state.id,
                    artifact_manifest,
                    source_agent=outcome.completed_by,
                    workspace_id=workspace.workspace_id if workspace else None,
                    internal=True,
                )
            except (OSError, ValueError) as error:
                self.runtime.record_issue(
                    project=project.project_name,
                    path=str(Path(execution_path) / ".virtuoso-artifacts.json"),
                    record_type="artifact_manifest",
                    error=str(error) or error.__class__.__name__,
                )
        if delegation_manifest is not None and execution_path is not None:
            try:
                if not outcome.success or not outcome.completed_by:
                    raise DelegationValidationError("delegation_source_execution_not_successful")
                self.delegation_service.create_from_manifest(
                    project.project_name,record.state.id,delegation_manifest,
                    source_agent=outcome.completed_by,internal=True,
                )
            except (OSError,ValueError) as error:
                self.runtime.record_issue(project=project.project_name,path=str(Path(execution_path)/".virtuoso-delegations.json"),record_type="delegation_manifest",error=str(error) or error.__class__.__name__)
        if (
            outcome.success
            and completed_workspace is not None
            and completed_workspace.status.value == "completed"
            and self.validation_pipeline is not None
        ):
            try:
                self.validate_workspace(
                    project.project_name, completed_workspace.workspace_id
                )
            except Exception as error:
                LOGGER.exception(
                    "Post-execution validation failed for %s",
                    completed_workspace.workspace_id,
                )
                self.runtime.record_issue(
                    project=project.project_name,
                    path=completed_workspace.path,
                    record_type="validation_state",
                    error=str(error),
                )
        completing_agent = outcome.completed_by or outcome.result.agent
        summary = (
            f"`{record.task_path}` görevi {completing_agent} tarafından tamamlandı."
            if outcome.success
            else f"`{record.task_path}` görevi başarısız: {outcome.result.error_type}."
        )
        project.update_handoff(completing_agent, summary)
        dispatcher.emit(
            Event(
                HANDOFF_CREATED,
                _utc_now(),
                project.project_name,
                task_id=record.state.id,
                agent=completing_agent,
                payload={
                    "success": outcome.success,
                    "workspace_id": workspace.workspace_id if workspace else None,
                },
            )
        )
        return outcome

    def _take_artifact_manifest(
        self,
        project: ProjectStore,
        execution_path: Path,
    ):
        """Remove and parse the reserved channel before workspace diffing."""
        manifest_path = Path(execution_path) / ".virtuoso-artifacts.json"
        if not manifest_path.is_file():
            return None
        try:
            maximum = (
                self.artifact_service.limits.max_artifact_bytes
                * self.artifact_service.limits.max_artifacts_per_task
            )
            if manifest_path.stat().st_size > maximum:
                raise ArtifactValidationError("artifact_manifest_too_large")
            return json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError) as error:
            self.runtime.record_issue(
                project=project.project_name,
                path=str(manifest_path),
                record_type="artifact_manifest",
                error=str(error) or error.__class__.__name__,
            )
            return None
        finally:
            try:
                manifest_path.unlink(missing_ok=True)
            except OSError as error:
                self.runtime.record_issue(
                    project=project.project_name,
                    path=str(manifest_path),
                    record_type="artifact_manifest_cleanup",
                    error=str(error),
                )

    # UID expected to own agent-written channel files. None means this
    # process's own UID (agents share it until separate agent UIDs exist).
    agent_channel_owner_uid: Optional[int] = None

    def _take_delegation_manifest(self,project,execution_path):
        manifest_path=Path(execution_path)/".virtuoso-delegations.json"
        if not os.path.lexists(manifest_path):return None
        owner=self.agent_channel_owner_uid if self.agent_channel_owner_uid is not None else os.geteuid()
        try:
            raw=read_agent_channel_file(manifest_path,max_bytes=64*1024,expected_uid=owner)
            if raw is None:return None
            return json.loads(raw.decode("utf-8"))
        except UnsafeChannelFile as error:
            self.runtime.record_issue(project=project.project_name,path=str(manifest_path),record_type="delegation_manifest",error="delegation_manifest_"+str(error).removeprefix("channel_file_"));return None
        except (OSError,ValueError,json.JSONDecodeError) as error:
            self.runtime.record_issue(project=project.project_name,path=str(manifest_path),record_type="delegation_manifest",error=str(error) or error.__class__.__name__);return None
        finally:
            try:manifest_path.unlink(missing_ok=True)
            except OSError as error:self.runtime.record_issue(project=project.project_name,path=str(manifest_path),record_type="delegation_manifest_cleanup",error=str(error))

    def _is_task_workspace(self, path) -> bool:
        """``path`` lies in a task worktree (not the canonical project)."""
        root = getattr(self.workspace_manager, "worktree_root", None)
        if root is None:
            return False
        try:
            Path(os.path.realpath(path)).relative_to(Path(os.path.realpath(root)))
        except ValueError:
            return False
        return True

    @staticmethod
    def _not_runnable_outcome(
        tasks: TaskStore, task_id: str, agent_key: str
    ) -> OrchestrationOutcome:
        current = tasks.get_task(task_id)
        result = ExecutionResult(
            False,
            agent_key,
            None,
            stderr=f"Task is not runnable: {current.state.status.value}",
            error_type="task_not_runnable",
            started_at=_utc_now(),
            finished_at=_utc_now(),
        )
        return OrchestrationOutcome(False, agent_key, None, result, [result])

    def _plan_execution_admitted(self,project_name,tasks,state):
        if not state.plan_version_id or state.task_category!="primary_task":
            return True
        try:
            self.plan_service.assert_task_admissible(project_name,state)
            return True
        except (OSError,ValueError,KeyError,TypeError) as error:
            current=tasks.get_task(state.id).state
            reason=str(error) or "plan_task_admission_uncertain"
            if current.status==TaskStatus.QUEUED and reason!="plan_parallel_task_limit":
                tasks.mark_dependency_blocked(
                    state.id,reason[:1000],
                )
            return False

    def _workspace(self, project: ProjectStore, workspace_id: str) -> WorkspaceState:
        records, issues = WorkspaceStore(project).scan()
        self.record_storage_issues(issues)
        matches = [item for item in records if item.workspace_id == workspace_id]
        if len(matches) != 1:
            raise ValueError(f"Workspace not found: {workspace_id}")
        return matches[0]

    @staticmethod
    def _task_requires_workspace_mutation(project: ProjectStore, task: TaskState) -> bool:
        capabilities = task.required_capabilities
        if task.requirement_resolution_id:
            resolution = RequirementStore(project).get(
                task.id, task.requirement_resolution_id
            )
            capabilities = resolution.required_capabilities
        return requires_workspace_mutation(capabilities)

    def validate_workspace(self, project_name: str, workspace_id: str):
        if self.validation_pipeline is None:
            raise ValueError("Validation pipeline is unavailable")
        project = ProjectStore.from_name(self.projects_root, project_name)
        workspace = self._workspace(project, workspace_id)
        if workspace.status.value != "completed":
            raise ValueError("Only completed workspaces can be validated")
        task = TaskStore(project).get_task(workspace.task_id).state
        if self._task_requires_workspace_mutation(project, task) and not _own_changed_files(workspace):
            raise ValueError("no_required_changes")
        dispatcher = self._dispatcher(project)
        dispatcher.emit(
            Event(
                VALIDATION_STARTED,
                _utc_now(),
                project.project_name,
                task_id=workspace.task_id,
                payload={"workspace_id": workspace.workspace_id},
            )
        )
        validation = self.validation_pipeline.run(
            project,
            workspace,
            requirement=(
                ValidationRequirement.REQUIRED
                if self._task_requires_workspace_mutation(project, task)
                else ValidationRequirement.NOT_REQUIRED
            ),
        )
        review = ReviewRecord(
            schema_version=1,
            review_id=f"review_{uuid.uuid4().hex}",
            task_id=workspace.task_id,
            workspace_id=workspace.workspace_id,
            workspace_generation=workspace.attempt,
            status=ReviewStatus.PENDING,
            reviewer_type="service",
            reviewer="service:validation",
            created_at=_utc_now(),
            validation_summary=validation.summary,
            validation_id=validation.validation_id,
        )
        ReviewStore(project).create(review)
        WorkspaceStore(project).update(
            workspace.task_id,
            workspace.workspace_id,
            validation_id=validation.validation_id,
            review_id=review.review_id,
        )
        dispatcher.emit(
            Event(
                VALIDATION_PASSED
                if validation.allows_progression
                else VALIDATION_FAILED,
                _utc_now(),
                project.project_name,
                task_id=workspace.task_id,
                payload={
                    "workspace_id": workspace.workspace_id,
                    "validation_id": validation.validation_id,
                    "status": validation.status.value,
                    "summary": validation.summary,
                },
            )
        )
        dispatcher.emit(
            Event(
                REVIEW_CREATED,
                _utc_now(),
                project.project_name,
                task_id=workspace.task_id,
                payload={
                    "workspace_id": workspace.workspace_id,
                    "review_id": review.review_id,
                    "validation_id": validation.validation_id,
                },
            )
        )
        return validation, review

    def revalidate_workspace(
        self,
        project_name: str,
        workspace_id: str,
        *,
        principal: Principal,
    ):
        """Create a new validation record while preserving the pending review."""
        self.require_capability(
            principal,
            Capability.VALIDATION_RUN,
            project_name,
            resource_type="workspace",
            resource_id=workspace_id,
        )
        if self.validation_pipeline is None:
            raise ValueError("Validation pipeline is unavailable")
        project = ProjectStore.from_name(self.projects_root, project_name)
        workspace = self._workspace(project, workspace_id)
        if workspace.status.value != "completed":
            raise ValueError("Only completed workspaces can be revalidated")
        task = TaskStore(project).get_task(workspace.task_id).state
        if self._task_requires_workspace_mutation(project, task) and not _own_changed_files(workspace):
            raise InvalidReviewTransition("no_required_changes")
        _, review = self._review_context(project, workspace)
        if review.status not in {ReviewStatus.PENDING, ReviewStatus.IN_REVIEW}:
            raise InvalidReviewTransition("Only pending review can be revalidated")
        if review.snapshot_commit or workspace.snapshot_commit:
            raise InvalidReviewTransition("Cannot revalidate after snapshot")
        dispatcher = self._dispatcher(project)
        dispatcher.emit(Event(
            VALIDATION_STARTED,
            _utc_now(),
            project.project_name,
            task_id=workspace.task_id,
            payload={
                "workspace_id": workspace.workspace_id,
                "manual": True,
                **self._principal_payload(principal, Capability.VALIDATION_RUN),
            },
        ))
        validation = self.validation_pipeline.run(
            project,
            workspace,
            requirement=(
                ValidationRequirement.REQUIRED
                if self._task_requires_workspace_mutation(project, task)
                else ValidationRequirement.NOT_REQUIRED
            ),
        )
        ReviewStore(project).attach_validation(
            workspace.task_id,
            review.review_id,
            validation.validation_id,
            validation.summary,
        )
        WorkspaceStore(project).update(
            workspace.task_id,
            workspace.workspace_id,
            validation_id=validation.validation_id,
        )
        dispatcher.emit(Event(
            VALIDATION_PASSED
            if validation.allows_progression
            else VALIDATION_FAILED,
            _utc_now(),
            project.project_name,
            task_id=workspace.task_id,
            payload={
                "workspace_id": workspace.workspace_id,
                "validation_id": validation.validation_id,
                "status": validation.status.value,
                "summary": validation.summary,
                "manual": True,
                **self._principal_payload(principal, Capability.VALIDATION_RUN),
            },
        ))
        return validation

    def inspect_workspace_diff(self, project_name: str, workspace_id: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        workspace = self._workspace(project, workspace_id)
        if workspace.cleanup_status == "removed":
            raise WorkspaceError(
                "workspace_removed", error_type="workspace_removed"
            )
        if self.workspace_manager is None:
            raise ValueError("Workspace manager is unavailable")
        return self.workspace_manager.inspect_diff(
            project, workspace, self.max_diff_bytes
        )

    def snapshot_workspace(
        self,
        project_name: str,
        workspace_id: str,
        *,
        principal: Principal,
    ):
        self.require_capability(
            principal,
            Capability.WORKSPACE_SNAPSHOT,
            project_name,
            resource_type="workspace",
            resource_id=workspace_id,
        )
        project = ProjectStore.from_name(self.projects_root, project_name)
        workspace = self._workspace(project, workspace_id)
        if self.workspace_manager is None:
            raise ValueError("Workspace manager is unavailable")
        task = TaskStore(project).get_task(workspace.task_id).state
        if self._task_requires_workspace_mutation(project, task) and not _own_changed_files(workspace):
            raise InvalidReviewTransition("no_required_changes")
        validation, review = self._review_context(project, workspace)
        if not validation.allows_progression:
            raise InvalidReviewTransition("Validation has not passed")
        current = self.workspace_manager.fingerprint_workspace(project, workspace)
        if current != validation.workspace_fingerprint:
            raise InvalidReviewTransition("validation_stale")
        result = self.workspace_manager.snapshot_workspace(project, workspace)
        ReviewStore(project).attach_snapshot(
            workspace.task_id,
            review.review_id,
            result.commit,
            snapshot_fingerprint=current,
        )
        self._dispatcher(project).emit(
            Event(
                WORKSPACE_SNAPSHOTTED,
                _utc_now(),
                project.project_name,
                task_id=workspace.task_id,
                payload={
                    "workspace_id": workspace.workspace_id,
                    "review_id": review.review_id,
                    "snapshot_commit": result.commit,
                    "created": result.created,
                    **self._principal_payload(
                        principal, Capability.WORKSPACE_SNAPSHOT
                    ),
                },
            )
        )
        return result

    def run_advisory_review(
        self,
        project_name: str,
        task_id: str,
        *,
        principal: Principal,
        reviewer_name: Optional[str] = None,
        preferred_reviewers: Iterable[str] = (),
        excluded_reviewers: Iterable[str] = (),
    ) -> ReviewSuggestion:
        self.policy_service.require(project_name,"review.advisory_review_enabled")
        self.require_capability(
            principal,
            Capability.REVIEW_ADVISORY_RUN,
            project_name,
            resource_type="advisory_review",
            resource_id=task_id,
        )
        if self.workspace_manager is None:
            raise InvalidReviewTransition("Advisory review requires worktree mode")
        project = ProjectStore.from_name(self.projects_root, project_name)
        details = self.get_task(project_name, task_id)
        if not details.workspaces:
            raise InvalidReviewTransition("Task has no workspace to review")
        workspace = max(details.workspaces, key=lambda item: (item.attempt, item.created_at))
        validation, review = self._review_context(project, workspace)
        if not workspace.snapshot_commit or review.snapshot_commit != workspace.snapshot_commit:
            raise InvalidReviewTransition("Snapshot commit is required for advisory review")
        requested = reviewer_name or self.reviewer_registry.default_reviewer or "auto"
        known_reviewers = set(self.reviewer_registry.keys(enabled_only=False))
        if requested != "auto" and requested not in known_reviewers:
            raise InvalidReviewTransition("unknown_reviewer")
        requested_preferred = tuple(dict.fromkeys(preferred_reviewers))
        requested_excluded = tuple(dict.fromkeys(excluded_reviewers))
        if (set(requested_preferred) | set(requested_excluded)) - known_reviewers:
            raise ValueError("Unknown preferred or excluded reviewer")
        implementing_agent = (
            details.state.completed_by
            or details.state.agent
            or details.state.selected_agent
            or "unknown"
        )
        governance=self.policy_service.resolve(project_name).rules.review
        existing_suggestions, suggestion_issues = AdvisoryReviewStore(project).scan(task_id)
        if suggestion_issues:
            raise InvalidReviewTransition("advisory_review_history_corrupt")
        if not governance.second_opinion_allowed and any(
            item.workspace_id == workspace.workspace_id
            and item.snapshot_commit == workspace.snapshot_commit
            and item.status == AdvisoryReviewStatus.GENERATED
            for item in existing_suggestions
        ):
            raise InvalidReviewTransition("second_opinion_disabled_by_project_policy")
        requested_preferred=tuple(dict.fromkeys((*governance.reviewer_preference,*requested_preferred)))
        if governance.reviewer_allowlist:
            requested_excluded=tuple(dict.fromkeys((*requested_excluded,*(known_reviewers-set(governance.reviewer_allowlist)))))
        request = ReviewerSelectionRequest(
            task_id=task_id,
            project=project_name,
            workspace_id=workspace.workspace_id,
            snapshot_commit=workspace.snapshot_commit,
            implementing_agent=implementing_agent,
            requested_reviewer=requested,
            preferred_reviewers=requested_preferred,
            excluded_reviewers=requested_excluded,
        )
        policy_fingerprint = None
        try:
            policy = ReviewerRoutingPolicyLoader(
                project, self.reviewer_registry
            ).load()
            request = replace(
                request,
                preferred_reviewers=tuple(
                    dict.fromkeys((*policy.preferred_reviewers, *requested_preferred))
                ),
                excluded_reviewers=tuple(
                    dict.fromkeys((*policy.excluded_reviewers, *requested_excluded))
                ),
            )
            policy_fingerprint = policy.fingerprint
            selection = self.reviewer_router.route(
                request, policy_fingerprint=policy_fingerprint
            )
        except ReviewerRoutingPolicyError as error:
            selection = self.reviewer_router.failed(
                request, f"review_routing_policy_invalid: {error}"
            )
        ReviewerRoutingStore(project).create(selection)
        dispatcher = self._dispatcher(project)
        routing_event = (
            REVIEW_ROUTING_SELECTED if selection.succeeded else REVIEW_ROUTING_FAILED
        )
        dispatcher.emit(
            Event(
                routing_event,
                selection.created_at,
                project_name,
                task_id=task_id,
                agent=(
                    self.reviewer_registry.definition(selection.selected_reviewer).agent_key
                    if selection.succeeded else None
                ),
                event_id=selection.event_id,
                payload={
                    "selection_id": selection.selection_id,
                    "mode": selection.mode,
                    "selected_reviewer": selection.selected_reviewer,
                    "implementing_agent": implementing_agent,
                    "reason": selection.reason[:200],
                    "policy_fingerprint": selection.policy_fingerprint,
                    **self._principal_payload(principal, Capability.REVIEW_ADVISORY_RUN),
                },
            )
        )
        if not selection.succeeded and selection.mode == "explicit":
            raise InvalidReviewTransition(selection.reason)
        if not selection.succeeded:
            context = self._advisory_review_context(
                project, details, workspace, validation, self.max_diff_bytes
            )
            suggestion = ReviewSuggestion.failed(
                context,
                reviewer=requested,
                reviewer_version="selection-1",
                reason=selection.reason,
                reviewer_selection_id=selection.selection_id,
                reviewer_selection_mode=selection.mode,
                reviewer_selection_reason=selection.reason,
                reviewer_policy_fingerprint=selection.policy_fingerprint,
            )
            AdvisoryReviewStore(project).create(suggestion)
            dispatcher.emit(
                Event(
                    REVIEW_ADVISORY_FAILED,
                    suggestion.created_at,
                    project_name,
                    task_id=task_id,
                    event_id=suggestion.event_id,
                    payload={
                        "suggestion_id": suggestion.suggestion_id,
                        "selection_id": selection.selection_id,
                        "status": suggestion.status.value,
                        "reason": selection.reason[:200],
                        **self._principal_payload(
                            principal, Capability.REVIEW_ADVISORY_RUN
                        ),
                    },
                )
            )
            return suggestion
        definition = self.reviewer_registry.definition(selection.selected_reviewer)
        reviewer_label = definition.name
        reviewer_version = definition.version
        dispatcher.emit(
            Event(
                REVIEW_ADVISORY_STARTED,
                _utc_now(),
                project_name,
                task_id=task_id,
                agent=definition.agent_key,
                payload={
                    "workspace_id": workspace.workspace_id,
                    "snapshot_commit": workspace.snapshot_commit,
                    "reviewer": reviewer_label,
                    **self._principal_payload(principal, Capability.REVIEW_ADVISORY_RUN),
                },
            )
        )
        context = self._advisory_review_context(
            project, details, workspace, validation, definition.max_patch_bytes
        )
        try:
            probe = self.agent_registry.detect(definition.agent_key)
            if not probe.available or not probe.supported:
                raise AdvisoryReviewExecutionError("reviewer_agent_unavailable")
            reviewer_adapter = self.reviewer_registry.get(selection.selected_reviewer)
            suggestion = reviewer_adapter.review(context)
            if (
                suggestion.task_id != task_id
                or suggestion.project != project_name
                or suggestion.workspace_id != workspace.workspace_id
                or suggestion.snapshot_commit != workspace.snapshot_commit
                or suggestion.source_fingerprint != context.source_fingerprint
                or suggestion.status != AdvisoryReviewStatus.GENERATED
            ):
                raise AdvisoryReviewResultError("Reviewer returned mismatched evidence identity")
            event_name = REVIEW_ADVISORY_GENERATED
        except (
            ReviewerConfigError,
            AdvisoryReviewExecutionError,
            AdvisoryReviewResultError,
            OSError,
            ValueError,
        ) as error:
            suggestion = ReviewSuggestion.failed(
                context,
                reviewer=reviewer_label,
                reviewer_version=reviewer_version,
                reason=str(error),
                reviewer_selection_id=selection.selection_id,
                reviewer_selection_mode=selection.mode,
                reviewer_selection_reason=selection.reason,
                reviewer_policy_fingerprint=selection.policy_fingerprint,
            )
            event_name = REVIEW_ADVISORY_FAILED
        if suggestion.status == AdvisoryReviewStatus.GENERATED:
            suggestion = replace(
                suggestion,
                reviewer_context_version=selection.reviewer_context_version,
                reviewer_selection_id=selection.selection_id,
                reviewer_selection_mode=selection.mode,
                reviewer_selection_reason=selection.reason,
                reviewer_policy_fingerprint=selection.policy_fingerprint,
            )
        AdvisoryReviewStore(project).create(suggestion)
        dispatcher.emit(
            Event(
                event_name,
                suggestion.created_at,
                project_name,
                task_id=task_id,
                agent=definition.agent_key,
                event_id=suggestion.event_id,
                payload={
                    "suggestion_id": suggestion.suggestion_id,
                    "selection_id": selection.selection_id,
                    "workspace_id": suggestion.workspace_id,
                    "snapshot_commit": suggestion.snapshot_commit,
                    "reviewer": suggestion.reviewer,
                    "verdict": suggestion.verdict.value,
                    "finding_count": len(suggestion.findings),
                    "status": suggestion.status.value,
                    "reason": (suggestion.failure_reason or suggestion.summary)[:200],
                    **self._principal_payload(principal, Capability.REVIEW_ADVISORY_RUN),
                },
            )
        )
        return suggestion

    def _require_workspace_manager(self) -> TaskWorkspaceManager:
        if self.workspace_manager is None:
            raise InvalidReviewTransition("Review requires worktree mode")
        return self.workspace_manager

    def _advisory_review_context(
        self, project, details, workspace, validation, max_patch_bytes
    ) -> AdvisoryReviewContext:
        diff = self._require_workspace_manager().inspect_snapshot_diff(
            project, workspace, max_patch_bytes
        )
        conventions = project.read_conventions()[:16000]
        task_text = TaskStore(project).get_task(workspace.task_id).task_path.read_text(
            encoding="utf-8"
        )
        task_fingerprint = TaskStore(project).source_fingerprint(workspace.task_id)
        fingerprint = review_context_fingerprint(
            snapshot_commit=workspace.snapshot_commit,
            base_revision=workspace.base_revision,
            validation_id=validation.validation_id,
            task_fingerprint=task_fingerprint,
            conventions=conventions,
        )
        checks = [
            {
                "name": item.name,
                "status": item.status,
                "required": item.required,
                "message": item.message[:500],
            }
            for item in validation.checks
        ]
        return AdvisoryReviewContext(
            task_id=workspace.task_id,
            project=project.project_name,
            workspace_id=workspace.workspace_id,
            snapshot_commit=workspace.snapshot_commit,
            base_revision=workspace.base_revision,
            implementing_agent=details.state.agent or details.state.selected_agent or "unknown",
            task_description=task_text,
            patch=diff.patch,
            changed_files=tuple(diff.changed_files),
            validation={
                "validation_id": validation.validation_id,
                "status": validation.status.value,
                "summary": validation.summary[:1000],
                "checks": checks,
                "patch_truncated": diff.truncated,
            },
            conventions=conventions,
            source_fingerprint=fingerprint,
        )

    def review_task(
        self,
        project_name: str,
        task_id: str,
        decision: str,
        *,
        principal: Principal,
        reason: Optional[str] = None,
        advisory_suggestion_id: Optional[str] = None,
    ) -> ReviewRecord:
        project = ProjectStore.from_name(self.projects_root, project_name)
        normalized = decision.strip().lower()
        mapping = {
            "accepted": (ReviewStatus.ACCEPTED, REVIEW_ACCEPTED),
            "rework_requested": (
                ReviewStatus.REWORK_REQUESTED,
                REVIEW_REWORK_REQUESTED,
            ),
            "rejected": (ReviewStatus.REJECTED, REVIEW_REJECTED),
        }
        if normalized not in mapping:
            raise ValueError(f"Unknown review decision: {decision}")
        status, event_name = mapping[normalized]
        capability = {
            ReviewStatus.ACCEPTED: Capability.REVIEW_DECIDE,
            ReviewStatus.REWORK_REQUESTED: Capability.REVIEW_REWORK,
            ReviewStatus.REJECTED: Capability.REVIEW_REJECT,
        }[status]
        self.require_capability(
            principal,
            capability,
            project_name,
            resource_type="task_review",
            resource_id=task_id,
        )
        details = self.get_task(project_name, task_id)
        if not details.workspaces:
            raise InvalidReviewTransition("Task has no workspace to review")
        workspace = max(
            details.workspaces,
            key=lambda item: (item.attempt, item.created_at),
        )
        validation, review = self._review_context(project, workspace)
        if advisory_suggestion_id:
            try:
                advisory = AdvisoryReviewStore(project).get(
                    task_id, advisory_suggestion_id
                )
            except (OSError, ValueError, TypeError) as error:
                raise InvalidReviewTransition(
                    "advisory_review_unavailable"
                ) from error
            current_context = self._advisory_review_context(
                project, details, workspace, validation, max(self.max_diff_bytes, 1)
            )
            if (
                advisory.status != AdvisoryReviewStatus.GENERATED
                or advisory.workspace_id != workspace.workspace_id
                or advisory.snapshot_commit != workspace.snapshot_commit
                or advisory.source_fingerprint != current_context.source_fingerprint
            ):
                raise InvalidReviewTransition("advisory_review_stale")
        clean_reason = (reason or "").strip()
        if len(clean_reason) > 2000:
            raise ValueError("Review reason exceeds 2000 characters")
        if status in {ReviewStatus.REWORK_REQUESTED, ReviewStatus.REJECTED} and not clean_reason:
            raise ValueError("Review reason is required")
        if status == ReviewStatus.ACCEPTED:
            manager = self._require_workspace_manager()
            governance=self.policy_service.resolve(project_name)
            if governance.rules.review.advisory_review_required and not advisory_suggestion_id:
                raise InvalidReviewTransition("advisory_review_required_by_project_policy")
            if not validation.allows_progression:
                raise InvalidReviewTransition("Validation has not passed")
            required_steps=set(governance.rules.validation.required_validation_steps)
            passed_steps={item.name for item in validation.checks if item.status=="passed"}
            if not required_steps<=passed_steps:
                raise InvalidReviewTransition("required_validation_step_missing_by_project_policy")
            if len(workspace.changed_files)>governance.rules.validation.max_changed_files:
                raise InvalidReviewTransition("changed_file_limit_exceeded_by_project_policy")
            if not workspace.snapshot_commit or review.snapshot_commit != workspace.snapshot_commit:
                raise InvalidReviewTransition("Snapshot commit is required before acceptance")
            bounded_diff = manager.inspect_snapshot_diff(
                project, workspace, governance.rules.validation.max_diff_bytes
            )
            if bounded_diff.truncated:
                raise InvalidReviewTransition("diff_byte_limit_exceeded_by_project_policy")
            if governance.rules.validation.require_clean_diff and not manager.workspace_is_clean(project, workspace):
                raise InvalidReviewTransition("clean_diff_required_by_project_policy")
            current = manager.fingerprint_workspace(project, workspace)
            if current != validation.workspace_fingerprint:
                raise InvalidReviewTransition("validation_stale")
        event_id = review.event_id or f"event_{uuid.uuid4().hex}"
        decided = ReviewRecord(
            **{
                **review.to_dict(),
                "status": status,
                "reviewer_type": principal.principal_type.value,
                "reviewer": principal.principal_id,
                "started_at": review.started_at or _utc_now(),
                "completed_at": _utc_now(),
                "decision": normalized,
                "reason": clean_reason or None,
                "snapshot_commit": workspace.snapshot_commit,
                "event_id": event_id,
                "advisory_suggestion_id": advisory_suggestion_id,
            }
        )
        decided = ReviewStore(project).decide(decided, status)
        event_id = decided.event_id
        if not event_id:  # terminal records created by this version always have one
            raise InvalidReviewTransition("Review terminal event identity is missing")
        outbox = OutboxStore(project).create(
            OutboxRecord(
                schema_version=1,
                event_id=event_id,
                event_name=event_name,
                scope="project",
                project=project.project_name,
                task_id=task_id,
                run_id=review.review_id,
                agent=principal.principal_id,
                created_at=decided.completed_at or _utc_now(),
                payload={
                    "review_id": review.review_id,
                    "workspace_id": workspace.workspace_id,
                    "decision": normalized,
                    "reviewer": principal.principal_id,
                    "reason": clean_reason[:500] or None,
                    "snapshot_commit": workspace.snapshot_commit,
                    "advisory_suggestion_id": advisory_suggestion_id,
                    **self._principal_payload(principal, capability),
                },
            )
        )
        EventOutboxReconciler(
            TaskStore(project), self._dispatcher(project), retry_seconds=0
        ).deliver(outbox.event_id)
        if status == ReviewStatus.REWORK_REQUESTED:
            TaskStore(project).requeue_for_review(task_id, clean_reason)
        if details.state.plan_version_id:
            self.plan_service.reconcile_version(
                project_name, details.state.goal_id, details.state.plan_version_id
            )
        return decided

    def create_publish_proposal(
        self,
        project_name: str,
        task_id: str,
        target_branch: Optional[str] = None,
        *,
        principal: Principal,
    ):
        self.policy_service.require(project_name,"publish.task_publish_enabled")
        return self._publishing().create_publish_proposal(
            project_name, task_id, target_branch, principal=principal
        )

    def run_publish_preflight(
        self,
        project_name: str,
        task_id: str,
        publish_id: str,
        *,
        principal: Principal,
    ):
        return self._publishing().run_preflight(
            project_name, task_id, publish_id, principal=principal
        )

    def authorize_publish(
        self,
        project_name: str,
        task_id: str,
        publish_id: str,
        *,
        principal: Principal,
    ):
        return self._publishing().authorize_publish(
            project_name, task_id, publish_id, principal=principal
        )

    def publish(
        self,
        project_name: str,
        task_id: str,
        publish_id: str,
        *,
        principal: Principal,
    ):
        return self._publishing().publish(
            project_name, task_id, publish_id, principal=principal
        )

    def cancel_publish(
        self,
        project_name: str,
        task_id: str,
        publish_id: str,
        *,
        principal: Principal,
    ):
        return self._publishing().cancel(
            project_name, task_id, publish_id, principal=principal
        )

    def reconcile_publishes(
        self, project_name: str, task_id: Optional[str] = None
    ):
        return self._publishing().reconcile(project_name, task_id)

    def discover_cleanup_candidates(
        self, project_name: str, *, principal: Principal
    ):
        return self._cleanup().discover_candidates(
            project_name, principal=principal
        )

    def list_cleanup_plans(self, project_name: str, *, principal: Principal):
        return self._cleanup().list_plans(project_name, principal=principal)

    def create_cleanup_plan(
        self,
        project_name: str,
        *,
        principal: Principal,
        candidate_ids: Optional[Iterable[str]] = None,
    ):
        return self._cleanup().create_plan(
            project_name, principal=principal, candidate_ids=candidate_ids
        )

    def execute_cleanup_plan(
        self, project_name: str, plan_id: str, *, principal: Principal
    ):
        return self._cleanup().execute_plan(
            project_name, plan_id, principal=principal
        )

    def _cleanup(self) -> CleanupService:
        if self.cleanup_service is None:
            raise ValueError("Cleanup service is unavailable")
        return self.cleanup_service

    def _publishing(self) -> PublishService:
        if self.publish_service is None:
            raise ValueError("Publish service is unavailable")
        return self.publish_service

    def _review_context(self, project: ProjectStore, workspace: WorkspaceState):
        if not workspace.validation_id or not workspace.review_id:
            raise InvalidReviewTransition("Workspace has not been validated/reviewed")
        validation = ValidationStore(project).get(
            workspace.task_id, workspace.validation_id
        )
        review = ReviewStore(project).get(workspace.task_id, workspace.review_id)
        return validation, review

    def retry_task(
        self,
        project_name: str,
        task_id: str,
        *,
        principal: Optional[Principal] = None,
    ):
        if principal is not None:
            self.require_capability(
                principal, Capability.TASK_RETRY, project_name,
                resource_type="task", resource_id=task_id,
            )
        project = ProjectStore.from_name(self.projects_root, project_name)
        tasks = TaskStore(project)
        state = tasks.get_task(task_id).state
        record = (
            self.plan_service.requeue_linked_task(
                project_name, task_id, operation="retry"
            )
            if state.plan_version_id is not None and state.task_category=="primary_task"
            else tasks.manual_retry(task_id)
        )
        self._dispatcher(project).emit(
            Event(
                TASK_RETRIED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=record.state.requested_agent or record.state.agent,
                payload={
                    "retry_count": record.state.retry_count,
                    "manual": True,
                    **(
                        self._principal_payload(principal, Capability.TASK_RETRY)
                        if principal is not None
                        else {}
                    ),
                },
            )
        )
        return record

    def amend_task_requirements(
        self,
        project_name: str,
        task_id: str,
        *,
        principal: Principal,
        required_capabilities: Iterable[str | AgentTaskCapability] = (),
        preferred_capabilities: Iterable[str | AgentTaskCapability] = (),
        excluded_agents: Iterable[str] = (),
        task_description: Optional[str] = None,
    ):
        self.require_capability(
            principal,
            Capability.TASK_SUBMIT,
            project_name,
            resource_type="task_requirements",
            resource_id=task_id,
        )
        required = parse_agent_capabilities(
            required_capabilities,
            field_name="required_capabilities",
            allow_empty=True,
        )
        preferred = parse_agent_capabilities(
            preferred_capabilities,
            field_name="preferred_capabilities",
            allow_empty=True,
        )
        excluded = self._validated_task_agents(excluded_agents)
        project = ProjectStore.from_name(self.projects_root, project_name)
        record = TaskStore(project).amend_requirements(
            task_id,
            required_capabilities=(item.value for item in required),
            preferred_capabilities=(item.value for item in preferred),
            excluded_agents=excluded,
            task_description=task_description,
        )
        self._dispatcher(project).emit(
            Event(
                TASK_REQUIREMENTS_AMENDED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=record.state.requested_agent,
                payload={
                    "required_capabilities": list(record.state.required_capabilities),
                    "preferred_capabilities": list(record.state.preferred_capabilities),
                    "excluded_agents": list(record.state.excluded_agents),
                    **self._principal_payload(principal, Capability.TASK_SUBMIT),
                },
            )
        )
        return record

    def analyze_task_requirements(
        self,
        project_name: str,
        task_id: str,
        *,
        principal: Principal,
        analyzer_name: Optional[str] = None,
    ) -> RequirementSuggestion:
        self.require_capability(
            principal,
            Capability.REQUIREMENTS_ANALYZE,
            project_name,
            resource_type="requirement_analysis",
            resource_id=task_id,
        )
        project = ProjectStore.from_name(self.projects_root, project_name)
        tasks = TaskStore(project)
        task = tasks.get_task(task_id)
        if task.state.status != TaskStatus.QUEUED or task.state.started_at is not None:
            raise InvalidTaskTransition(
                "Requirements can only be analyzed before the first claim"
            )
        task_text = task.task_path.read_text(encoding="utf-8")
        fingerprint = task_source_fingerprint(task_text, task.state)
        policy = ProjectRoutingPolicyLoader(project, self.agent_registry).load().to_dict()
        context = AnalyzerContext(
            task_id=task_id,
            project=project_name,
            task_text=task_text,
            project_policy=policy,
            known_capabilities=tuple(AgentTaskCapability),
            source_task_fingerprint=fingerprint,
        )
        analyzer_label = analyzer_name or self.analyzer_registry.default_analyzer or "unconfigured"
        analyzer_version = "unknown"
        try:
            analyzer = self.analyzer_registry.get(analyzer_name)
            analyzer_label = analyzer.name
            analyzer_version = analyzer.version
            suggestion = analyzer.analyze(context)
            if (
                suggestion.task_id != task_id
                or suggestion.project != project_name
                or suggestion.source_task_fingerprint != fingerprint
                or suggestion.status != SuggestionStatus.GENERATED
                or not suggestion.event_id
            ):
                raise AnalyzerResultError("Analyzer returned mismatched suggestion identity")
            event_id = suggestion.event_id
            event_name = REQUIREMENT_SUGGESTION_GENERATED
        except (
            AnalyzerConfigError,
            AnalyzerExecutionError,
            AnalyzerResultError,
            OSError,
            ValueError,
        ) as error:
            event_id = f"event_{uuid.uuid4().hex}"
            suggestion = replace(
                RequirementSuggestion.failed(
                    context,
                    analyzer=analyzer_label,
                    analyzer_version=analyzer_version,
                    reason=str(error),
                ),
                event_id=event_id,
            )
            event_name = REQUIREMENT_SUGGESTION_FAILED
        SuggestionStore(project).create(suggestion)
        self._dispatcher(project).emit(
            Event(
                event_name,
                suggestion.created_at,
                project_name,
                task_id=task_id,
                event_id=event_id,
                payload={
                    "suggestion_id": suggestion.suggestion_id,
                    "analyzer": suggestion.analyzer,
                    "status": suggestion.status.value,
                    "source_task_fingerprint": suggestion.source_task_fingerprint,
                    "reason": (suggestion.failure_reason or suggestion.reason)[:200],
                    **self._principal_payload(
                        principal, Capability.REQUIREMENTS_ANALYZE
                    ),
                },
            )
        )
        return suggestion

    def decide_requirement_suggestion(
        self,
        project_name: str,
        task_id: str,
        suggestion_id: str,
        decision: str,
        *,
        principal: Principal,
        required_capabilities: Optional[
            Iterable[str | AgentTaskCapability]
        ] = None,
        preferred_capabilities: Optional[
            Iterable[str | AgentTaskCapability]
        ] = None,
        reason: str = "",
    ) -> RequirementSuggestionDecision:
        self.require_capability(
            principal,
            Capability.REQUIREMENTS_DECIDE,
            project_name,
            resource_type="requirement_suggestion",
            resource_id=suggestion_id,
        )
        try:
            status = SuggestionStatus(decision)
        except ValueError as error:
            raise ValueError(f"Invalid suggestion decision: {decision}") from error
        if status not in {
            SuggestionStatus.ACCEPTED,
            SuggestionStatus.MODIFIED,
            SuggestionStatus.REJECTED,
        }:
            raise ValueError(f"Invalid suggestion decision: {decision}")
        project = ProjectStore.from_name(self.projects_root, project_name)
        store = SuggestionStore(project)
        suggestion = store.get(task_id, suggestion_id)
        if suggestion.status != SuggestionStatus.GENERATED:
            raise InvalidTaskTransition("Only generated suggestions can be decided")
        _, decisions, issues = store.scan(task_id)
        self.record_storage_issues(issues)
        if any(item.suggestion_id == suggestion_id for item in decisions):
            raise InvalidTaskTransition("Requirement suggestion is already decided")
        if status == SuggestionStatus.ACCEPTED:
            if required_capabilities is not None or preferred_capabilities is not None:
                raise ValueError("Accepted decision uses the exact suggestion values")
            required = suggestion.suggested_required_capabilities
            preferred = suggestion.suggested_preferred_capabilities
        elif status == SuggestionStatus.MODIFIED:
            required = parse_agent_capabilities(
                required_capabilities if required_capabilities is not None else (),
                field_name="required_capabilities",
                allow_empty=True,
            )
            preferred = parse_agent_capabilities(
                preferred_capabilities if preferred_capabilities is not None else (),
                field_name="preferred_capabilities",
                allow_empty=True,
            )
        else:
            required, preferred = (), ()
        if set(required).intersection(preferred):
            raise ValueError("A capability cannot be both required and preferred")
        if len(reason) > 2000:
            raise ValueError("Suggestion decision reason exceeds 2000 characters")
        event_id = f"event_{uuid.uuid4().hex}"
        record = RequirementSuggestionDecision(
            schema_version=1,
            decision_id=f"decision_{uuid.uuid4().hex}",
            suggestion_id=suggestion_id,
            task_id=task_id,
            project=project_name,
            status=status,
            required_capabilities=required,
            preferred_capabilities=preferred,
            decided_by=principal.principal_id,
            decided_at=_utc_now(),
            reason=reason.strip(),
            event_id=event_id,
        )
        TaskStore(project).commit_suggestion_decision(
            task_id,
            expected_fingerprint=suggestion.source_task_fingerprint,
            decision=record,
            suggestion_store=store,
        )
        event_name = {
            SuggestionStatus.ACCEPTED: REQUIREMENT_SUGGESTION_ACCEPTED,
            SuggestionStatus.MODIFIED: REQUIREMENT_SUGGESTION_MODIFIED,
            SuggestionStatus.REJECTED: REQUIREMENT_SUGGESTION_REJECTED,
        }[status]
        self._dispatcher(project).emit(
            Event(
                event_name,
                record.decided_at,
                project_name,
                task_id=task_id,
                event_id=event_id,
                payload={
                    "suggestion_id": suggestion_id,
                    "decision_id": record.decision_id,
                    "status": status.value,
                    "required_capabilities": [item.value for item in required],
                    "preferred_capabilities": [item.value for item in preferred],
                    **self._principal_payload(
                        principal, Capability.REQUIREMENTS_DECIDE
                    ),
                },
            )
        )
        return record

    def preview_requirement_suggestion(
        self,
        project_name: str,
        task_id: str,
        suggestion_id: str,
        *,
        principal: Principal,
    ) -> dict:
        self.require_capability(
            principal,
            Capability.TASK_READ,
            project_name,
            resource_type="requirement_suggestion_preview",
            resource_id=suggestion_id,
        )
        project = ProjectStore.from_name(self.projects_root, project_name)
        task = TaskStore(project).get_task(task_id)
        suggestion = SuggestionStore(project).get(task_id, suggestion_id)
        current = task_source_fingerprint(
            task.task_path.read_text(encoding="utf-8"), task.state
        )
        if suggestion.status != SuggestionStatus.GENERATED or current != suggestion.source_task_fingerprint:
            raise InvalidTaskTransition("Requirement suggestion is stale or unavailable")
        return self.preview_routing(
            project_name,
            principal=principal,
            requested_agent=task.state.requested_agent or "auto",
            required_capabilities=suggestion.suggested_required_capabilities,
            preferred_capabilities=suggestion.suggested_preferred_capabilities,
            excluded_agents=task.state.excluded_agents,
        )

    def cancel_task(
        self,
        project_name: str,
        task_id: str,
        *,
        principal: Optional[Principal] = None,
    ):
        if principal is not None:
            self.require_capability(
                principal, Capability.TASK_CANCEL, project_name,
                resource_type="task", resource_id=task_id,
            )
        project = ProjectStore.from_name(self.projects_root, project_name)
        record, changed = TaskStore(project).request_cancel(task_id)
        if changed:
            self._dispatcher(project).emit(
                Event(
                    TASK_CANCEL_REQUESTED,
                    _utc_now(),
                    project.project_name,
                    task_id=task_id,
                    agent=record.state.agent,
                    payload={
                        "run_id": record.state.active_run_id,
                        **(
                            self._principal_payload(
                                principal, Capability.TASK_CANCEL
                            )
                            if principal is not None
                            else {}
                        ),
                    },
                )
            )
        return record

    def complete_cancel(self, project_name: str, task_id: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        tasks = TaskStore(project)
        before = tasks.get_task(task_id).state
        run_id = before.active_run_id
        record = tasks.complete_cancel(task_id)
        if run_id:
            terminal = tasks.ensure_terminal_outbox(task_id, run_id)
            if terminal is not None:
                EventOutboxReconciler(
                    tasks,
                    self._dispatcher(project),
                    retry_seconds=0,
                ).deliver(terminal.event_id)
        elif before.status != TaskStatus.CANCELLED:
            event = Event(
                TASK_CANCELLED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=record.state.agent,
                payload={"recovered": True, "run_id": run_id},
            )
            self._dispatcher(project).emit(event)
        return record

    def reconcile_events(
        self,
        project_name: Optional[str] = None,
        *,
        limit: int = 50,
        force: bool = False,
    ):
        projects = [project_name] if project_name else self.list_projects()
        summaries = []
        remaining = max(0, limit)
        for name in projects:
            if remaining <= 0:
                break
            project = ProjectStore.from_name(self.projects_root, name)
            tasks = TaskStore(project)
            try:
                self.reconcile_requirement_routing_links(name)
                if self.publish_service is not None:
                    self.publish_service.reconcile(name)
                if self.cleanup_service is not None:
                    self.cleanup_service.reconcile(name)
                if self.plan_publish_service is not None:
                    self.plan_publish_service.reconcile(name)
                result = EventOutboxReconciler(
                    tasks,
                    self._dispatcher(project),
                    retry_seconds=self.event_outbox_retry_seconds,
                ).reconcile(limit=remaining, force=force)
                self.record_storage_issues(result.issues)
                summaries.append((name, result))
                remaining -= result.attempted
            except Exception as error:
                LOGGER.exception("Event reconciliation failed for %s", name)
                self.runtime.record_issue(
                    project=name,
                    path=project.runtime_reference(project.outbox_dir),
                    record_type="event_delivery",
                    error=str(error),
                )
        return summaries

    def reconcile_requirement_routing_links(self, project_name: str) -> list[dict]:
        project = ProjectStore.from_name(self.projects_root, project_name)
        tasks = TaskStore(project)
        reconciled = []
        records, task_issues = tasks.scan_tasks()
        self.record_storage_issues(task_issues)
        for task in records:
            state = task.state
            if state.status != TaskStatus.RUNNING or state.active_run_id is not None:
                continue
            expected_attempt = state.attempt + 1
            resolutions, resolution_issues = RequirementStore(project).scan(state.id)
            routings, routing_issues = RoutingStore(project).scan(state.id)
            self.record_storage_issues(resolution_issues)
            self.record_storage_issues(routing_issues)
            resolution_id = state.requirement_resolution_id
            if resolution_id is None:
                candidates = [
                    item for item in resolutions if item.outer_attempt == expected_attempt
                ]
                if len(candidates) == 1:
                    resolution_id = candidates[0].resolution_id
                elif len(candidates) > 1:
                    self._record_link_issue(
                        project,
                        state.id,
                        "requirement_link_ambiguous",
                    )
                    continue
            routing_id = state.routing_decision_id
            selected_agent = None
            routing_mode = None
            if routing_id is None and resolution_id:
                candidates = [
                    item
                    for item in routings
                    if item.attempt == expected_attempt
                    and item.requirement_resolution_id == resolution_id
                    and item.selected_agent is not None
                ]
                if len(candidates) == 1:
                    routing_id = candidates[0].routing_id
                    selected_agent = candidates[0].selected_agent
                    routing_mode = candidates[0].mode
                elif len(candidates) > 1:
                    if resolution_id != state.requirement_resolution_id:
                        tasks.reconcile_decision_links(
                            state.id, resolution_id=resolution_id
                        )
                    self._record_link_issue(
                        project,
                        state.id,
                        "routing_link_ambiguous",
                    )
                    continue
                else:
                    failed = [
                        item
                        for item in routings
                        if item.attempt == expected_attempt
                        and item.requirement_resolution_id == resolution_id
                    ]
                    if failed:
                        if resolution_id != state.requirement_resolution_id:
                            tasks.reconcile_decision_links(
                                state.id, resolution_id=resolution_id
                            )
                        self._record_link_issue(
                            project,
                            state.id,
                            "routing_link_unresolved",
                        )
                        continue
            if (
                resolution_id != state.requirement_resolution_id
                or routing_id != state.routing_decision_id
            ):
                tasks.reconcile_decision_links(
                    state.id,
                    resolution_id=resolution_id,
                    routing_decision_id=routing_id,
                    selected_agent=selected_agent,
                    routing_mode=routing_mode,
                )
                reconciled.append(
                    {
                        "task_id": state.id,
                        "requirement_resolution_id": resolution_id,
                        "routing_decision_id": routing_id,
                    }
                )
        return reconciled

    def _record_link_issue(self, project, task_id: str, reason: str) -> None:
        self.runtime.record_issue(
            project=project.project_name,
            path=project.runtime_reference(project.tasks_dir / task_id),
            record_type="decision_link",
            error=reason,
        )

    def _validated_task_agents(self, values: Iterable[str]) -> tuple[str, ...]:
        selected = tuple(values)
        if len(selected) != len(set(selected)):
            raise ValueError("excluded_agents contains duplicates")
        if "auto" in selected:
            raise ValueError("excluded_agents cannot contain auto")
        unknown = set(selected) - set(self.agent_registry.keys(enabled_only=False))
        if unknown:
            raise ValueError("Unknown excluded agents: " + ", ".join(sorted(unknown)))
        return selected

    def resume_task(
        self,
        project_name: str,
        task_id: str,
        *,
        principal: Optional[Principal] = None,
    ):
        if principal is not None:
            self.require_capability(
                principal, Capability.TASK_RESUME, project_name,
                resource_type="task", resource_id=task_id,
            )
        project = ProjectStore.from_name(self.projects_root, project_name)
        tasks = TaskStore(project)
        state = tasks.get_task(task_id).state
        record = (
            self.plan_service.requeue_linked_task(
                project_name, task_id, operation="resume"
            )
            if state.plan_version_id is not None and state.task_category=="primary_task"
            else tasks.resume(task_id)
        )
        self._dispatcher(project).emit(
            Event(
                TASK_RESUMED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=record.state.requested_agent or record.state.agent,
                payload={
                    "attempt": record.state.attempt,
                    **(
                        self._principal_payload(principal, Capability.TASK_RESUME)
                        if principal is not None
                        else {}
                    ),
                },
            )
        )
        return record

    def schedule_automatic_retry(
        self,
        project_name: str,
        task_id: str,
        error_type: Optional[str],
    ) -> bool:
        if error_type not in RETRYABLE_ERROR_TYPES or self.max_retries <= 0:
            return False
        project = ProjectStore.from_name(self.projects_root, project_name)
        tasks = TaskStore(project)
        state=tasks.get_task(task_id).state
        if state.plan_version_id and state.task_category=="primary_task":
            try:
                self.plan_service.assert_task_requeue_eligible(project_name,state)
            except (OSError,ValueError,KeyError,TypeError):
                return False
        try:
            record = tasks.schedule_retry(
                task_id,
                max_retries=self.max_retries,
                delay_seconds=self.retry_delay_seconds,
                error_type=error_type,
            )
        except (ValueError,):
            return False
        self._dispatcher(project).emit(
            Event(
                TASK_RETRY_SCHEDULED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=record.state.requested_agent or record.state.agent,
                payload={
                    "retry_count": record.state.retry_count,
                    "max_retries": record.state.max_retries,
                    "next_retry_at": record.state.next_retry_at,
                    "error_type": error_type,
                },
            )
        )
        return True

    def activate_retry(self, project_name: str, task_id: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        tasks=TaskStore(project); state=tasks.get_task(task_id).state
        if state.plan_version_id and state.task_category=="primary_task":
            try:
                self.plan_service.assert_task_requeue_eligible(project_name,state)
            except (OSError,ValueError,KeyError,TypeError) as error:
                return tasks.mark_dependency_blocked(
                    task_id,(str(error) or "plan_task_retry_admission_uncertain")[:1000],
                )
        record = tasks.activate_retry(task_id)
        self._dispatcher(project).emit(
            Event(
                TASK_RETRIED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=record.state.requested_agent or record.state.agent,
                payload={"retry_count": record.state.retry_count, "manual": False},
            )
        )
        return record

    def recover_orphan(self, project_name: str, task_id: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        tasks = TaskStore(project)
        before = tasks.get_task(task_id).state
        dispatcher = self._dispatcher(project)
        dispatcher.emit(
            Event(
                TASK_ORPHANED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=before.agent,
                payload={"run_id": before.active_run_id},
            )
        )
        record = tasks.recover_orphan(
            task_id,
            policy=self.orphan_policy,
            max_retries=self.max_retries,
            retry_delay_seconds=self.retry_delay_seconds,
        )
        dispatcher.emit(
            Event(
                TASK_RECOVERED,
                _utc_now(),
                project.project_name,
                task_id=task_id,
                agent=record.state.agent,
                payload={
                    "resolution": record.state.status.value,
                    "orphan_policy": self.orphan_policy,
                    "retry_count": record.state.retry_count,
                },
            )
        )
        return record

    @staticmethod
    def _principal_payload(
        principal: Principal, capability: Capability
    ) -> dict:
        return {
            "principal_id": principal.principal_id,
            "principal_type": principal.principal_type.value,
            "principal_source": principal.source.value,
            "capability": capability.value,
        }

    def _coordination_snapshot_ignored(self, vcs: VCSAdapter, state_dir: Path) -> bool:
        """Whether the VCS ignores the state directory; cached, warned once."""
        key = Path(state_dir).resolve()
        if key not in self._snapshot_ignored:
            self._snapshot_ignored[key] = bool(vcs.ignores_paths((key,)))
        ignored = self._snapshot_ignored[key]
        if ignored and not self._snapshot_ignored_warned:
            self._snapshot_ignored_warned = True
            LOGGER.warning(
                "Coordination snapshots disabled: %s is ignored by the Git repository at %s, "
                "so its state could never be committed. Keep projects_root outside the "
                "Virtuoso repository (see ANALYSIS.md N-5).",
                key,
                getattr(vcs, "repository_root", "?"),
            )
        return ignored

    def check_coordination_snapshots(self) -> None:
        """Startup check: warn once when coordination state cannot be snapshotted."""
        state_root = Path(self.projects_root) / ".virtuoso" / "projects"
        if self.vcs is not None and self.vcs.contains_paths((state_root,)):
            self._coordination_snapshot_ignored(self.vcs, state_root)

    def _dispatcher(self, project: ProjectStore) -> EventDispatcher:
        audit = AuditLogger(project.log_path, project.project_name)

        def record_handler_failure(event: Event, handler: str, error: BaseException) -> None:
            # The audit handler itself failing is already tracked by the outbox.
            if handler == "audit-jsonl" or event.name == EVENT_HANDLER_FAILED:
                return
            audit(
                Event(
                    EVENT_HANDLER_FAILED,
                    _utc_now(),
                    project.project_name,
                    task_id=event.task_id,
                    agent=event.agent,
                    payload={
                        "handler": handler,
                        "failed_event": event.name,
                        "failed_event_id": event.event_id,
                        "error": str(error)[:1000],
                    },
                )
            )

        dispatcher = EventDispatcher(on_handler_failure=record_handler_failure)
        audit.subscribe(dispatcher, ALL_EVENTS)
        self.script_registry.subscribe_all(
            dispatcher,
            self.script_runner,
            project_path=project.project_path,
            repository_path=self.repository_root,
        )
        vcs = self.vcs
        if (
            vcs is not None
            and vcs.contains_paths((project.state_dir,))
            and not self._coordination_snapshot_ignored(vcs, project.state_dir)
        ):
            def snapshot(event: Event):
                result = vcs.commit(
                    f"ai({event.agent}): {event.task_id} coordination snapshot",
                    project.coordination_snapshot_paths(),
                )
                if not result.success:
                    raise RuntimeError(result.stderr or result.error_type or "VCS failed")
                return result

            dispatcher.subscribe(
                HANDOFF_CREATED,
                snapshot,
                critical=False,
                name="vcs:coordination-snapshot",
            )
        return dispatcher


def _own_changed_files(workspace) -> list:
    """Changes made by this attempt itself (excludes a carried continuation snapshot)."""
    if getattr(workspace, "carried_snapshot", None) is not None:
        return list(workspace.delta_changed_files or [])
    return list(workspace.changed_files)
