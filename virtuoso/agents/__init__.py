"""Agent adapters and config-driven registry."""

from virtuoso.core.models import WorkspaceAccessPolicy

from .base import AgentCapability, BaseAgentAdapter
from .registry import AgentConfigError, AgentDefinition, AgentRegistry

__all__ = [
    "AgentCapability",
    "AgentConfigError",
    "AgentDefinition",
    "AgentRegistry",
    "BaseAgentAdapter",
    "WorkspaceAccessPolicy",
]
