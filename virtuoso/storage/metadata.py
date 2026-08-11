"""Backward-compatible metadata for project-local ``.ai`` stores."""

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from .filesystem import atomic_create_json


AI_SCHEMA_VERSION = 1
COORDINATION_VERSION = "1"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_metadata(project_path: Path) -> Optional[Dict[str, Any]]:
    meta_path = Path(project_path).resolve() / ".ai" / "meta.json"
    if not meta_path.exists():
        return None
    with meta_path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"Invalid metadata object: {meta_path}")
    return payload


def detect_schema_version(project_path: Path) -> int:
    payload = load_metadata(project_path)
    if payload is None:
        return 0
    version = payload.get("schema_version")
    if not isinstance(version, int) or version < 1:
        raise ValueError("meta.json schema_version must be a positive integer")
    return version


def ensure_metadata(project_path: Path) -> Dict[str, Any]:
    """Create v1 metadata once without rewriting legacy Markdown files."""
    project = Path(project_path).resolve()
    ai_dir = project / ".ai"
    ai_dir.mkdir(parents=True, exist_ok=True)
    existing = load_metadata(project)
    if existing is not None:
        return existing

    payload: Dict[str, Any] = {
        "schema_version": AI_SCHEMA_VERSION,
        "project_id": str(uuid.uuid4()),
        "created_at": _utc_now(),
        "coordination_version": COORDINATION_VERSION,
    }
    meta_path = ai_dir / "meta.json"
    if atomic_create_json(meta_path, payload):
        return payload
    return load_metadata(project) or payload
