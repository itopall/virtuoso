"""Filesystem-backed project and task storage."""

from .metadata import (
    AI_SCHEMA_VERSION,
    detect_schema_version,
    ensure_metadata,
    load_metadata,
)
from .locking import FileLock, LockManager, LockOwnershipError, LockTimeoutError
from .audit import AuditLogger, MalformedAuditLog, read_audit_log
from .project_store import ProjectBoundaryError, ProjectStore
from .task_store import InvalidTaskTransition, TaskRecord, TaskStore

__all__ = [
    "AI_SCHEMA_VERSION",
    "AuditLogger",
    "detect_schema_version",
    "ensure_metadata",
    "load_metadata",
    "FileLock",
    "InvalidTaskTransition",
    "LockManager",
    "LockOwnershipError",
    "LockTimeoutError",
    "MalformedAuditLog",
    "ProjectBoundaryError",
    "ProjectStore",
    "TaskRecord",
    "TaskStore",
    "read_audit_log",
]
