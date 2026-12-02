"""Validated JSON authorization policy loading and safe bootstrap defaults."""

import hashlib
import json
import re
from pathlib import Path
from typing import Dict, Iterable

from virtuoso.core.authorization import (
    AGENT_FORBIDDEN_CAPABILITIES,
    KNOWN_CAPABILITIES,
    Capability,
    Principal,
    PrincipalGrant,
    PrincipalSource,
    PrincipalType,
    StaticAuthorizationPolicy,
    PROJECT_PATTERN,
)


ROLE_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


class AuthorizationConfigurationError(ValueError):
    pass


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise AuthorizationConfigurationError(f"Duplicate authorization key: {key}")
        result[key] = value
    return result


def load_authorization_policy(path: Path) -> StaticAuthorizationPolicy:
    source = Path(path)
    try:
        raw = source.read_bytes()
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise AuthorizationConfigurationError(
            f"Cannot read authorization config {source}: {error}"
        ) from error
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise AuthorizationConfigurationError("Authorization schema_version must be 1")
    raw_roles = payload.get("roles")
    raw_principals = payload.get("principals")
    if not isinstance(raw_roles, dict) or not raw_roles:
        raise AuthorizationConfigurationError("Authorization roles must be a nonempty object")
    if not isinstance(raw_principals, dict) or not raw_principals:
        raise AuthorizationConfigurationError("Authorization principals must be a nonempty object")

    roles: Dict[str, frozenset[Capability]] = {}
    for role, raw_capabilities in raw_roles.items():
        if not isinstance(role, str) or not ROLE_PATTERN.fullmatch(role):
            raise AuthorizationConfigurationError(f"Invalid role: {role!r}")
        if not isinstance(raw_capabilities, list) or not raw_capabilities:
            raise AuthorizationConfigurationError(f"Role {role!r} must not be empty")
        if any(not isinstance(item, str) for item in raw_capabilities):
            raise AuthorizationConfigurationError(
                f"Role {role!r} capabilities must be strings"
            )
        if len(set(raw_capabilities)) != len(raw_capabilities):
            raise AuthorizationConfigurationError(f"Role {role!r} has duplicate capabilities")
        unknown = [item for item in raw_capabilities if item not in KNOWN_CAPABILITIES]
        if unknown:
            raise AuthorizationConfigurationError(
                f"Role {role!r} has unknown capability: {unknown[0]!r}"
            )
        roles[role] = frozenset(Capability(item) for item in raw_capabilities)

    grants: Dict[str, PrincipalGrant] = {}
    for principal_id, raw_grant in raw_principals.items():
        if not isinstance(raw_grant, dict):
            raise AuthorizationConfigurationError(
                f"Principal {principal_id!r} must be an object"
            )
        try:
            principal_type = PrincipalType(raw_grant.get("principal_type"))
            source_type = PrincipalSource(raw_grant.get("source"))
            principal = Principal(
                principal_id=principal_id,
                principal_type=principal_type,
                display_name=raw_grant.get("display_name", ""),
                source=source_type,
                authenticated=True,
                attributes=_attributes(raw_grant.get("attributes", {})),
            )
        except (TypeError, ValueError) as error:
            raise AuthorizationConfigurationError(
                f"Invalid principal {principal_id!r}: {error}"
            ) from error
        selected_roles = raw_grant.get("roles")
        projects = raw_grant.get("projects")
        if not isinstance(selected_roles, list) or not selected_roles:
            raise AuthorizationConfigurationError(
                f"Principal {principal_id!r} roles must not be empty"
            )
        if any(not isinstance(item, str) for item in selected_roles):
            raise AuthorizationConfigurationError(
                f"Principal {principal_id!r} roles must be strings"
            )
        if len(set(selected_roles)) != len(selected_roles):
            raise AuthorizationConfigurationError(
                f"Principal {principal_id!r} has duplicate roles"
            )
        unknown_roles = [item for item in selected_roles if item not in roles]
        if unknown_roles:
            raise AuthorizationConfigurationError(
                f"Principal {principal_id!r} has unknown role: {unknown_roles[0]!r}"
            )
        selected_projects = _projects(principal_id, projects)
        if principal_type == PrincipalType.AGENT:
            assigned = set()
            for role in selected_roles:
                assigned.update(roles[role])
            forbidden = assigned.intersection(AGENT_FORBIDDEN_CAPABILITIES)
            if forbidden:
                name = sorted(item.value for item in forbidden)[0]
                raise AuthorizationConfigurationError(
                    f"Agent principal {principal_id!r} cannot receive {name!r}"
                )
        grants[principal_id] = PrincipalGrant(
            principal, tuple(selected_roles), frozenset(selected_projects)
        )

    digest = hashlib.sha256(raw).hexdigest()
    return StaticAuthorizationPolicy(
        schema_version=1,
        roles=roles,
        grants=grants,
        policy_id=f"sha256:{digest}",
    )


