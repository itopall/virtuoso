"""Manifest-discovered automation scripts."""

from .registry import ManifestError, ScriptRegistry
from .runner import ScriptRunner

__all__ = ["ManifestError", "ScriptRegistry", "ScriptRunner"]
