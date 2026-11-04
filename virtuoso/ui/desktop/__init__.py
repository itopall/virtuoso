"""Virtuoso Desktop Client Package (PySide6 M1a)."""

from .api_client import DesktopApiClient, DaemonConnectionError, ApiError

__all__ = ["DesktopApiClient", "DaemonConnectionError", "ApiError"]
