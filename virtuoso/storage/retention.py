"""Strict preserve-first retention policy loading."""

import hashlib
import json
from pathlib import Path

from virtuoso.core.models import RetentionPolicy, RetentionRule


RETENTION_CATEGORIES = frozenset({
    "published_task_workspace",
    "rejected_task_workspace",
    "rework_superseded_workspace",
    "failed_workspace",
    "cancelled_workspace",
    "conflicted_integration_workspace",
    "published_integration_workspace",
    "validation_failed_integration_workspace",
    "failed_integration_workspace",
    "completed_plan_composed_base",
    "blocked_plan_composed_base",
    "plan_integration_workspace",
    "plan_integration_conflict",
    "accepted_read_only_task_workspace",
})

# Categories added after schema_version 1 shipped. Installed retention configs
# are never overwritten on upgrade, so a missing entry here loads as preserved
# (never eligible) instead of failing startup. Unknown names still fail closed.
PRESERVED_WHEN_MISSING = frozenset({"accepted_read_only_task_workspace"})


class RetentionConfigurationError(ValueError):
    pass


def load_retention_policy(path: Path) -> RetentionPolicy:
    source = Path(path)
    try:
        raw = source.read_bytes()
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RetentionConfigurationError(
            f"Cannot read retention config {source}: {error}"
        ) from error
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise RetentionConfigurationError("Retention schema_version must be 1")
    if payload.get("auto_cleanup") is not False:
        raise RetentionConfigurationError("Automatic cleanup must be false")
    categories = payload.get("categories")
    if not isinstance(categories, dict):
        raise RetentionConfigurationError("Retention categories must be an object")
    unknown = set(categories).difference(RETENTION_CATEGORIES)
    missing = RETENTION_CATEGORIES.difference(categories, PRESERVED_WHEN_MISSING)
    if unknown or missing:
        name = sorted(unknown or missing)[0]
        raise RetentionConfigurationError(f"Unknown or missing retention category: {name}")
    rules = {}
    for name, value in categories.items():
        if not isinstance(value, dict) or set(value) != {"eligible", "min_age_seconds"}:
            raise RetentionConfigurationError(f"Invalid retention rule: {name}")
        eligible = value["eligible"]
        age = value["min_age_seconds"]
        if not isinstance(eligible, bool) or not isinstance(age, int) or age < 0:
            raise RetentionConfigurationError(f"Invalid retention rule: {name}")
        rules[name] = RetentionRule(eligible, age)
    for name in PRESERVED_WHEN_MISSING.difference(rules):
        rules[name] = RetentionRule(False, 0)
    return RetentionPolicy(
        1,
        False,
        rules,
        f"sha256:{hashlib.sha256(raw).hexdigest()}",
    )


def preserve_all_retention_policy() -> RetentionPolicy:
    return RetentionPolicy(
        1,
        False,
        {name: RetentionRule(False, 0) for name in RETENTION_CATEGORIES},
        "preserve-all-v1",
    )
