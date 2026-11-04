"""Virtuoso Desktop Client Package (PySide6 M1a / M1b)."""

from .api_client import DesktopApiClient, DaemonConnectionError, ApiError
from .dag_view import DagPanel, DagNodeItem

__all__ = ["DesktopApiClient", "DaemonConnectionError", "ApiError", "DagPanel", "DagNodeItem"]
