"""Virtuoso Desktop Client Package (PySide6 M1a / M1b / M2)."""

from .api_client import DesktopApiClient, DaemonConnectionError, ApiError
from .dag_view import DagPanel, DagNodeItem
from .sessions_view import SessionsPanel
from .worktree_view import WorktreePanel
from .pr_review_view import PRReviewPanel

__all__ = [
    "DesktopApiClient",
    "DaemonConnectionError",
    "ApiError",
    "DagPanel",
    "DagNodeItem",
    "SessionsPanel",
    "WorktreePanel",
    "PRReviewPanel",
]
