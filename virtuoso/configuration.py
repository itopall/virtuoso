"""Environment-backed application settings with safe local defaults."""

import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional, Tuple


class ConfigurationError(ValueError):
    pass


def _uid_list(value: str) -> Tuple[int, ...]:
    result = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        if not item.isdigit():
            raise ConfigurationError(f"Invalid UID in VIRTUOSO_WEB_ALLOWED_UIDS: {item!r}")
        if int(item) not in result:
            result.append(int(item))
    return tuple(result)


def _boolean(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ConfigurationError(f"Invalid boolean value: {value!r}")


_AGENT_CREDENTIALS_PREFIX = "VIRTUOSO_AGENT_CREDENTIALS_"


def _agent_credentials(values) -> tuple:
    """``VIRTUOSO_AGENT_CREDENTIALS_<KIND>=NAME[,NAME]`` -> ``((kind, names), ...)``.

    Only the variable *names* are read here. Their values stay in the daemon
    environment and are copied into one agent kind's process at execution time.
    """
    result = []
    for key in sorted(values):
        if not key.startswith(_AGENT_CREDENTIALS_PREFIX):
            continue
        kind = key[len(_AGENT_CREDENTIALS_PREFIX):].lower()
        names = tuple(item.strip() for item in values[key].split(",") if item.strip())
        result.append((kind, names))
    return tuple(result)


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class Settings:
    repository_root: Path
    projects_root: Path
    agent_config: Path
    plugin_root: Path
    web_host: str = "127.0.0.1"
    web_port: int = 8000
    allow_external_web: bool = False
    web_bind: str = "tcp"
    web_socket_path: Path = Path("/run/virtuoso/control.sock")
    web_allowed_peer_uids: Tuple[int, ...] = ()
    web_legacy_tcp_principal: bool = False
    web_allow_daemon_uid_operator: bool = False
    max_upload_bytes: int = 10 * 1024 * 1024
    supervisor_enabled: bool = True
    supervisor_poll_interval_seconds: float = 1.0
    supervisor_lease_heartbeat_seconds: float = 5.0
    supervisor_lease_timeout_seconds: float = 30.0
    supervisor_standby_poll_seconds: float = 2.0
    supervisor_drain_seconds: float = 30.0
    heartbeat_seconds: float = 30.0
    orphan_after_seconds: float = 120.0
    orphan_policy: str = "blocked"
    max_retries: int = 0
    retry_delay_seconds: float = 30.0
    cancel_grace_seconds: float = 5.0
    event_outbox_retry_seconds: float = 30.0
    max_parallel_tasks: int = 1
    workspace_mode: str = "shared"
    worktree_root: Optional[Path] = None
    validation_config: Optional[Path] = None
    review_mode: str = "operator"
    max_diff_bytes: int = 256 * 1024
    max_artifact_bytes: int = 64 * 1024
    max_artifact_summary_chars: int = 2000
    max_artifact_list_items: int = 50
    max_artifact_item_chars: int = 4000
    max_artifacts_per_task: int = 20
    max_handoff_context_bytes: int = 128 * 1024
    max_delegation_depth: int = 1
    max_delegations_per_task: int = 3
    max_delegated_tasks_per_plan: int = 10
    max_delegation_proposals_per_manifest: int = 3
    cost_per_input_token: Optional[str] = None
    cost_per_output_token: Optional[str] = None
    usage_currency: str = "USD"
    remote_delivery_enabled: bool = False
    github_pr_enabled: bool = False
    allowed_remotes: Tuple[str, ...] = ()
    default_remote: Optional[str] = None
    remote_operation_timeout_seconds: int = 30
    publish_targets: Tuple[str, ...] = ()
    integration_root: Optional[Path] = None
    authorization_config: Optional[Path] = None
    retention_config: Optional[Path] = None
    analyzer_config: Optional[Path] = None
    reviewer_config: Optional[Path] = None
    planner_config: Optional[Path] = None
    critic_config: Optional[Path] = None
    web_principal: str = "operator:local"
    telegram_token: Optional[str] = field(default=None, repr=False)
    allowed_user_id: int = 0
    telegram_default_agent: Optional[str] = None
    telegram_notifications: bool = False
    agent_environment_mode: str = "allowlist"
    agent_environment_passthrough: Tuple[str, ...] = ()
    agent_path: Optional[str] = None
    agent_home: Optional[str] = None
    agent_proxy: Optional[str] = field(default=None, repr=False)
    agent_no_proxy: Optional[str] = None
    agent_credentials: Tuple[Tuple[str, Tuple[str, ...]], ...] = ()
    # VIRTUOSO_AGENT_BOX: "required" runs agents only in a bubblewrap box
    # (virtuoso/agent_box.py) and never without one; "off" runs them unboxed.
    agent_box: str = "off"
    # VIRTUOSO_CODEX_BOXED_NETWORK: "off" (default) keeps Codex's inner
    # workspace-write sandbox network closed even inside the box; "on" opts in
    # to `-c sandbox_workspace_write.network_access=true` only when the box is
    # active and mutation_required=True.
    codex_boxed_network: str = "off"
    # One fresh home per agent execution (virtuoso/agent_home.py); allowlist
    # mode only. VIRTUOSO_AGENT_RUN_HOMES=off runs agents in HOME itself.
    agent_run_homes: bool = True
    # VIRTUOSO_AGENT_POLICY_BASELINE: "pilot" (default, fail-closed against
    # config/agents.pilot.example.json) or "desktop" (against config/agents.json).
    agent_policy_baseline: str = "pilot"
    # VIRTUOSO_DEPLOYMENT_PROFILE: "pilot" (default) or "desktop". Set by the
    # desktop installer; lets the pilot contract accept the desktop baseline
    # with a warning instead of failing (ADR 0032). Pilot stays fail-closed.
    deployment_profile: str = "pilot"
    # VIRTUOSO_AGENT_SKILL_BUNDLE (ADR 0030): "off" (default) gives runs no
    # skills; "required" delivers the routed skills of the verified active
    # bundle read-only into the box and refuses to run otherwise.
    agent_skill_bundle: str = "off"
    # VIRTUOSO_AGENT_SKILL_CONFIG: absolute path of the skill configuration
    # (see config/skills.example.json); required with agent_skill_bundle.
    agent_skill_config: Optional[Path] = None
    # VIRTUOSO_AGENT_SKILL_BUNDLE_ROOT: the bundle store; defaults to
    # <projects root>/.virtuoso/skill-bundles.
    agent_skill_bundle_store: Optional[Path] = None

    @property
    def agent_skill_bundle_root(self) -> Path:
        if self.agent_skill_bundle_store is not None:
            return Path(self.agent_skill_bundle_store)
        return Path(self.projects_root) / ".virtuoso" / "skill-bundles"

    @property
    def agent_run_homes_root(self) -> Optional[Path]:
        if not self.agent_run_homes or self.agent_environment_mode != "allowlist":
            return None
        return self.projects_root / ".virtuoso" / "agent-homes"

    def agent_environment_policy(self):
        from virtuoso.agents.environment import AgentEnvironmentPolicy

        return AgentEnvironmentPolicy(
            mode=self.agent_environment_mode,
            passthrough=self.agent_environment_passthrough,
            path=self.agent_path,
            home=self.agent_home,
            proxy=self.agent_proxy,
            no_proxy=self.agent_no_proxy,
            credentials=self.agent_credentials,
            run_homes_root=(
                str(self.agent_run_homes_root) if self.agent_run_homes_root is not None else None
            ),
        )

    @property
    def control_api_auth_mode(self) -> str:
        """unix: kernel peer UID; legacy_tcp: explicit unauthenticated opt-in; deny: fail closed."""
        if self.web_bind == "unix":
            return "unix"
        return "legacy_tcp" if self.web_legacy_tcp_principal else "deny"

    def sanitized_summary(self) -> dict:
        """Return bounded non-secret settings suitable for operator support data."""
        return {
            "schema_version": 1,
            "supervisor_enabled": self.supervisor_enabled,
            "max_parallel_tasks": self.max_parallel_tasks,
            "workspace_mode": self.workspace_mode,
            "review_mode": self.review_mode,
            "max_upload_bytes": self.max_upload_bytes,
            "max_diff_bytes": self.max_diff_bytes,
            "max_artifact_bytes": self.max_artifact_bytes,
            "max_artifacts_per_task": self.max_artifacts_per_task,
            "max_delegation_depth": self.max_delegation_depth,
            "max_delegations_per_task": self.max_delegations_per_task,
            "remote_delivery_enabled": self.remote_delivery_enabled,
            "github_pr_enabled": self.github_pr_enabled,
            "allowed_remote_count": len(self.allowed_remotes),
            "publish_target_count": len(self.publish_targets),
            "external_web_enabled": self.allow_external_web,
            "web_bind": self.web_bind,
            "web_allowed_peer_uid_count": len(self.web_allowed_peer_uids),
            "web_auth_mode": self.control_api_auth_mode,
            "authorization_configured": self.authorization_config is not None,
            "retention_configured": self.retention_config is not None,
            "analyzer_configured": self.analyzer_config is not None,
            "reviewer_configured": self.reviewer_config is not None,
            "planner_configured": self.planner_config is not None,
            "critic_configured": self.critic_config is not None,
            "agent_environment_mode": self.agent_environment_mode,
            "agent_environment_insecure": self.agent_environment_mode != "allowlist",
            "agent_environment_passthrough_count": len(self.agent_environment_passthrough),
            "agent_proxy_configured": self.agent_proxy is not None,
            "agent_box": self.agent_box,
            "codex_boxed_network": self.codex_boxed_network,
            "agent_run_homes": self.agent_run_homes_root is not None,
            "agent_policy_baseline": self.agent_policy_baseline,
            "deployment_profile": self.deployment_profile,
            # Names only, never values.
            "agent_credential_names": {
                kind: list(names) for kind, names in self.agent_credentials
            },
        }

    def __post_init__(self) -> None:
        if self.web_port <= 0 or self.web_port > 65535:
            raise ConfigurationError("Web port must be between 1 and 65535")
        if self.max_upload_bytes <= 0:
            raise ConfigurationError("Upload limit must be positive")
        if self.supervisor_poll_interval_seconds <= 0:
            raise ConfigurationError("Supervisor poll interval must be positive")
        if self.supervisor_lease_heartbeat_seconds <= 0:
            raise ConfigurationError("Supervisor lease heartbeat must be positive")
        if self.supervisor_lease_timeout_seconds <= 0:
            raise ConfigurationError("Supervisor lease timeout must be positive")
        if (
            self.supervisor_lease_heartbeat_seconds
            >= self.supervisor_lease_timeout_seconds
        ):
            raise ConfigurationError(
                "Supervisor lease heartbeat must be shorter than lease timeout"
            )
        if self.supervisor_standby_poll_seconds <= 0:
            raise ConfigurationError("Supervisor standby poll must be positive")
        if self.supervisor_drain_seconds < 0:
            raise ConfigurationError("Supervisor drain must not be negative")
        if self.heartbeat_seconds <= 0:
            raise ConfigurationError("Heartbeat interval must be positive")
        if self.orphan_after_seconds <= 0:
            raise ConfigurationError("Orphan threshold must be positive")
        if self.orphan_policy not in {"blocked", "retry"}:
            raise ConfigurationError("Orphan policy must be 'blocked' or 'retry'")
        if self.max_retries < 0:
            raise ConfigurationError("Maximum retries must not be negative")
        if self.retry_delay_seconds < 0:
            raise ConfigurationError("Retry delay must not be negative")
        if self.cancel_grace_seconds < 0:
            raise ConfigurationError("Cancel grace period must not be negative")
        if self.event_outbox_retry_seconds <= 0:
            raise ConfigurationError("Event outbox retry interval must be positive")
        if self.max_parallel_tasks <= 0:
            raise ConfigurationError("Maximum parallel tasks must be positive")
        if self.workspace_mode not in {"shared", "worktree"}:
            raise ConfigurationError("Workspace mode must be 'shared' or 'worktree'")
        if self.worktree_root is not None:
            projects_root = Path(self.projects_root).resolve()
            worktree_root = Path(self.worktree_root).resolve()
            try:
                worktree_root.relative_to(projects_root)
            except ValueError as error:
                raise ConfigurationError(
                    "Worktree root must be inside projects root"
                ) from error
        if self.review_mode != "operator":
            raise ConfigurationError("Review mode must be 'operator'")
        if self.max_diff_bytes <= 0:
            raise ConfigurationError("Maximum diff bytes must be positive")
        if min(self.max_artifact_bytes,self.max_artifact_summary_chars,self.max_artifact_list_items,self.max_artifact_item_chars,self.max_artifacts_per_task,self.max_handoff_context_bytes)<=0:
            raise ConfigurationError("Artifact limits must be positive")
        if self.max_delegation_depth<0 or min(self.max_delegations_per_task,self.max_delegated_tasks_per_plan,self.max_delegation_proposals_per_manifest)<=0:
            raise ConfigurationError("Delegation limits must be valid")
        if bool(self.cost_per_input_token) != bool(self.cost_per_output_token):
            raise ConfigurationError("Both usage token cost rates must be configured together")
        try:
            from .core.observability import UsageCostRates
            UsageCostRates(self.cost_per_input_token,self.cost_per_output_token,self.usage_currency)
        except ValueError as error:
            raise ConfigurationError(str(error)) from error
        if self.remote_operation_timeout_seconds <= 0:
            raise ConfigurationError("Remote operation timeout must be positive")
        if len(set(self.allowed_remotes)) != len(self.allowed_remotes):
            raise ConfigurationError("Allowed remotes must be unique")
        try:
            from .core.remote_delivery import validate_remote_name
            for item in self.allowed_remotes:
                validate_remote_name(item)
            if self.default_remote:
                validate_remote_name(self.default_remote)
        except ValueError as error:
            raise ConfigurationError(str(error)) from error
        if self.default_remote and self.default_remote not in self.allowed_remotes:
            raise ConfigurationError("Default remote must be allowlisted")
        if any(not item.strip() for item in self.publish_targets):
            raise ConfigurationError("Publish targets must not be empty")
        if self.integration_root is not None:
            projects_root = Path(self.projects_root).resolve()
            integration_root = Path(self.integration_root).resolve()
            try:
                integration_root.relative_to(projects_root)
            except ValueError as error:
                raise ConfigurationError(
                    "Integration root must be inside projects root"
                ) from error
        if not self.web_principal or ":" not in self.web_principal:
            raise ConfigurationError("Web principal id is invalid")
        try:
            self.agent_environment_policy()
        except ValueError as error:
            raise ConfigurationError(str(error)) from error
        for name, value in (("VIRTUOSO_AGENT_PATH", self.agent_path), ("VIRTUOSO_AGENT_HOME", self.agent_home)):
            if value is not None and (self.agent_environment_mode != "allowlist" or not value.strip()):
                raise ConfigurationError(f"{name} requires VIRTUOSO_AGENT_ENV_MODE=allowlist and a value")
        if self.agent_home is not None and not Path(self.agent_home).is_absolute():
            raise ConfigurationError("VIRTUOSO_AGENT_HOME must be absolute")
        if self.agent_box not in {"required", "off"}:
            raise ConfigurationError("VIRTUOSO_AGENT_BOX must be required or off")
        if self.codex_boxed_network not in {"off", "on"}:
            raise ConfigurationError("VIRTUOSO_CODEX_BOXED_NETWORK must be off or on")
        if self.agent_box == "required" and self.agent_environment_mode != "allowlist":
            raise ConfigurationError("VIRTUOSO_AGENT_BOX=required needs VIRTUOSO_AGENT_ENV_MODE=allowlist")
        if self.agent_box == "required" and not self.agent_run_homes:
            raise ConfigurationError("VIRTUOSO_AGENT_BOX=required needs VIRTUOSO_AGENT_RUN_HOMES=on")
        if self.agent_skill_bundle not in {"required", "off"}:
            raise ConfigurationError("VIRTUOSO_AGENT_SKILL_BUNDLE must be required or off")
        if self.agent_skill_bundle == "required":
            if self.agent_box != "required":
                raise ConfigurationError(
                    "VIRTUOSO_AGENT_SKILL_BUNDLE=required needs VIRTUOSO_AGENT_BOX=required"
                )
            if self.agent_skill_config is None or not Path(self.agent_skill_config).is_absolute():
                raise ConfigurationError(
                    "VIRTUOSO_AGENT_SKILL_BUNDLE=required needs an absolute VIRTUOSO_AGENT_SKILL_CONFIG"
                )
            if not self.agent_skill_bundle_root.is_absolute():
                raise ConfigurationError("VIRTUOSO_AGENT_SKILL_BUNDLE_ROOT must be absolute")
        if self.deployment_profile not in {"pilot", "desktop"}:
            raise ConfigurationError(
                "VIRTUOSO_DEPLOYMENT_PROFILE must be pilot or desktop"
            )
        if self.agent_policy_baseline not in {"pilot", "desktop"}:
            raise ConfigurationError(
                "VIRTUOSO_AGENT_POLICY_BASELINE must be pilot or desktop"
            )
        if self.web_bind not in {"tcp", "unix"}:
            raise ConfigurationError("VIRTUOSO_WEB_BIND must be tcp or unix")
        if self.web_bind == "unix":
            if not Path(self.web_socket_path).is_absolute():
                raise ConfigurationError("VIRTUOSO_WEB_SOCKET must be an absolute path")
            if not self.web_allowed_peer_uids:
                raise ConfigurationError("VIRTUOSO_WEB_BIND=unix requires VIRTUOSO_WEB_ALLOWED_UIDS")
            if any(uid < 0 for uid in self.web_allowed_peer_uids):
                raise ConfigurationError("VIRTUOSO_WEB_ALLOWED_UIDS must be non-negative")
            if 0 in self.web_allowed_peer_uids:
                raise ConfigurationError("VIRTUOSO_WEB_ALLOWED_UIDS must not contain root (0)")
            if self.web_legacy_tcp_principal:
                raise ConfigurationError("VIRTUOSO_WEB_LEGACY_TCP_PRINCIPAL requires VIRTUOSO_WEB_BIND=tcp")
        elif self.web_allow_daemon_uid_operator:
            raise ConfigurationError("VIRTUOSO_WEB_ALLOW_DAEMON_UID_OPERATOR requires VIRTUOSO_WEB_BIND=unix")
        elif self.web_allowed_peer_uids:
            raise ConfigurationError("VIRTUOSO_WEB_ALLOWED_UIDS requires VIRTUOSO_WEB_BIND=unix")
        if not _is_loopback(self.web_host) and not self.allow_external_web:
            raise ConfigurationError(
                "External Web bind requires VIRTUOSO_ALLOW_EXTERNAL_WEB=true"
            )

    @classmethod
    def from_environment(
        cls, environment: Optional[Mapping[str, str]] = None
    ) -> "Settings":
        values = environment if environment is not None else os.environ
        repository = Path(__file__).resolve().parents[1]
        configured_repository = Path(
            values.get("VIRTUOSO_REPOSITORY_ROOT", str(repository))
        ).resolve()
        default_authorization = configured_repository / "config" / "authorization.json"
        configured_authorization = values.get("VIRTUOSO_AUTHORIZATION_CONFIG")
        default_retention = configured_repository / "config" / "retention.json"
        default_analyzers = configured_repository / "config" / "analyzers.json"
        default_reviewers = configured_repository / "config" / "reviewers.json"
        default_planners = configured_repository / "config" / "planners.json"
        default_critics = configured_repository / "config" / "critics.json"
        return cls(
            repository_root=configured_repository,
            projects_root=Path(
                values.get(
                    "VIRTUOSO_PROJECTS_ROOT",
                    str(configured_repository / "projects"),
                )
            ).resolve(),
            agent_config=Path(
                values.get(
                    "VIRTUOSO_AGENT_CONFIG",
                    str(configured_repository / "config" / "agents.json"),
                )
            ).resolve(),
            plugin_root=Path(
                values.get(
                    "VIRTUOSO_PLUGIN_ROOT",
                    str(configured_repository / "scripts" / "plugins"),
                )
            ).resolve(),
            web_host=values.get("VIRTUOSO_WEB_HOST", "127.0.0.1"),
            web_port=int(values.get("VIRTUOSO_WEB_PORT", "8000")),
            web_bind=values.get("VIRTUOSO_WEB_BIND", "tcp").strip() or "tcp",
            web_socket_path=Path(values.get("VIRTUOSO_WEB_SOCKET", "/run/virtuoso/control.sock")),
            web_allowed_peer_uids=_uid_list(values.get("VIRTUOSO_WEB_ALLOWED_UIDS", "")),
            web_legacy_tcp_principal=_boolean(values.get("VIRTUOSO_WEB_LEGACY_TCP_PRINCIPAL", "false")),
            web_allow_daemon_uid_operator=_boolean(
                values.get("VIRTUOSO_WEB_ALLOW_DAEMON_UID_OPERATOR", "false")
            ),
            allow_external_web=_boolean(
                values.get("VIRTUOSO_ALLOW_EXTERNAL_WEB", "false")
            ),
            max_upload_bytes=int(
                values.get("VIRTUOSO_MAX_UPLOAD_BYTES", str(10 * 1024 * 1024))
            ),
            supervisor_enabled=_boolean(
                values.get("VIRTUOSO_SUPERVISOR_ENABLED", "true")
            ),
            supervisor_poll_interval_seconds=float(
                values.get("VIRTUOSO_SUPERVISOR_POLL_SECONDS", "1")
            ),
            supervisor_lease_heartbeat_seconds=float(
                values.get("VIRTUOSO_SUPERVISOR_LEASE_HEARTBEAT_SECONDS", "5")
            ),
            supervisor_lease_timeout_seconds=float(
                values.get("VIRTUOSO_SUPERVISOR_LEASE_TIMEOUT_SECONDS", "30")
            ),
            supervisor_standby_poll_seconds=float(
                values.get("VIRTUOSO_SUPERVISOR_STANDBY_POLL_SECONDS", "2")
            ),
            supervisor_drain_seconds=float(
                values.get("VIRTUOSO_SUPERVISOR_DRAIN_SECONDS", "30")
            ),
            heartbeat_seconds=float(
                values.get("VIRTUOSO_HEARTBEAT_SECONDS", "30")
            ),
            orphan_after_seconds=float(
                values.get("VIRTUOSO_ORPHAN_AFTER_SECONDS", "120")
            ),
            orphan_policy=values.get("VIRTUOSO_ORPHAN_POLICY", "blocked").lower(),
            max_retries=int(values.get("VIRTUOSO_MAX_RETRIES", "0")),
            retry_delay_seconds=float(
                values.get("VIRTUOSO_RETRY_DELAY_SECONDS", "30")
            ),
            cancel_grace_seconds=float(
                values.get("VIRTUOSO_CANCEL_GRACE_SECONDS", "5")
            ),
            event_outbox_retry_seconds=float(
                values.get("VIRTUOSO_EVENT_OUTBOX_RETRY_SECONDS", "30")
            ),
            max_parallel_tasks=int(
                values.get("VIRTUOSO_MAX_PARALLEL_TASKS", "1")
            ),
            workspace_mode=values.get(
                "VIRTUOSO_WORKSPACE_MODE", "shared"
            ).lower(),
            worktree_root=Path(
                values.get(
                    "VIRTUOSO_WORKTREE_ROOT",
                    str(
                        Path(
                            values.get(
                                "VIRTUOSO_PROJECTS_ROOT",
                                str(configured_repository / "projects"),
                            )
                        ).resolve()
                        / ".virtuoso"
                        / "worktrees"
                    ),
                )
            ).resolve(),
            validation_config=Path(
                values.get(
                    "VIRTUOSO_VALIDATION_CONFIG",
                    str(configured_repository / "config" / "validation.json"),
                )
            ).resolve(),
            review_mode=values.get("VIRTUOSO_REVIEW_MODE", "operator").lower(),
            max_diff_bytes=int(values.get("VIRTUOSO_MAX_DIFF_BYTES", str(256 * 1024))),
            max_artifact_bytes=int(values.get("VIRTUOSO_MAX_ARTIFACT_BYTES",str(64*1024))),
            max_artifact_summary_chars=int(values.get("VIRTUOSO_MAX_ARTIFACT_SUMMARY_CHARS","2000")),
            max_artifact_list_items=int(values.get("VIRTUOSO_MAX_ARTIFACT_LIST_ITEMS","50")),
            max_artifact_item_chars=int(values.get("VIRTUOSO_MAX_ARTIFACT_ITEM_CHARS","4000")),
            max_artifacts_per_task=int(values.get("VIRTUOSO_MAX_ARTIFACTS_PER_TASK","20")),
            max_handoff_context_bytes=int(values.get("VIRTUOSO_MAX_HANDOFF_CONTEXT_BYTES",str(128*1024))),
            max_delegation_depth=int(values.get("VIRTUOSO_MAX_DELEGATION_DEPTH","1")),
            max_delegations_per_task=int(values.get("VIRTUOSO_MAX_DELEGATIONS_PER_TASK","3")),
            max_delegated_tasks_per_plan=int(values.get("VIRTUOSO_MAX_DELEGATED_TASKS_PER_PLAN","10")),
            max_delegation_proposals_per_manifest=int(values.get("VIRTUOSO_MAX_DELEGATION_PROPOSALS_PER_MANIFEST","3")),
            cost_per_input_token=values.get("VIRTUOSO_COST_PER_INPUT_TOKEN") or None,
            cost_per_output_token=values.get("VIRTUOSO_COST_PER_OUTPUT_TOKEN") or None,
            usage_currency=values.get("VIRTUOSO_USAGE_CURRENCY","USD"),
            remote_delivery_enabled=_boolean(
                values.get("VIRTUOSO_REMOTE_DELIVERY_ENABLED", "false")
            ),
            github_pr_enabled=_boolean(
                values.get("VIRTUOSO_GITHUB_PR_ENABLED", "false")
            ),
            agent_environment_mode=values.get("VIRTUOSO_AGENT_ENV_MODE", "allowlist").strip() or "allowlist",
            agent_environment_passthrough=tuple(
                item.strip()
                for item in values.get("VIRTUOSO_AGENT_ENV_PASSTHROUGH", "").split(",")
                if item.strip()
            ),
            agent_path=values.get("VIRTUOSO_AGENT_PATH"),
            agent_home=values.get("VIRTUOSO_AGENT_HOME"),
            agent_proxy=values.get("VIRTUOSO_AGENT_PROXY"),
            agent_no_proxy=values.get("VIRTUOSO_AGENT_NO_PROXY"),
            agent_credentials=_agent_credentials(values),
            agent_box=values.get("VIRTUOSO_AGENT_BOX", "off").strip().lower() or "off",
            codex_boxed_network=(
                values.get("VIRTUOSO_CODEX_BOXED_NETWORK", "off").strip().lower() or "off"
            ),
            agent_run_homes=_boolean(values.get("VIRTUOSO_AGENT_RUN_HOMES", "true")),
            agent_skill_bundle=(
                values.get("VIRTUOSO_AGENT_SKILL_BUNDLE", "off").strip().lower() or "off"
            ),
            agent_skill_config=(
                Path(values["VIRTUOSO_AGENT_SKILL_CONFIG"])
                if values.get("VIRTUOSO_AGENT_SKILL_CONFIG", "").strip()
                else None
            ),
            agent_skill_bundle_store=(
                Path(values["VIRTUOSO_AGENT_SKILL_BUNDLE_ROOT"])
                if values.get("VIRTUOSO_AGENT_SKILL_BUNDLE_ROOT", "").strip()
                else None
            ),
            agent_policy_baseline=(
                values.get("VIRTUOSO_AGENT_POLICY_BASELINE", "pilot").strip().lower()
                or "pilot"
            ),
            deployment_profile=(
                values.get("VIRTUOSO_DEPLOYMENT_PROFILE", "pilot").strip().lower()
                or "pilot"
            ),
            allowed_remotes=tuple(
                item.strip()
                for item in values.get("VIRTUOSO_ALLOWED_REMOTES", "").split(",")
                if item.strip()
            ),
            default_remote=values.get("VIRTUOSO_DEFAULT_REMOTE") or None,
            remote_operation_timeout_seconds=int(
                values.get("VIRTUOSO_REMOTE_OPERATION_TIMEOUT_SECONDS", "30")
            ),
            publish_targets=tuple(
                item.strip()
                for item in values.get("VIRTUOSO_PUBLISH_TARGETS", "").split(",")
                if item.strip()
            ),
            integration_root=Path(
                values.get(
                    "VIRTUOSO_INTEGRATION_ROOT",
                    str(
                        Path(
                            values.get(
                                "VIRTUOSO_PROJECTS_ROOT",
                                str(configured_repository / "projects"),
                            )
                        ).resolve()
                        / ".virtuoso"
                        / "integration"
                    ),
                )
            ).resolve(),
            authorization_config=(
                Path(configured_authorization).resolve()
                if configured_authorization
                else (
                    default_authorization.resolve()
                    if default_authorization.is_file()
                    else None
                )
            ),
            web_principal=values.get(
                "VIRTUOSO_WEB_PRINCIPAL", "operator:local"
            ),
            retention_config=Path(
                values.get("VIRTUOSO_RETENTION_CONFIG", str(default_retention))
            ).resolve(),
            analyzer_config=Path(
                values.get("VIRTUOSO_ANALYZER_CONFIG", str(default_analyzers))
            ).resolve(),
            reviewer_config=Path(
                values.get("VIRTUOSO_REVIEWER_CONFIG", str(default_reviewers))
            ).resolve(),
            planner_config=Path(
                values.get("VIRTUOSO_PLANNER_CONFIG", str(default_planners))
            ).resolve(),
            critic_config=Path(
                values.get("VIRTUOSO_CRITIC_CONFIG", str(default_critics))
            ).resolve(),
            telegram_token=values.get("TELEGRAM_BOT_TOKEN"),
            allowed_user_id=int(values.get("ALLOWED_USER_ID", "0")),
            telegram_default_agent=(
                values.get("VIRTUOSO_TELEGRAM_DEFAULT_AGENT") or None
            ),
            telegram_notifications=_boolean(
                values.get("VIRTUOSO_TELEGRAM_NOTIFICATIONS", "false")
            ),
        )
