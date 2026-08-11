"""Filesystem-backed project and task storage."""

from .metadata import (
    AI_SCHEMA_VERSION,
    detect_schema_version,
    ensure_metadata,
    load_metadata,
)
from .project_store import ProjectBoundaryError, ProjectStore
from .task_store import InvalidTaskTransition, TaskRecord, TaskStore

__all__ = [
    "AI_SCHEMA_VERSION",
    "detect_schema_version",
    "ensure_metadata",
    "load_metadata",
    "InvalidTaskTransition",
    "ProjectBoundaryError",
    "ProjectStore",
    "TaskRecord",
    "TaskStore",
]
