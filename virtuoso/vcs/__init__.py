"""Version-control adapter interfaces and implementations."""

from .base import VCSAdapter, VCSResult
from .git import GitAdapter

__all__ = ["GitAdapter", "VCSAdapter", "VCSResult"]
