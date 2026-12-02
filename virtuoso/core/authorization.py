"""Typed principal and capability authorization boundary."""

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, FrozenSet, Mapping, Optional, Tuple


PRINCIPAL_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,31}:[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
PROJECT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


class PrincipalType(str, Enum):
    OPERATOR = "operator"
    SERVICE = "service"
    AGENT = "agent"
    SYSTEM = "system"


class PrincipalSource(str, Enum):
    WEB = "web"
    TELEGRAM = "telegram"
    CLI = "cli"
    AGENT = "agent"
    SYSTEM = "system"


class Capability(str, Enum):
    TASK_READ = "task.read"
    TASK_SUBMIT = "task.submit"
    TASK_CANCEL = "task.cancel"
    TASK_RETRY = "task.retry"
    TASK_RESUME = "task.resume"
    WORKSPACE_READ = "workspace.read"
    WORKSPACE_DIFF = "workspace.diff"
    WORKSPACE_SNAPSHOT = "workspace.snapshot"
    VALIDATION_READ = "validation.read"
    VALIDATION_RUN = "validation.run"
    REVIEW_READ = "review.read"
    REVIEW_DECIDE = "review.decide"
    REVIEW_REWORK = "review.rework"
    REVIEW_REJECT = "review.reject"
    REVIEW_ADVISORY_READ = "review.advisory.read"
    REVIEW_ADVISORY_RUN = "review.advisory.run"
    PUBLISH_READ = "publish.read"
    PUBLISH_PROPOSE = "publish.propose"
    PUBLISH_PREFLIGHT = "publish.preflight"
    PUBLISH_EXECUTE = "publish.execute"
    PUBLISH_CANCEL = "publish.cancel"
    ISSUES_READ = "issues.read"
    SUPERVISOR_READ = "supervisor.read"
    CLEANUP_READ = "cleanup.read"
    CLEANUP_PLAN = "cleanup.plan"
    CLEANUP_EXECUTE = "cleanup.execute"
    CLEANUP_DELETE_BRANCH = "cleanup.delete_branch"
    REQUIREMENTS_ANALYZE = "requirements.analyze"
    REQUIREMENTS_DECIDE = "requirements.decide"
    CODE_EXECUTE = "code.execute"
    REVIEW_SUGGEST = "review.suggest"
    PLAN_READ = "plan.read"
    PLAN_GENERATE = "plan.generate"
    PLAN_DECIDE = "plan.decide"
    PLAN_EXECUTE = "plan.execute"
    PLAN_PUBLISH_PROPOSE = "plan.publish.propose"
    PLAN_PUBLISH_PREFLIGHT = "plan.publish.preflight"
    PLAN_PUBLISH_EXECUTE = "plan.publish.execute"
    ARTIFACT_READ = "artifact.read"
    ARTIFACT_CREATE = "artifact.create"
    ARTIFACT_ACCEPT = "artifact.accept"
    ARTIFACT_HANDOFF = "artifact.handoff"
    DELEGATION_READ = "delegation.read"
    DELEGATION_DECIDE = "delegation.decide"
    DELEGATION_CONTINUE = "delegation.continue"
    QUARANTINE_ACKNOWLEDGE = "quarantine.acknowledge"
    QUARANTINE_EXPORT = "quarantine.export"
    OBSERVABILITY_READ = "observability.read"
    OBSERVABILITY_EXPORT = "observability.export"
    OBSERVABILITY_RETRY = "observability.retry"
    REMOTE_READ = "remote.read"
    REMOTE_DELIVERY_PROPOSE = "remote.delivery.propose"
    REMOTE_DELIVERY_PREFLIGHT = "remote.delivery.preflight"
    REMOTE_DELIVERY_PUSH = "remote.delivery.push"
    REMOTE_PR_PROPOSE = "remote.pr.propose"
    REMOTE_PR_CREATE = "remote.pr.create"
    REMOTE_PR_READ = "remote.pr.read"
    # Fast-forward-only update of the canonical checked-out branch (#88 P2-1).
    PROJECT_TARGET_SYNC = "project.target.sync"
    POLICY_READ = "policy.read"
    POLICY_PROPOSE = "policy.propose"
    POLICY_ACTIVATE = "policy.activate"
    OPERATIONS_MAINTENANCE = "operations.maintenance"


KNOWN_CAPABILITIES = frozenset(item.value for item in Capability)
AGENT_FORBIDDEN_CAPABILITIES = frozenset(
    {
        Capability.REVIEW_DECIDE,
        Capability.REVIEW_REWORK,
        Capability.REVIEW_REJECT,
        Capability.PUBLISH_EXECUTE,
        Capability.PUBLISH_CANCEL,
        Capability.CLEANUP_EXECUTE,
        Capability.CLEANUP_DELETE_BRANCH,
        Capability.CLEANUP_PLAN,
        Capability.REQUIREMENTS_ANALYZE,
        Capability.REQUIREMENTS_DECIDE,
        Capability.REVIEW_ADVISORY_RUN,
        Capability.PLAN_DECIDE,
        Capability.PLAN_EXECUTE,
        Capability.PLAN_PUBLISH_PROPOSE,
        Capability.PLAN_PUBLISH_PREFLIGHT,
        Capability.PLAN_PUBLISH_EXECUTE,
        Capability.ARTIFACT_ACCEPT,
        Capability.ARTIFACT_HANDOFF,
        Capability.DELEGATION_DECIDE,
        Capability.DELEGATION_CONTINUE,
        Capability.QUARANTINE_ACKNOWLEDGE,
        Capability.QUARANTINE_EXPORT,
        Capability.OBSERVABILITY_EXPORT,
        Capability.OBSERVABILITY_RETRY,
        Capability.REMOTE_DELIVERY_PROPOSE,
        Capability.REMOTE_DELIVERY_PREFLIGHT,
        Capability.REMOTE_DELIVERY_PUSH,
        Capability.REMOTE_PR_PROPOSE,
        Capability.REMOTE_PR_CREATE,
        Capability.PROJECT_TARGET_SYNC,
        Capability.POLICY_PROPOSE,
        Capability.POLICY_ACTIVATE,
        Capability.OPERATIONS_MAINTENANCE,
    }
)


@dataclass(frozen=True)
class Principal:
    principal_id: str
    principal_type: PrincipalType
    display_name: str
    source: PrincipalSource
    authenticated: bool
    attributes: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not PRINCIPAL_ID_PATTERN.fullmatch(self.principal_id):
            raise ValueError(f"Invalid principal id: {self.principal_id!r}")
        if not self.display_name.strip() or len(self.display_name) > 128:
            raise ValueError("Principal display name is invalid")
        object.__setattr__(self, "attributes", MappingProxyType(dict(self.attributes)))

    @classmethod
    def local_operator(cls) -> "Principal":
        return cls(
            "operator:local",
            PrincipalType.OPERATOR,
            "Local Operator",
            PrincipalSource.CLI,
            True,
        )


ANONYMOUS_PRINCIPAL = Principal(
    "system:anonymous",
    PrincipalType.SYSTEM,
    "Anonymous",
    PrincipalSource.SYSTEM,
    False,
)


@dataclass(frozen=True)
class PrincipalGrant:
    principal: Principal
    roles: Tuple[str, ...]
    projects: FrozenSet[str]


@dataclass(frozen=True)
class AuthorizationDecision:
    allowed: bool
    reason: str
    capability: Capability
    principal_id: str
    resource_scope: str


class AuthorizationDenied(PermissionError):
    def __init__(self, decision: AuthorizationDecision) -> None:
        super().__init__("Authorization denied")
        self.decision = decision


class AuthorizationPolicy(ABC):
    @abstractmethod
    def principal(self, principal_id: str) -> Optional[Principal]:
        raise NotImplementedError

    @abstractmethod
    def roles_for(self, principal_id: str) -> Tuple[str, ...]:
        raise NotImplementedError

    @abstractmethod
    def capabilities_for(self, principal_id: str) -> FrozenSet[Capability]:
        raise NotImplementedError

    @abstractmethod
    def projects_for(self, principal_id: str) -> FrozenSet[str]:
        raise NotImplementedError


class StaticAuthorizationPolicy(AuthorizationPolicy):
    def __init__(
        self,
        *,
        schema_version: int,
        roles: Mapping[str, FrozenSet[Capability]],
        grants: Mapping[str, PrincipalGrant],
        policy_id: str,
    ) -> None:
        if schema_version != 1:
            raise ValueError(f"Unsupported authorization schema: {schema_version}")
        self.schema_version = schema_version
        self.roles = dict(roles)
        self.grants = dict(grants)
        self.policy_id = policy_id

    def principal(self, principal_id: str) -> Optional[Principal]:
        grant = self.grants.get(principal_id)
        return grant.principal if grant else None

    def roles_for(self, principal_id: str) -> Tuple[str, ...]:
        grant = self.grants.get(principal_id)
        return grant.roles if grant else ()

    def capabilities_for(self, principal_id: str) -> FrozenSet[Capability]:
        grant = self.grants.get(principal_id)
        if grant is None:
            return frozenset()
        values = set()
        for role in grant.roles:
            values.update(self.roles[role])
        return frozenset(values)

    def projects_for(self, principal_id: str) -> FrozenSet[str]:
        grant = self.grants.get(principal_id)
        return grant.projects if grant else frozenset()


class AuthorizationService:
    def __init__(self, policy: AuthorizationPolicy) -> None:
        self.policy = policy

    def resolve_principal(self, principal_id: str) -> Principal:
        principal = self.policy.principal(principal_id)
        if principal is None:
            raise AuthorizationDenied(
                AuthorizationDecision(
                    False,
                    "principal_unknown",
                    Capability.TASK_READ,
                    principal_id,
                    "global",
                )
            )
        return principal

    def authorize(
        self,
        principal: Principal,
        capability: Capability,
        project: Optional[str] = None,
    ) -> AuthorizationDecision:
        scope = f"project:{project}" if project else "global"
        if not principal.authenticated:
            return AuthorizationDecision(
                False, "principal_unauthenticated", capability, principal.principal_id, scope
            )
        configured = self.policy.principal(principal.principal_id)
        if configured is None:
            return AuthorizationDecision(
                False, "principal_unknown", capability, principal.principal_id, scope
            )
        if (
            configured.principal_type != principal.principal_type
            or configured.source != principal.source
        ):
            return AuthorizationDecision(
                False, "principal_mismatch", capability, principal.principal_id, scope
            )
        if principal.principal_type == PrincipalType.AGENT and capability in AGENT_FORBIDDEN_CAPABILITIES:
            return AuthorizationDecision(
                False, "agent_capability_forbidden", capability, principal.principal_id, scope
            )
        if capability not in self.policy.capabilities_for(principal.principal_id):
            return AuthorizationDecision(
                False, "capability_missing", capability, principal.principal_id, scope
            )
        projects = self.policy.projects_for(principal.principal_id)
        if project is not None and "*" not in projects and project not in projects:
            return AuthorizationDecision(
                False, "project_scope_denied", capability, principal.principal_id, scope
            )
        return AuthorizationDecision(
            True, "allowed", capability, principal.principal_id, scope
        )

    def require(
        self,
        principal: Principal,
        capability: Capability,
        project: Optional[str] = None,
    ) -> AuthorizationDecision:
        decision = self.authorize(principal, capability, project)
        if not decision.allowed:
            raise AuthorizationDenied(decision)
        return decision

    def roles_for(self, principal: Principal) -> Tuple[str, ...]:
        return self.policy.roles_for(principal.principal_id)

    def capabilities_for(self, principal: Principal) -> FrozenSet[Capability]:
        return self.policy.capabilities_for(principal.principal_id)


def development_authorization() -> AuthorizationService:
    """Explicit in-process policy for tests/embedders; production bootstrap replaces it."""
    principal = Principal.local_operator()
    capabilities = frozenset(
        item for item in Capability if item not in {Capability.CODE_EXECUTE, Capability.REVIEW_SUGGEST}
    )
    policy = StaticAuthorizationPolicy(
        schema_version=1,
        roles={"local-admin": capabilities},
        grants={
            principal.principal_id: PrincipalGrant(
                principal, ("local-admin",), frozenset({"*"})
            )
        },
        policy_id="development-local-v1",
    )
    return AuthorizationService(policy)
