"""Composition root for gateways; infrastructure choices stay out of core."""

import logging
from pathlib import Path
from typing import Optional

from .agent_box import AgentBoxPolicy
from .skill_bundle import SkillBundlePolicy
from .agents.environment import agent_process_runner
from .agents.policy import (
    load_compatible_agent_registry,
    resolve_release_agent_policy_path,
)
from .agents.registry import default_agent_config_path
from .analyzers.registry import AnalyzerRegistry
from .reviewers.registry import ReviewerRegistry
from .planners.registry import PlannerRegistry
from .critics.registry import CriticRegistry
from .configuration import ConfigurationError, Settings
from .core.task_service import CoordinationService
from .core.supervisor import TaskSupervisor
from .core.validation import ValidationPipeline, ValidationProfile
from .core.authorization import AuthorizationService
from .core.artifacts import ArtifactLimits
from .core.delegation import DelegationLimits
from .core.observability import UsageCostRates
from .storage.authorization_policy import (
    bootstrap_authorization_policy,
    load_authorization_policy,
)
from .storage.retention import load_retention_policy, preserve_all_retention_policy
from .vcs.base import VCSAdapter
from .vcs.git import GitAdapter
from .vcs.worktree import GitWorktreeManager
from .vcs.publish import GitPublishManager
from .remote.git import GitRemoteDeliveryProvider
from .remote.github import GhCliPullRequestProvider

_LOGGER = logging.getLogger(__name__)


def create_service(
    settings: Settings, *, vcs: Optional[VCSAdapter] = None, auto_vcs: bool = True
) -> CoordinationService:
    release_local_agent_config = default_agent_config_path().resolve()
    selected_agent_baseline = (
        release_local_agent_config
        if Path(settings.agent_config).resolve() == release_local_agent_config
        else resolve_release_agent_policy_path(settings.agent_policy_baseline).resolve()
    )
    selected_vcs = vcs
    if selected_vcs is None and auto_vcs:
        try:
            selected_vcs = GitAdapter.discover(settings.repository_root)
        except ValueError:
            selected_vcs = None
    worktree_root = settings.worktree_root or (
        settings.projects_root / ".virtuoso" / "worktrees"
    )
    workspace_manager = (
        GitWorktreeManager(settings.projects_root, worktree_root)
        if settings.workspace_mode == "worktree"
        else None
    )
    validation_profile = (
        ValidationProfile.from_file(
            settings.validation_config
            or settings.repository_root / "config" / "validation.json"
        )
        if workspace_manager is not None
        else None
    )
    validation_pipeline = (
        ValidationPipeline(validation_profile, workspace_manager)
        if validation_profile is not None and workspace_manager is not None
        else None
    )
    integration_root = settings.integration_root or (
        settings.projects_root / ".virtuoso" / "integration"
    )
    publish_vcs = (
        GitPublishManager(settings.projects_root, integration_root)
        if workspace_manager is not None
        else None
    )
    authorization_policy = (
        load_authorization_policy(settings.authorization_config)
        if settings.authorization_config is not None
        else bootstrap_authorization_policy(
            web_principal_id=settings.web_principal,
            telegram_user_id=settings.allowed_user_id,
            enable_local_review=not settings.allow_external_web,
        )
    )
    retention_policy = (
        load_retention_policy(settings.retention_config)
        if settings.retention_config is not None
        else preserve_all_retention_policy()
    )
    service = CoordinationService(
        repository_root=settings.repository_root,
        projects_root=settings.projects_root,
        # Use the exact registry instance that passed the immutable release
        # policy upper-bound check. Re-reading after checking would create a
        # config-change race before routing becomes authoritative.
        agent_registry=_with_agent_environment(
            load_compatible_agent_registry(
                settings.agent_config,
                release_policy_path=selected_agent_baseline,
            ),
            settings,
            validation_commands=(
                [check.command for check in validation_profile.checks]
                if validation_profile is not None
                else ()
            ),
        ),
        plugin_roots=[settings.plugin_root],
        vcs=selected_vcs,
        max_upload_bytes=settings.max_upload_bytes,
        heartbeat_seconds=settings.heartbeat_seconds,
        cancel_grace_seconds=settings.cancel_grace_seconds,
        max_retries=settings.max_retries,
        retry_delay_seconds=settings.retry_delay_seconds,
        orphan_policy=settings.orphan_policy,
        event_outbox_retry_seconds=settings.event_outbox_retry_seconds,
        workspace_mode=settings.workspace_mode,
        workspace_manager=workspace_manager,
        validation_pipeline=validation_pipeline,
        review_mode=settings.review_mode,
        max_diff_bytes=settings.max_diff_bytes,
        publish_vcs=publish_vcs,
        integration_root=integration_root,
        allowed_publish_branches=settings.publish_targets,
        authorization=AuthorizationService(authorization_policy),
        retention_policy=retention_policy,
        analyzer_registry=(
            AnalyzerRegistry.from_file(settings.analyzer_config)
            if settings.analyzer_config is not None
            else AnalyzerRegistry()
        ),
        reviewer_registry=(
            ReviewerRegistry.from_file(settings.reviewer_config)
            if settings.reviewer_config is not None
            else ReviewerRegistry()
        ),
        planner_registry=(
            PlannerRegistry.from_file(settings.planner_config)
            if settings.planner_config is not None
            else PlannerRegistry()
        ),
        critic_registry=(
            CriticRegistry.from_file(settings.critic_config)
            if settings.critic_config is not None
            else CriticRegistry()
        ),
        artifact_limits=ArtifactLimits(
            settings.max_artifact_bytes,settings.max_artifact_summary_chars,
            settings.max_artifact_list_items,settings.max_artifact_item_chars,
            settings.max_artifacts_per_task,settings.max_handoff_context_bytes,
        ),
        delegation_limits=DelegationLimits(
            settings.max_delegation_depth,
            settings.max_delegations_per_task,
            settings.max_delegated_tasks_per_plan,
            settings.max_delegation_proposals_per_manifest,
        ),
        usage_cost_rates=UsageCostRates(
            settings.cost_per_input_token,
            settings.cost_per_output_token,
            settings.usage_currency,
        ),
        remote_delivery_enabled=settings.remote_delivery_enabled,
        github_pr_enabled=settings.github_pr_enabled,
        allowed_remotes=settings.allowed_remotes,
        default_remote=settings.default_remote,
        remote_operation_timeout_seconds=settings.remote_operation_timeout_seconds,
        remote_git_provider=GitRemoteDeliveryProvider(
            timeout_seconds=settings.remote_operation_timeout_seconds
        ),
        remote_pr_provider=GhCliPullRequestProvider(
            timeout_seconds=settings.remote_operation_timeout_seconds
        ),
        system_config_summary=settings.sanitized_summary(),
    )
    service.check_coordination_snapshots()
    return service


