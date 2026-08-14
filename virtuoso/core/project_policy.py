"""Typed, versioned and fail-closed project governance policy."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Optional, Tuple

from virtuoso.core.artifacts import ArtifactType
from virtuoso.core.authorization import PrincipalType


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class PolicyValidationError(ValueError):
    pass


class PolicyDenied(PermissionError):
    def __init__(self, decision: "PolicyDecision") -> None:
        super().__init__(decision.reason)
        self.decision = decision


class WorkflowProfile(str, Enum):
    PROTOTYPE = "prototype"
    STANDARD = "standard"
    STRICT = "strict"


class ProjectPolicyStatus(str, Enum):
    DRAFT = "draft"
    EFFECTIVE = "effective"
    SUPERSEDED = "superseded"


class PolicyImpact(str, Enum):
    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass(frozen=True)
class HardSafetyInvariants:
    agent_human_review_forbidden: bool = True
    agent_publish_forbidden: bool = True
    agent_remote_push_forbidden: bool = True
    agent_pr_create_forbidden: bool = True
    remote_merge_forbidden: bool = True
    force_push_forbidden: bool = True
    direct_target_push_forbidden: bool = True
    automatic_plan_approval_forbidden: bool = True
    automatic_artifact_acceptance_forbidden: bool = True
    running_context_mutation_forbidden: bool = True
    accepted_history_immutable: bool = True
    max_delegation_depth: int = 1
    context_redaction_required: bool = True


HARD_SAFETY_INVARIANTS = HardSafetyInvariants()


@dataclass(frozen=True)
class PlanningPolicy:
    max_plan_nodes: int = 100
    allow_replanning: bool = True
    require_plan_approval: bool = True
    allow_parallel_nodes: bool = True


@dataclass(frozen=True)
class ExecutionPolicy:
    max_task_attempts: int = 10
    max_parallel_tasks: int = 8
    execution_timeout_ceiling: int = 3600
    allowed_agent_keys: Tuple[str, ...] = ()
    denied_agent_keys: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ValidationPolicy:
    required_validation_steps: Tuple[str, ...] = ()
    require_clean_diff: bool = False
    max_changed_files: int = 1000
    max_diff_bytes: int = 2 * 1024 * 1024


@dataclass(frozen=True)
class ReviewPolicy:
    human_review_required: bool = True
    advisory_review_enabled: bool = True
    advisory_review_required: bool = False
    second_opinion_allowed: bool = True
    reviewer_allowlist: Tuple[str, ...] = ()
    reviewer_preference: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ArtifactPolicy:
    artifacts_enabled: bool = True
    max_artifacts_per_task: int = 20
    allowed_artifact_types: Tuple[str, ...] = tuple(item.value for item in ArtifactType)
    artifact_acceptance_required: bool = True


@dataclass(frozen=True)
class DelegationPolicy:
    delegation_enabled: bool = True
    max_delegations_per_task: int = 3
    max_delegated_tasks_per_plan: int = 10
    max_depth: int = 1
    allowed_roles: Tuple[str, ...] = (
        "generalist", "architect", "implementer", "tester", "researcher", "reviewer"
    )
    parent_agent_exclusion: bool = True


@dataclass(frozen=True)
class ReplanPolicy:
    replanning_enabled: bool = True
    accepted_node_change_requires_ack: bool = True
    activation_requires_settled_work: bool = True


@dataclass(frozen=True)
class PublishPolicy:
    task_publish_enabled: bool = True
    plan_publish_enabled: bool = True
    required_review_state: str = "accepted"
    required_validation_state: str = "passed"
    automatic_publish: bool = False


@dataclass(frozen=True)
class RemoteDeliveryPolicy:
    remote_delivery_enabled: bool = False
    github_pr_enabled: bool = False
    allowed_remotes: Tuple[str, ...] = ()
    allowed_targets: Tuple[str, ...] = ()
    require_remote_preflight: bool = True
    require_dedicated_branch: bool = True
    no_force: bool = True
    no_direct_target_push: bool = True
    no_remote_merge: bool = True


@dataclass(frozen=True)
class ObservabilityPolicy:
    usage_tracking_enabled: bool = True
    timeline_retention: int = 1000
    replay_export_enabled: bool = True
    redaction_required: bool = True


@dataclass(frozen=True)
class PolicyRules:
    planning: PlanningPolicy = field(default_factory=PlanningPolicy)
    execution: ExecutionPolicy = field(default_factory=ExecutionPolicy)
    validation: ValidationPolicy = field(default_factory=ValidationPolicy)
    review: ReviewPolicy = field(default_factory=ReviewPolicy)
    artifact: ArtifactPolicy = field(default_factory=ArtifactPolicy)
    delegation: DelegationPolicy = field(default_factory=DelegationPolicy)
    replan: ReplanPolicy = field(default_factory=ReplanPolicy)
    publish: PublishPolicy = field(default_factory=PublishPolicy)
    remote_delivery: RemoteDeliveryPolicy = field(default_factory=RemoteDeliveryPolicy)
    observability: ObservabilityPolicy = field(default_factory=ObservabilityPolicy)


@dataclass(frozen=True)
class ProjectPolicy:
    schema_version: int
    policy_id: str
    project: str
    version: int
    profile: WorkflowProfile
    created_by: str
    created_at: str
    effective_from: Optional[str]
    supersedes_policy_id: Optional[str]
    rules: PolicyRules
    fingerprint: str
    status: ProjectPolicyStatus
    override_fields: Tuple[str, ...] = ()

    def to_dict(self) -> dict:
        value = asdict(self)
        value["profile"] = self.profile.value
        value["status"] = self.status.value
        value["override_fields"] = list(self.override_fields)
        return value

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ProjectPolicy":
        expected = {item.name for item in fields(cls)}
        if set(value) != expected or value.get("schema_version") != 1:
            raise PolicyValidationError("policy_record_schema_invalid")
        raw = dict(value)
        raw["profile"] = _enum(WorkflowProfile, raw["profile"], "policy_profile_unknown")
        raw["status"] = _enum(ProjectPolicyStatus, raw["status"], "policy_status_unknown")
        raw["rules"] = rules_from_dict(raw["rules"])
        raw["override_fields"] = tuple(raw.get("override_fields", ()))
        record = cls(**raw)
        validate_policy_record(record)
        return record


@dataclass(frozen=True)
class PolicyActivation:
    schema_version: int
    activation_id: str
    project: str
    policy_id: str
    policy_version: int
    policy_fingerprint: str
    superseded_policy_id: Optional[str]
    activated_by: str
    activated_at: str
    event_id: str

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "PolicyActivation":
        if set(value) != {item.name for item in fields(cls)} or value.get("schema_version") != 1:
            raise PolicyValidationError("policy_activation_schema_invalid")
        return cls(**value)


@dataclass(frozen=True)
class EffectiveProjectPolicy:
    schema_version: int
    policy_id: str
    project: str
    version: int
    profile: WorkflowProfile
    rules: PolicyRules
    fingerprint: str
    effective_from: Optional[str]
    sources: Mapping[str, str]
    legacy: bool = False

    def to_dict(self) -> dict:
        value = asdict(self)
        value["profile"] = self.profile.value
        value["sources"] = dict(sorted(self.sources.items()))
        return value


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    rule: str
    source: str
    profile: str
    effective_value: Any
    hard_invariant: bool
    reason: str
    policy_id: str
    policy_version: int
    policy_fingerprint: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class PolicyDiffItem:
    rule: str
    old: Any
    new: Any
    source: str
    impact: PolicyImpact

    def to_dict(self) -> dict:
        value = asdict(self); value["impact"] = self.impact.value; return value


@dataclass(frozen=True)
class SystemPolicyBounds:
    remote_delivery_enabled: bool = False
    github_pr_enabled: bool = False
    allowed_remotes: Tuple[str, ...] = ()
    max_delegation_depth: int = 1
    max_delegations_per_task: int = 3
    max_delegated_tasks_per_plan: int = 10
    max_artifacts_per_task: int = 20
    max_diff_bytes: int = 2 * 1024 * 1024


RULE_TYPES = {
    "planning": PlanningPolicy,
    "execution": ExecutionPolicy,
    "validation": ValidationPolicy,
    "review": ReviewPolicy,
    "artifact": ArtifactPolicy,
    "delegation": DelegationPolicy,
    "replan": ReplanPolicy,
    "publish": PublishPolicy,
    "remote_delivery": RemoteDeliveryPolicy,
    "observability": ObservabilityPolicy,
}

HARD_FIELDS = frozenset({
    "planning.require_plan_approval",
    "review.human_review_required",
    "artifact.artifact_acceptance_required",
    "delegation.parent_agent_exclusion",
    "replan.accepted_node_change_requires_ack",
    "replan.activation_requires_settled_work",
    "publish.automatic_publish",
    "remote_delivery.require_remote_preflight",
    "remote_delivery.require_dedicated_branch",
    "remote_delivery.no_force",
    "remote_delivery.no_direct_target_push",
    "remote_delivery.no_remote_merge",
    "observability.redaction_required",
})

HIGH_IMPACT_FIELDS = frozenset({
    "review.advisory_review_required", "validation.require_clean_diff",
    "validation.required_validation_steps", "execution.allowed_agent_keys",
    "review.reviewer_allowlist", "replan.replanning_enabled",
    "publish.task_publish_enabled", "publish.plan_publish_enabled",
})

MEDIUM_IMPACT_FIELDS = frozenset({
    "execution.denied_agent_keys", "artifact.artifacts_enabled",
    "artifact.allowed_artifact_types", "delegation.delegation_enabled",
    "delegation.max_depth", "remote_delivery.remote_delivery_enabled",
    "remote_delivery.github_pr_enabled", "observability.replay_export_enabled",
})


def _enum(kind, value, reason):
    try:
        return kind(value)
    except (TypeError, ValueError) as error:
        raise PolicyValidationError(reason) from error


def _canonical(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _profile_rules(profile: WorkflowProfile) -> PolicyRules:
    base = PolicyRules()
    if profile == WorkflowProfile.PROTOTYPE:
        return replace(
            base,
            review=replace(base.review, advisory_review_enabled=False, second_opinion_allowed=False),
            delegation=replace(base.delegation, max_delegations_per_task=2, max_delegated_tasks_per_plan=5),
            remote_delivery=replace(base.remote_delivery, remote_delivery_enabled=False, github_pr_enabled=False),
        )
    if profile == WorkflowProfile.STRICT:
        return replace(
            base,
            validation=replace(base.validation, require_clean_diff=True, max_changed_files=200, max_diff_bytes=512 * 1024),
            review=replace(base.review, advisory_review_required=True, second_opinion_allowed=False),
            delegation=replace(base.delegation, max_delegations_per_task=2, max_delegated_tasks_per_plan=6),
            remote_delivery=replace(base.remote_delivery, remote_delivery_enabled=False, github_pr_enabled=False),
        )
    return base


def profile_rules(profile: str | WorkflowProfile) -> PolicyRules:
    return _profile_rules(_enum(WorkflowProfile, profile, "policy_profile_unknown"))


def profile_comparison() -> dict:
    return {item.value: _rules_dict(_profile_rules(item)) for item in WorkflowProfile}


def rules_from_dict(value: Any) -> PolicyRules:
    if not isinstance(value, Mapping) or set(value) != set(RULE_TYPES):
        raise PolicyValidationError("policy_rules_schema_invalid")
    parsed = {}
    for category, kind in RULE_TYPES.items():
        raw = value[category]
        expected = {item.name for item in fields(kind)}
        if not isinstance(raw, Mapping) or set(raw) != expected:
            raise PolicyValidationError(f"policy_{category}_schema_invalid")
        normalized = dict(raw)
        for item in fields(kind):
            if item.name.endswith("keys") or item.name in {
                "required_validation_steps", "reviewer_allowlist", "reviewer_preference",
                "allowed_artifact_types", "allowed_roles", "allowed_remotes", "allowed_targets",
            }:
                if not isinstance(normalized[item.name], (list, tuple)):
                    raise PolicyValidationError(f"policy_{category}_{item.name}_invalid")
                normalized[item.name] = tuple(normalized[item.name])
        parsed[category] = kind(**normalized)
    rules = PolicyRules(**parsed)
    validate_rules(rules)
    return rules


def _rules_dict(rules: PolicyRules) -> dict:
    return asdict(rules)


def apply_overrides(base: PolicyRules, overrides: Mapping[str, Any]) -> tuple[PolicyRules, Tuple[str, ...]]:
    if not isinstance(overrides, Mapping):
        raise PolicyValidationError("policy_overrides_invalid")
    unknown_categories = set(overrides) - set(RULE_TYPES)
    if unknown_categories:
        raise PolicyValidationError("policy_override_category_unknown")
    result = base
    changed = []
    for category, raw in overrides.items():
        if not isinstance(raw, Mapping):
            raise PolicyValidationError(f"policy_{category}_override_invalid")
        current = getattr(result, category)
        known = {item.name for item in fields(current)}
        if set(raw) - known:
            raise PolicyValidationError(f"policy_{category}_field_unknown")
        updates = {}
        for name, value in raw.items():
            path = f"{category}.{name}"
            if path in HARD_FIELDS:
                raise PolicyValidationError(f"hard_policy_override_forbidden:{path}")
            old = getattr(current, name)
            if isinstance(old, tuple):
                if not isinstance(value, (list, tuple)):
                    raise PolicyValidationError(f"policy_{path}_invalid")
                value = tuple(value)
            elif type(value) is not type(old):
                raise PolicyValidationError(f"policy_{path}_invalid")
            updates[name] = value
            changed.append(path)
        result = replace(result, **{category: replace(current, **updates)})
    validate_rules(result)
    return result, tuple(sorted(changed))


def validate_rules(rules: PolicyRules) -> None:
    if not rules.planning.require_plan_approval:
        raise PolicyValidationError("hard_policy_invariant_plan_approval")
    if not rules.review.human_review_required:
        raise PolicyValidationError("hard_policy_invariant_human_review")
    if not rules.artifact.artifact_acceptance_required:
        raise PolicyValidationError("hard_policy_invariant_artifact_acceptance")
    if not rules.delegation.parent_agent_exclusion:
        raise PolicyValidationError("hard_policy_invariant_parent_agent_exclusion")
    if not rules.replan.accepted_node_change_requires_ack or not rules.replan.activation_requires_settled_work:
        raise PolicyValidationError("hard_policy_invariant_replan_protection")
    if rules.publish.automatic_publish:
        raise PolicyValidationError("hard_policy_invariant_automatic_publish")
    remote = rules.remote_delivery
    if not remote.require_remote_preflight or not remote.require_dedicated_branch or not remote.no_force or not remote.no_direct_target_push or not remote.no_remote_merge:
        raise PolicyValidationError("hard_policy_invariant_remote_safety")
    if not rules.observability.redaction_required:
        raise PolicyValidationError("hard_policy_invariant_redaction")
    positive = (
        rules.planning.max_plan_nodes, rules.execution.max_task_attempts,
        rules.execution.max_parallel_tasks, rules.execution.execution_timeout_ceiling,
        rules.validation.max_changed_files, rules.validation.max_diff_bytes,
        rules.artifact.max_artifacts_per_task, rules.delegation.max_delegations_per_task,
        rules.delegation.max_delegated_tasks_per_plan, rules.observability.timeline_retention,
    )
    if any(type(item) is not int or item <= 0 for item in positive):
        raise PolicyValidationError("policy_positive_bound_invalid")
    if type(rules.delegation.max_depth) is not int or not 0 <= rules.delegation.max_depth <= HARD_SAFETY_INVARIANTS.max_delegation_depth:
        raise PolicyValidationError("policy_delegation_depth_exceeds_hard_maximum")
    known_artifacts = {item.value for item in ArtifactType}
    if not set(rules.artifact.allowed_artifact_types) <= known_artifacts:
        raise PolicyValidationError("policy_artifact_type_unknown")
    if len(set(rules.execution.allowed_agent_keys)) != len(rules.execution.allowed_agent_keys) or set(rules.execution.allowed_agent_keys) & set(rules.execution.denied_agent_keys):
        raise PolicyValidationError("policy_agent_filter_invalid")
    for collection in (
        rules.execution.allowed_agent_keys, rules.execution.denied_agent_keys,
        rules.review.reviewer_allowlist, rules.review.reviewer_preference,
        rules.artifact.allowed_artifact_types, rules.delegation.allowed_roles,
        rules.remote_delivery.allowed_remotes, rules.remote_delivery.allowed_targets,
    ):
        if any(not isinstance(item, str) or not item or len(item) > 128 for item in collection):
            raise PolicyValidationError("policy_list_value_invalid")


def validate_policy_record(record: ProjectPolicy) -> None:
    if record.schema_version != 1 or record.version <= 0 or not record.policy_id.startswith("policy_"):
        raise PolicyValidationError("policy_record_invalid")
    if record.status != ProjectPolicyStatus.DRAFT or record.effective_from is not None:
        raise PolicyValidationError("policy_definition_must_be_immutable_draft")
    validate_rules(record.rules)
    expected = policy_fingerprint(record.project, record.version, record.profile, record.rules)
    if record.fingerprint != expected:
        raise PolicyValidationError("policy_fingerprint_mismatch")


def policy_fingerprint(project: str, version: int, profile: WorkflowProfile, rules: PolicyRules) -> str:
    return _canonical({"schema_version": 1, "project": project, "version": version, "profile": profile.value, "rules": _rules_dict(rules)})


def build_policy(project: str, version: int, profile: str | WorkflowProfile, overrides: Mapping[str, Any], *, created_by: str, supersedes_policy_id: Optional[str]) -> ProjectPolicy:
    selected = _enum(WorkflowProfile, profile, "policy_profile_unknown")
    rules, override_fields = apply_overrides(_profile_rules(selected), overrides)
    return ProjectPolicy(
        1, f"policy_{uuid.uuid4().hex}", project, version, selected, created_by,
        utc_now(), None, supersedes_policy_id, rules,
        policy_fingerprint(project, version, selected, rules), ProjectPolicyStatus.DRAFT,
        override_fields,
    )


def effective_policy(record: ProjectPolicy, activation: PolicyActivation) -> EffectiveProjectPolicy:
    sources = {}
    for category, kind in RULE_TYPES.items():
        for item in fields(kind):
            path = f"{category}.{item.name}"
            sources[path] = "hard_invariant" if path in HARD_FIELDS else ("project_override" if path in record.override_fields else f"profile:{record.profile.value}")
    return EffectiveProjectPolicy(1, record.policy_id, record.project, record.version, record.profile, record.rules, record.fingerprint, activation.activated_at, sources, False)


def legacy_effective_policy(project: str) -> EffectiveProjectPolicy:
    rules = replace(
        PolicyRules(),
        remote_delivery=replace(PolicyRules().remote_delivery, remote_delivery_enabled=True, github_pr_enabled=True),
    )
    fingerprint = _canonical({"schema_version": 1, "project": project, "legacy": True, "rules": _rules_dict(rules)})
    sources = {f"{category}.{item.name}": ("hard_invariant" if f"{category}.{item.name}" in HARD_FIELDS else "legacy_safe_default") for category, kind in RULE_TYPES.items() for item in fields(kind)}
    return EffectiveProjectPolicy(1, "policy_legacy", project, 0, WorkflowProfile.STANDARD, rules, fingerprint, None, sources, True)


def apply_system_bounds(policy: EffectiveProjectPolicy, bounds: SystemPolicyBounds) -> EffectiveProjectPolicy:
    rules = policy.rules
    delegation = replace(
        rules.delegation,
        max_depth=min(rules.delegation.max_depth, bounds.max_delegation_depth),
        max_delegations_per_task=min(rules.delegation.max_delegations_per_task, bounds.max_delegations_per_task),
        max_delegated_tasks_per_plan=min(rules.delegation.max_delegated_tasks_per_plan, bounds.max_delegated_tasks_per_plan),
    )
    artifact = replace(rules.artifact, max_artifacts_per_task=min(rules.artifact.max_artifacts_per_task, bounds.max_artifacts_per_task))
    validation = replace(rules.validation, max_diff_bytes=min(rules.validation.max_diff_bytes, bounds.max_diff_bytes))
    configured_remotes = set(bounds.allowed_remotes)
    requested_remotes = set(rules.remote_delivery.allowed_remotes)
    allowed_remotes = tuple(sorted(configured_remotes & requested_remotes)) if requested_remotes else tuple(sorted(configured_remotes))
    remote = replace(
        rules.remote_delivery,
        remote_delivery_enabled=bool(bounds.remote_delivery_enabled and rules.remote_delivery.remote_delivery_enabled),
        github_pr_enabled=bool(bounds.github_pr_enabled and rules.remote_delivery.github_pr_enabled),
        allowed_remotes=allowed_remotes,
    )
    resolved = replace(rules, delegation=delegation, artifact=artifact, validation=validation, remote_delivery=remote)
    sources = dict(policy.sources)
    for path in ("remote_delivery.remote_delivery_enabled", "remote_delivery.github_pr_enabled", "remote_delivery.allowed_remotes"):
        sources[path] = "system_upper_bound" if getattr(remote, path.split(".")[1]) != getattr(rules.remote_delivery, path.split(".")[1]) else sources[path]
    fingerprint = _canonical({"policy_fingerprint": policy.fingerprint, "system_bounds": asdict(bounds), "rules": _rules_dict(resolved)})
    return replace(policy, rules=resolved, fingerprint=fingerprint, sources=sources)


def diff_effective(old: EffectiveProjectPolicy, new: EffectiveProjectPolicy) -> Tuple[PolicyDiffItem, ...]:
    old_values, new_values = _rules_dict(old.rules), _rules_dict(new.rules)
    output = []
    for category, kind in RULE_TYPES.items():
        for item in fields(kind):
            path = f"{category}.{item.name}"
            before, after = old_values[category][item.name], new_values[category][item.name]
            if before == after:
                continue
            impact = PolicyImpact.HIGH if path in HIGH_IMPACT_FIELDS else PolicyImpact.MEDIUM if path in MEDIUM_IMPACT_FIELDS else PolicyImpact.LOW
            output.append(PolicyDiffItem(path, before, after, new.sources.get(path, "unknown"), impact))
    return tuple(output)


def hard_principal_guard(principal, action: str) -> None:
    if principal.principal_type != PrincipalType.OPERATOR:
        raise PolicyValidationError(f"{action}_operator_required")
