"""Filesystem-backed project and task storage."""

from .metadata import (
    AI_SCHEMA_VERSION,
    detect_schema_version,
    ensure_metadata,
    load_metadata,
)

__all__ = [
    "AI_SCHEMA_VERSION",
    "detect_schema_version",
    "ensure_metadata",
    "load_metadata",
]
