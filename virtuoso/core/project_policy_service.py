"""Project policy lifecycle, resolution, explanation, and recovery."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Optional

from virtuoso.core.authorization import AuthorizationService, Capability
from virtuoso.core.events import Event
from virtuoso.core.project_policy import (
    EffectiveProjectPolicy,
    PolicyActivation,
    PolicyDecision,
    PolicyDenied,
    PolicyValidationError,
    POLICY_FIELD_CLASSIFICATION,
    ProjectPolicyStatus,
    SystemPolicyBounds,
    apply_system_bounds,
    build_policy,
    diff_effective,
    effective_policy,
    hard_principal_guard,
    legacy_effective_policy,
    profile_comparison,
    utc_now,
)
from virtuoso.storage.operation_journal import FilesystemOperation, FilesystemOperationJournal
from virtuoso.storage.project_policy_store import ProjectPolicyStore
from virtuoso.storage.project_store import ProjectStore


POLICY_DRAFT_CREATED = "policy.draft_created"
POLICY_ACTIVATED = "policy.activated"
POLICY_SUPERSEDED = "policy.superseded"
POLICY_EVENTS = (POLICY_DRAFT_CREATED, POLICY_ACTIVATED, POLICY_SUPERSEDED)


class ProjectPolicyService:
    def __init__(
        self,
        *,
        projects_root: Path,
        authorization: AuthorizationService,
        dispatcher_factory,
        bounds: SystemPolicyBounds = SystemPolicyBounds(),
        runtime=None,
    ) -> None:
        self.projects_root = Path(projects_root)
        self.authorization = authorization
        self.dispatcher_factory = dispatcher_factory
        self.bounds = bounds
        self.runtime = runtime

    def resolve(self, project_name: str) -> EffectiveProjectPolicy:
        project = ProjectStore.from_name(self.projects_root, project_name)
        store = ProjectPolicyStore(project)
        activation = store.current_activation()
        if activation is None:
            return apply_system_bounds(legacy_effective_policy(project_name), self.bounds)
        record = store.get_policy(activation.policy_id)
        if record.fingerprint != activation.policy_fingerprint or record.version != activation.policy_version:
            raise PolicyValidationError("policy_activation_definition_mismatch")
        return apply_system_bounds(effective_policy(record, activation), self.bounds)

    def create_draft(self, project_name: str, profile: str, overrides: Mapping[str, Any], *, principal):
        self.authorization.require(principal, Capability.POLICY_PROPOSE, project_name)
        hard_principal_guard(principal, "policy_propose")
        project = ProjectStore.from_name(self.projects_root, project_name)
        store = ProjectPolicyStore(project)
        with store.lock("create-draft"):
            policies, issues = store.policies()
            if issues:
                raise PolicyValidationError("policy_history_corrupt")
            current = store.current_activation()
            version = max((item.version for item in policies), default=0) + 1
            record = build_policy(
                project_name,
                version,
                profile,
                overrides,
                created_by=principal.principal_id,
                supersedes_policy_id=current.policy_id if current else None,
            )
            store.create_policy(record)
        self._emit(project, POLICY_DRAFT_CREATED, record.policy_id, principal.principal_id, {
            "policy_id": record.policy_id,
            "version": record.version,
            "profile": record.profile.value,
            "fingerprint": record.fingerprint,
        })
        return record

    def activate(self, project_name: str, policy_id: str, *, principal):
        self.authorization.require(principal, Capability.POLICY_ACTIVATE, project_name)
        hard_principal_guard(principal, "policy_activate")
        project = ProjectStore.from_name(self.projects_root, project_name)
        store = ProjectPolicyStore(project)
        with store.lock("activate"):
            record = store.get_policy(policy_id)
            current = store.current_activation()
            if current and current.policy_id == policy_id:
                return self.resolve(project_name)
            if current and record.version <= current.policy_version:
                raise PolicyValidationError("policy_activation_not_forward")
            if (current.policy_id if current else None) != record.supersedes_policy_id:
                raise PolicyValidationError("policy_activation_stale")
            activation_id = "activation_" + hashlib.sha256(policy_id.encode()).hexdigest()[:32]
            operation_id = "operation_policy_" + hashlib.sha256(policy_id.encode()).hexdigest()[:24]
            activation = PolicyActivation(
                1, activation_id, project_name, policy_id, record.version, record.fingerprint,
                current.policy_id if current else None, principal.principal_id, utc_now(),
                f"event_{uuid.uuid4().hex}",
            )
            journal = FilesystemOperationJournal(project)
            journal.start(FilesystemOperation(
                1, operation_id, "policy_activation", policy_id,
                {
                    "policy_id": policy_id,
                    "policy_version": record.version,
                    "policy_fingerprint": record.fingerprint,
                    "activation_id": activation_id,
                    "superseded_policy_id": activation.superseded_policy_id,
                    "activated_by": principal.principal_id,
                    "activated_at": activation.activated_at,
                    "event_id": activation.event_id,
                },
                activation.activated_at,
            ))
            store.create_activation(activation)
            store.set_current(activation)
            journal.commit(operation_id, utc_now())
        if activation.superseded_policy_id:
            self._emit(project, POLICY_SUPERSEDED, activation.superseded_policy_id, principal.principal_id, {
                "policy_id": activation.superseded_policy_id, "superseded_by": policy_id,
            })
        self._emit(project, POLICY_ACTIVATED, policy_id, principal.principal_id, {
            "policy_id": policy_id, "version": record.version,
            "profile": record.profile.value, "fingerprint": record.fingerprint,
        }, event_id=activation.event_id)
        return self.resolve(project_name)

    def reconcile(self, project_name: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        store = ProjectPolicyStore(project)
        journal = FilesystemOperationJournal(project)
        operations, issues = journal.scan()
        repaired = []
        for operation in operations:
            if operation.operation_type != "policy_activation" or operation.status == "committed":
                continue
            try:
                repaired.append(self.reconcile_operation(project_name, operation.operation_id))
            except Exception as error:
                path = project.ai_dir / "operations" / operation.operation_id
                issues.append((path, "policy_activation", str(error)))
                if self.runtime is not None:
                    self.runtime.record_issue(
                        project=project_name,
                        path=str(path.relative_to(project.project_path)),
                        record_type="policy_activation_ambiguous",
                        error=str(error),
                    )
        return repaired, issues

    def reconcile_operation(self, project_name: str, operation_id: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        store = ProjectPolicyStore(project)
        journal = FilesystemOperationJournal(project)
        operation = journal.get(operation_id)
        if operation.operation_type != "policy_activation":
            raise PolicyValidationError("policy_activation_operation_required")
        if operation.status == "committed":
            return operation.subject_id
        intent = operation.intent
        expected = {
            "policy_id", "policy_version", "policy_fingerprint", "activation_id",
            "superseded_policy_id", "activated_by", "activated_at", "event_id",
        }
        if not isinstance(intent, Mapping) or set(intent) != expected or operation.subject_id != intent.get("policy_id"):
            raise PolicyValidationError("policy_activation_reconcile_intent_invalid")
        with store.lock("reconcile"):
            record = store.get_policy(intent["policy_id"])
            if record.version != intent["policy_version"] or record.fingerprint != intent["policy_fingerprint"]:
                raise PolicyValidationError("policy_activation_reconcile_ambiguous")
            activation = PolicyActivation.from_dict({
                "schema_version": 1,
                "activation_id": intent["activation_id"],
                "project": project_name,
                "policy_id": record.policy_id,
                "policy_version": record.version,
                "policy_fingerprint": record.fingerprint,
                "superseded_policy_id": intent["superseded_policy_id"],
                "activated_by": intent["activated_by"],
                "activated_at": intent["activated_at"],
                "event_id": intent["event_id"],
            })
            current = store.current_activation()
            if current and current.policy_id not in {record.policy_id, activation.superseded_policy_id}:
                raise PolicyValidationError("policy_activation_reconcile_pointer_ambiguous")
            store.create_activation(activation)
            store.set_current(activation)
            journal.commit(operation.operation_id, utc_now())
        return record.policy_id

    def history(self, project_name: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        store = ProjectPolicyStore(project)
        policies, issues = store.policies()
        current = store.current_activation()
        activations, activation_issues = store.activations()
        activated = {item.policy_id for item in activations}
        output = []
        for item in policies:
            status = ProjectPolicyStatus.EFFECTIVE if current and item.policy_id == current.policy_id else ProjectPolicyStatus.SUPERSEDED if item.policy_id in activated else ProjectPolicyStatus.DRAFT
            activation = next((entry for entry in reversed(activations) if entry.policy_id == item.policy_id), None)
            output.append(replace(item, status=status, effective_from=activation.activated_at if activation else None))
        return tuple(output), [*issues, *activation_issues]

    def diff(self, project_name: str, policy_id: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        record = ProjectPolicyStore(project).get_policy(policy_id)
        draft_activation = PolicyActivation(1, "activation_preview", project_name, record.policy_id, record.version, record.fingerprint, record.supersedes_policy_id, "preview", record.created_at, "event_preview")
        proposed = apply_system_bounds(effective_policy(record, draft_activation), self.bounds)
        current = self.resolve(project_name)
        return diff_effective(current, proposed)

    def details(self, project_name: str) -> dict:
        effective = self.resolve(project_name)
        history, issues = self.history(project_name)
        return {
            "effective": effective.to_dict(),
            "history": [item.to_dict() for item in history],
            "profile_comparison": profile_comparison(),
            "field_classification": {
                path: classification.value
                for path, classification in sorted(POLICY_FIELD_CLASSIFICATION.items())
            },
            "issues": [{"path": str(path), "record_type": kind, "error": error} for path, kind, error in issues],
        }

    def explain(self, project_name: str, rule: str) -> PolicyDecision:
        policy = self.resolve(project_name)
        try:
            category, name = rule.split(".", 1)
            value = getattr(getattr(policy.rules, category), name)
        except (ValueError, AttributeError) as error:
            raise PolicyValidationError("policy_rule_unknown") from error
        allowed = bool(value) if isinstance(value, bool) else True
        source = policy.sources.get(rule, "unknown")
        reason = "policy_allowed" if allowed else ("system_feature_disabled" if source == "system_upper_bound" else "project_policy_denied")
        return PolicyDecision(allowed, rule, source, policy.profile.value, value, source == "hard_invariant", reason, policy.policy_id, policy.version, policy.fingerprint)

    def require(self, project_name: str, rule: str) -> PolicyDecision:
        decision = self.explain(project_name, rule)
        if not decision.allowed:
            raise PolicyDenied(decision)
        return decision

    def agent_allowed(self, project_name: str, agent_key: str) -> bool:
        execution = self.resolve(project_name).rules.execution
        return agent_key not in execution.denied_agent_keys and (not execution.allowed_agent_keys or agent_key in execution.allowed_agent_keys)

    def reviewer_allowed(self, project_name: str, reviewer_key: str) -> bool:
        review = self.resolve(project_name).rules.review
        return not review.reviewer_allowlist or reviewer_key in review.reviewer_allowlist

    def _emit(self, project, kind, subject_id, principal_id, payload, *, event_id=None):
        self.dispatcher_factory(project).emit(Event(
            kind, utc_now(), project.project_name, event_id=event_id or f"event_{uuid.uuid4().hex}",
            payload={"subject_id": subject_id, "principal_id": principal_id, **payload},
        ))
