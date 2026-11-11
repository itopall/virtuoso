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
        "run_id",
        "system",
        "canonical",
        "execution_mode",
        "model_calls",
        "stage",
        "task_key",
        "starter_tree_sha256",
        "prompt_sha256",
        "agent_cli",
        "agent_cli_version",
        "model",
        "wall_clock_seconds",
        "agent_active_seconds",
        "token_usage",
        "cost_usd",
        "human_decisions_count",
        "retries_count",
        "stage_transitions",
        "review_status",
        "parent_accepted_commit",
        "snapshot_commit",
        "verifier_report_summary",
        "evidence_status",
        "sandbox_verified",
        "publish_authorized",
    }
)


def build_v2_metric_record(
    *,
    system: str,
    canonical: bool,
    run_id: str,
    task_key: str,
    prompt_sha256: str,
    wall_clock_seconds: float,
    agent_active_seconds: float,
    human_decisions_count: int,
    retries_count: int,
    sandbox_verified: bool,
    publish_authorized: bool,
    stage: Optional[str] = None,
    starter_tree_sha256: Optional[str] = None,
    starter_sha256: Optional[str] = None,
    verifier_report_summary: Optional[Dict[str, Any]] = None,
    verifier_summary: Optional[Dict[str, Any]] = None,
    agent_cli: Optional[str] = None,
    agent_cli_version: Optional[str] = None,
    model: Optional[str] = None,
    snapshot_commit: Optional[str] = None,
    evidence_status: str = "MOCK_NO_LIVE_MODEL_CALLS",
    execution_mode: str = "dry_run",
    model_calls: int = 0,
    token_usage: Optional[Dict[str, Any]] = None,
    cost_usd: Optional[float] = None,
    stage_transitions: Optional[List[Dict[str, Any]]] = None,
    review_status: Optional[str] = None,
    parent_accepted_commit: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a sanitized V2 metric record aligned with v2-results-schema.json required_run_fields."""
    resolved_starter = starter_tree_sha256 if starter_tree_sha256 is not None else starter_sha256
    if resolved_starter is None:
        raise ValueError("Either starter_tree_sha256 or starter_sha256 is required")
    resolved_verifier = verifier_report_summary if verifier_report_summary is not None else verifier_summary
    if resolved_verifier is None:
        raise ValueError("Either verifier_report_summary or verifier_summary is required")
    resolved_stage = stage or task_key

    record: Dict[str, Any] = {
        "schema_version": 2,
        "benchmark_version": "v2",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "run_id": run_id,
        "system": system,
        "canonical": canonical,
        "execution_mode": execution_mode,
        "model_calls": int(model_calls),
        "stage": resolved_stage,
        "task_key": task_key,
        "starter_tree_sha256": resolved_starter,
        "prompt_sha256": prompt_sha256,
        "agent_cli": agent_cli,
        "agent_cli_version": agent_cli_version,
        "model": model,
        "wall_clock_seconds": round(float(wall_clock_seconds), 4),
        "agent_active_seconds": round(float(agent_active_seconds), 4),
        "token_usage": token_usage,
        "cost_usd": round(float(cost_usd), 6) if cost_usd is not None else None,
        "human_decisions_count": int(human_decisions_count),
        "retries_count": int(retries_count),
        "stage_transitions": list(stage_transitions or []),
        "review_status": review_status,
        "parent_accepted_commit": parent_accepted_commit,
        "snapshot_commit": snapshot_commit,
        "verifier_report_summary": resolved_verifier,
        "evidence_status": evidence_status,
        "sandbox_verified": bool(sandbox_verified),
        "publish_authorized": bool(publish_authorized),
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