def bootstrap_authorization_policy(
    *,
    web_principal_id: str,
    telegram_user_id: int = 0,
    enable_local_review: bool = True,
) -> StaticAuthorizationPolicy:
    """Local-first compatibility policy; intentionally excludes publish.execute."""
    viewer = frozenset(
        {
            Capability.TASK_READ,
            Capability.WORKSPACE_READ,
            Capability.WORKSPACE_DIFF,
            Capability.VALIDATION_READ,
            Capability.REVIEW_READ,
            Capability.REVIEW_ADVISORY_READ,
            Capability.PUBLISH_READ,
            Capability.SUPERVISOR_READ,
            Capability.ISSUES_READ,
            Capability.CLEANUP_READ,
            Capability.PLAN_READ,
            Capability.ARTIFACT_READ,
            Capability.DELEGATION_READ,
            Capability.OBSERVABILITY_READ,
            Capability.REMOTE_READ,
            Capability.REMOTE_PR_READ,
            Capability.POLICY_READ,
        }
    )
    operator = frozenset(
        {
            Capability.TASK_SUBMIT,
            Capability.TASK_CANCEL,
            Capability.TASK_RETRY,
            Capability.TASK_RESUME,
            Capability.REQUIREMENTS_ANALYZE,
            Capability.REQUIREMENTS_DECIDE,
            Capability.PLAN_GENERATE,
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
            Capability.REMOTE_PR_PROPOSE,
            Capability.PROJECT_TARGET_SYNC,
            Capability.POLICY_PROPOSE,
            Capability.POLICY_ACTIVATE,
            Capability.OPERATIONS_MAINTENANCE,
        }
    )
    reviewer = frozenset(
        {
            Capability.VALIDATION_RUN,
            Capability.WORKSPACE_SNAPSHOT,
            Capability.REVIEW_DECIDE,
            Capability.REVIEW_REWORK,
            Capability.REVIEW_REJECT,
            Capability.REVIEW_ADVISORY_RUN,
            Capability.PLAN_DECIDE,
            Capability.PLAN_EXECUTE,
        }
    )
    publisher = frozenset(
        {Capability.REMOTE_DELIVERY_PUSH, Capability.REMOTE_PR_CREATE}
    )
    roles = {"viewer": viewer, "operator": operator, "reviewer": reviewer,
             "publisher": publisher}
    local_roles = (
        ("viewer", "operator", "reviewer", "publisher")
        if enable_local_review
        else ("viewer", "operator")
    )
    grants = {}
    web = Principal(
        web_principal_id,
        PrincipalType.OPERATOR,
        "Local Web Operator",
        PrincipalSource.WEB,
        True,
    )
    grants[web.principal_id] = PrincipalGrant(
        web, local_roles, frozenset({"*"})
    )
    if telegram_user_id > 0:
        telegram = Principal(
            f"telegram:{telegram_user_id}",
            PrincipalType.OPERATOR,
            "Telegram Operator",
            PrincipalSource.TELEGRAM,
            True,
            {"telegram_user_id": telegram_user_id},
        )
        grants[telegram.principal_id] = PrincipalGrant(
            telegram, local_roles, frozenset({"*"})
        )
    return StaticAuthorizationPolicy(
        schema_version=1,
        roles=roles,
        grants=grants,
        policy_id="safe-bootstrap-v1",
    )


def _attributes(value):
    if not isinstance(value, dict):
        raise ValueError("Principal attributes must be an object")
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, (str, int, float, bool)):
            raise ValueError("Principal attributes must contain scalar values")
    return dict(value)


def _projects(principal_id: str, value) -> Iterable[str]:
    if not isinstance(value, list) or not value:
        raise AuthorizationConfigurationError(
            f"Principal {principal_id!r} projects must not be empty"
        )
    if any(not isinstance(item, str) for item in value):
        raise AuthorizationConfigurationError(
            f"Principal {principal_id!r} project scopes must be strings"
        )
    if len(set(value)) != len(value):
        raise AuthorizationConfigurationError(
            f"Principal {principal_id!r} has duplicate project scopes"
        )
    if "*" in value and len(value) != 1:
        raise AuthorizationConfigurationError(
            f"Principal {principal_id!r} wildcard must be the only project scope"
        )
    for project in value:
        if project != "*" and (
            not isinstance(project, str) or not PROJECT_PATTERN.fullmatch(project)
        ):
            raise AuthorizationConfigurationError(
                f"Principal {principal_id!r} has invalid project scope: {project!r}"
            )
    return value