def create_supervisor(
    settings: Settings, service: CoordinationService
) -> TaskSupervisor:
    return TaskSupervisor(
        service,
        poll_interval_seconds=settings.supervisor_poll_interval_seconds,
        stale_lock_seconds=settings.orphan_after_seconds,
        orphan_after_seconds=settings.orphan_after_seconds,
        lease_heartbeat_seconds=settings.supervisor_lease_heartbeat_seconds,
        lease_timeout_seconds=settings.supervisor_lease_timeout_seconds,
        standby_poll_seconds=settings.supervisor_standby_poll_seconds,
        drain_seconds=settings.supervisor_drain_seconds,
        max_parallel_tasks=settings.max_parallel_tasks,
    )


def _with_agent_environment(registry, settings: Settings, *, validation_commands=()):
    """Bind the configured environment policy to every agent spawn.

    Adapters build each agent's environment from the policy (``env -i`` plus
    the allowlist and that agent kind's credentials). In allowlist mode the
    controlled runner additionally guarantees that no agent call path can
    fall back to inheriting the daemon environment. ``validation_commands``
    (the active validation profile's resolved argv) reach adapters that derive
    a command allowlist from them (ADR 0035).
    """
    registry.use_validation_commands(validation_commands)
    policy = settings.agent_environment_policy()
    if policy.insecure:
        _LOGGER.warning(
            "Agent environment mode %s is insecure: agents inherit the daemon environment",
            policy.mode,
        )
    registry.use_environment_policy(policy)
    registry.use_process_runner(agent_process_runner(policy))
    registry.use_box_policy(AgentBoxPolicy.from_settings(settings))
    skill_policy = SkillBundlePolicy.from_settings(settings)
    if skill_policy.required:
        # Fail at start, not at every run: a required bundle that does not
        # pass its preflight would refuse every agent anyway.
        report = SkillBundlePolicy.preflight_for(settings)
        if not report["ok"]:
            failed = [f"{item['check']}:{item['reason']}" for item in report["checks"] if not item["ok"]]
            raise ConfigurationError(
                "VIRTUOSO_AGENT_SKILL_BUNDLE=required failed its preflight: " + ", ".join(failed)
            )
    registry.use_skill_policy(skill_policy)
    return registry
