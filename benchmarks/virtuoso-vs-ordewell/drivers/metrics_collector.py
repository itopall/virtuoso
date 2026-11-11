"""Append-only V2 JSONL benchmark metrics schema and writer (separate from V1)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Dict, Optional


REQUIRED_V2_METRIC_KEYS = frozenset(
    {
        "schema_version",
        "benchmark_version",
        "timestamp_utc",
        "system",
        "canonical",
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
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    record: Dict[str, Any] = {
        "schema_version": 2,
        "benchmark_version": "v2",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "system": system,
        "canonical": canonical,
        "run_id": run_id,
        "task_key": task_key,
        "starter_sha256": starter_sha256,
        "prompt_sha256": prompt_sha256,
        "wall_clock_seconds": round(float(wall_clock_seconds), 4),
        "agent_active_seconds": round(float(agent_active_seconds), 4),
        "human_decisions_count": int(human_decisions_count),
        "retries_count": int(retries_count),
        "sandbox_verified": bool(sandbox_verified),
        "publish_authorized": bool(publish_authorized),
        "verifier_summary": verifier_summary,
    }
    if extra:
        record["extra"] = extra
    return record


def append_v2_metric(jsonl_path: Path, record: Dict[str, Any]) -> None:
    missing = REQUIRED_V2_METRIC_KEYS - set(record.keys())
    if missing:
        raise ValueError(f"Metric record missing required keys: {sorted(missing)}")
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    with jsonl_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
