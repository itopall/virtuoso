"""Composition root for gateways; infrastructure choices stay out of core."""

from typing import Optional

from .agents.registry import AgentRegistry
from .configuration import Settings
from .core.task_service import CoordinationService
from .vcs.base import VCSAdapter
from .vcs.git import GitAdapter


def create_service(
    settings: Settings, *, vcs: Optional[VCSAdapter] = None, auto_vcs: bool = True
) -> CoordinationService:
    selected_vcs = vcs
    if selected_vcs is None and auto_vcs:
        try:
            selected_vcs = GitAdapter.discover(settings.repository_root)
        except ValueError:
            selected_vcs = None
    return CoordinationService(
        repository_root=settings.repository_root,
        projects_root=settings.projects_root,
        agent_registry=AgentRegistry.from_file(settings.agent_config),
        plugin_roots=[settings.plugin_root],
        vcs=selected_vcs,
        max_upload_bytes=settings.max_upload_bytes,
    )
