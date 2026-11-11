"""Append-only V2 JSONL benchmark metrics schema, secret redaction, and writer (separate from V1)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional


_SECRET_PATTERNS = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{12,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{12,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{12,}\b"), "Bearer [REDACTED_TOKEN]"),
    (re.compile(r"/home/[A-Za-z0-9._-]+"), "/home/[REDACTED_USER]"),
)


def redact_secrets(text: str) -> str:
    """Mask API keys, bearer tokens, private keys, and private host home paths."""
    redacted = text
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def redact_payload(value: Any) -> Any:
    """Recursively redact secrets and private home paths from JSON-serializable payloads."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    if isinstance(value, tuple):
        return [redact_payload(item) for item in value]
    if isinstance(value, dict):
        return {str(k): redact_payload(v) for k, v in value.items()}
    return value


REQUIRED_V2_METRIC_KEYS = frozenset(
    {
        "schema_version",
        "benchmark_version",
        "timestamp_utc",
        "system",
        "canonical",
        "execution_mode",
        "model_calls",
        "run_id",
        "task_key",
        "starter_sha256",
        "prompt_sha256",
        "wall_clock_seconds",
        "agent_active_seconds",
        "human_decisions_count",
        "retries_count",
        "sandbox_verified",
        "publish_authorized",
        "verifier_summary",
    }
)


def build_v2_metric_record(
    *,
    system: str,
    canonical: bool,
    run_id: str,
    task_key: str,
    starter_sha256: str,
    prompt_sha256: str,
    wall_clock_seconds: float,
    agent_active_seconds: float,
    human_decisions_count: int,
    retries_count: int,
    sandbox_verified: bool,
    publish_authorized: bool,
    verifier_summary: Dict[str, Any],
    execution_mode: str = "dry_run",
    model_calls: int = 0,
    token_usage: Optional[Dict[str, Any]] = None,
    cost_usd: Optional[float] = None,
    stage_transitions: Optional[List[Dict[str, Any]]] = None,
    review_status: Optional[str] = None,
    parent_accepted_commit: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a sanitized V2 metric record separating mock/dry_run from live execution."""
    record: Dict[str, Any] = {
        "schema_version": 2,
        "benchmark_version": "v2",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "system": system,
        "canonical": canonical,
        "execution_mode": execution_mode,
        "model_calls": int(model_calls),
        "run_id": run_id,
        "task_key": task_key,
        "starter_sha256": starter_sha256,
        "prompt_sha256": prompt_sha256,
        "wall_clock_seconds": round(float(wall_clock_seconds), 4),
        "agent_active_seconds": round(float(agent_active_seconds), 4),
        "token_usage": token_usage,
        "cost_usd": round(float(cost_usd), 6) if cost_usd is not None else None,
        "human_decisions_count": int(human_decisions_count),
        "retries_count": int(retries_count),
        "stage_transitions": list(stage_transitions or []),
        "review_status": review_status,
        "parent_accepted_commit": parent_accepted_commit,
        "sandbox_verified": bool(sandbox_verified),
        "publish_authorized": bool(publish_authorized),
        "verifier_summary": verifier_summary,
    }
    if extra:
        record["extra"] = extra
    return redact_payload(record)


def append_v2_metric(jsonl_path: Path, record: Dict[str, Any]) -> None:
    missing = REQUIRED_V2_METRIC_KEYS - set(record.keys())
    if missing:
        raise ValueError(f"Metric record missing required keys: {sorted(missing)}")
    sanitized = redact_payload(record)
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    with jsonl_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(sanitized, sort_keys=True) + "\n")
