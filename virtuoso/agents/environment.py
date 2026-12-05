"""Environment handed to agent processes (P0a, tightened in P0.2).

Agent CLIs (Codex, Claude Code, Antigravity) run model-controlled code, so they
must never inherit the daemon's environment by accident. The default mode is
``allowlist``: every agent spawn gets a fresh environment (``env -i``
semantics) built only from

* the base variables ``PATH``, ``HOME``, ``LANG``, ``LC_ALL``, ``TMPDIR``
  (``PATH``/``HOME`` may be overridden by the operator; both are required),
* operator-named ``passthrough`` variables that are not denied,
* an operator-configured network proxy (never the daemon's own proxy
  variables), and
* credentials for exactly one agent kind, named by the operator per kind and
  taken from the daemon environment only at execution time.

Credentials are never passed to version or contract probes, never to a
different agent kind, and their values are never placed in error messages.

``insecure-legacy-inherit`` restores the historical whole-environment
inheritance. It exists only for compatibility, is never the default and is
reported as insecure in the settings summary and startup log.

Everything here is decided by daemon code and operator configuration. Nothing
an agent produces (task output, delegation manifests, workspace files) is read
when building an agent environment, so agent-controlled input cannot widen it.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, Mapping, Optional, Sequence, Tuple

from virtuoso.process import ProcessRunner

ALLOWLIST_MODE = "allowlist"
LEGACY_INHERIT_MODE = "insecure-legacy-inherit"
AGENT_ENVIRONMENT_MODES = (ALLOWLIST_MODE, LEGACY_INHERIT_MODE)

# Always copied from the daemon when present (PATH and HOME may be overridden).
BASE_VARIABLES: Tuple[str, ...] = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")
REQUIRED_VARIABLES: Tuple[str, ...] = ("PATH", "HOME")

# Never present in an agent environment, whatever the source.
DENIED_EXACT = frozenset(
    {
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
        "DISPLAY",
        "XAUTHORITY",
        "WAYLAND_DISPLAY",
        "XDG_RUNTIME_DIR",
        "NODE_OPTIONS",
        "NODE_PATH",
        "ALLOWED_USER_ID",
        "BASH_ENV",
        "ENV",
        "PERL5LIB",
        "PERL5OPT",
        "PERLLIB",
        "RUBYLIB",
        "RUBYOPT",
        "JAVA_TOOL_OPTIONS",
        "_JAVA_OPTIONS",
        "GCONV_PATH",
        "PROMPT_COMMAND",
        "CLAUDE_CODE_MESSAGING_TOKEN",
    }
)
DENIED_PREFIXES: Tuple[str, ...] = (
    "LD_", "PYTHON", "DBUS_", "VIRTUOSO_", "TELEGRAM_", "SSH_", "GIT_", "BASH_FUNC_",
)

# Agent-kind credentials. Each name belongs to exactly one kind; a kind only
# ever receives its own names, and only when the operator configured them.
CREDENTIAL_VARIABLES: Dict[str, Tuple[str, ...]] = {
    "claude": (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_OAUTH_TOKEN",
    ),
    "codex": (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "CODEX_HOME",
    ),
    # agy reads only HOME; AGY_HOME is Virtuoso's: the separate file-login
    # home its run homes copy the token from (virtuoso/agent_home.py, #207).
    "agy": (
        "AGY_HOME",
    ),
}

PROXY_VARIABLES: Tuple[str, ...] = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY", "NO_PROXY",
)

# Names that may not be listed as generic passthrough: credentials and proxies
# have their own narrow mechanisms, and anything that looks like a secret must
# not slip through a generic list.
_PASSTHROUGH_DENIED_PREFIXES: Tuple[str, ...] = (
    "ANTHROPIC_", "CLAUDE_", "OPENAI_", "CODEX_", "GEMINI_", "GOOGLE_", "AWS_",
    "AZURE_", "GH_", "GITHUB_", "NPM_CONFIG_", "XDG_",
)
_PASSTHROUGH_DENIED_SUFFIXES: Tuple[str, ...] = (
    "_TOKEN", "_KEY", "_SECRET", "_PASSWORD", "_CREDENTIALS", "_PROXY",
)

_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_PROXY_URL = re.compile(r"^https?://[^\s]+$")
_NO_PROXY = re.compile(r"^[A-Za-z0-9.,:*\-\[\]/]+$")


def _check_credential_table() -> None:
    seen = set()
    for names in CREDENTIAL_VARIABLES.values():
        for name in names:
            if name in seen or is_denied(name):
                raise AssertionError(f"Credential table is not disjoint: {name}")
            seen.add(name)


class AgentEnvironmentError(ValueError):
    """An agent environment cannot be built; the agent must not be started.

    Messages name variables, never their values.
    """


def is_denied(name: str) -> bool:
    """True for names that may never appear in an agent environment."""
    return name in DENIED_EXACT or name.startswith(DENIED_PREFIXES)


def is_passthrough_denied(name: str) -> bool:
    """True for names that may not be configured as generic passthrough."""
    upper = name.upper()
    return (
        is_denied(name)
        or upper in PROXY_VARIABLES
        or any(upper in names for names in CREDENTIAL_VARIABLES.values())
        or upper.startswith(_PASSTHROUGH_DENIED_PREFIXES)
        or upper.endswith(_PASSTHROUGH_DENIED_SUFFIXES)
    )


def validate_passthrough(names: Sequence[str]) -> Tuple[str, ...]:
    """Return the names de-duplicated, or raise ValueError naming the first bad one."""
    result = []
    for name in names:
        if not isinstance(name, str) or not _NAME.match(name):
            raise ValueError(f"Invalid agent environment variable name: {name!r}")
        if is_passthrough_denied(name):
            raise ValueError(f"Agent environment variable may not be passed through: {name}")
        if name not in result:
            result.append(name)
    return tuple(result)


def validate_credentials(
    credentials: Iterable[Tuple[str, Sequence[str]]],
) -> Tuple[Tuple[str, Tuple[str, ...]], ...]:
    """Normalise ``(kind, names)`` pairs; every name must belong to that kind."""
    result: Dict[str, Tuple[str, ...]] = {}
    for kind, names in credentials:
        if kind not in CREDENTIAL_VARIABLES:
            raise ValueError(f"Unknown agent credential kind: {kind!r}")
        if kind in result:
            raise ValueError(f"Agent credential kind configured twice: {kind}")
        allowed = CREDENTIAL_VARIABLES[kind]
        unique = []
        for name in names:
            if name not in allowed:
                raise ValueError(f"Credential {name!r} is not allowed for agent kind {kind}")
            if name not in unique:
                unique.append(name)
        if unique:
            result[kind] = tuple(unique)
    return tuple(sorted(result.items()))


@dataclass(frozen=True)
class AgentEnvironmentPolicy:
    mode: str = ALLOWLIST_MODE
    passthrough: Tuple[str, ...] = ()
    path: Optional[str] = None
    home: Optional[str] = None
    proxy: Optional[str] = field(default=None, repr=False)
    no_proxy: Optional[str] = None
    credentials: Tuple[Tuple[str, Tuple[str, ...]], ...] = ()
    # Where agent CLIs get one fresh home per execution (virtuoso.agent_home);
    # None runs them in HOME itself.
    run_homes_root: Optional[str] = None

    def __post_init__(self) -> None:
        if self.mode == "inherit":
            raise ValueError(
                "Agent environment mode 'inherit' was removed; the default is "
                f"'{ALLOWLIST_MODE}', and '{LEGACY_INHERIT_MODE}' must be named explicitly"
            )
        if self.mode not in AGENT_ENVIRONMENT_MODES:
            raise ValueError(f"Unknown agent environment mode: {self.mode!r}")
        object.__setattr__(self, "passthrough", validate_passthrough(self.passthrough))
        object.__setattr__(self, "credentials", validate_credentials(self.credentials))
        if not self.controlled and (
            self.passthrough or self.path is not None or self.home is not None
            or self.proxy is not None or self.no_proxy is not None or self.credentials
            or self.run_homes_root is not None
        ):
            raise ValueError(
                f"Agent environment settings require mode '{ALLOWLIST_MODE}'"
            )
        if self.path is not None and not self.path.strip():
            raise ValueError("Agent PATH override must not be empty")
        if self.home is not None and not os.path.isabs(self.home):
            raise ValueError("Agent HOME override must be absolute")
        if self.run_homes_root is not None and not os.path.isabs(self.run_homes_root):
            raise ValueError("Agent run homes root must be absolute")
        if self.proxy is not None and not _PROXY_URL.match(self.proxy):
            # Do not echo the value: a proxy URL may embed credentials.
            raise ValueError("Agent proxy must be an http(s) URL without whitespace")
        if self.no_proxy is not None and not _NO_PROXY.match(self.no_proxy):
            raise ValueError("Agent no-proxy list contains invalid characters")

    @property
    def controlled(self) -> bool:
        return self.mode == ALLOWLIST_MODE

    @property
    def insecure(self) -> bool:
        return self.mode == LEGACY_INHERIT_MODE

    def credential_names(self, kind: Optional[str]) -> Tuple[str, ...]:
        return dict(self.credentials).get(kind, ()) if kind else ()

    def build(self, source: Optional[Mapping[str, str]] = None) -> dict:
        """The base agent environment (no credentials) in allowlist mode."""
        source = os.environ if source is None else source
        environment = {}
        for name in (*BASE_VARIABLES, *self.passthrough):
            if name in source and not is_denied(name):
                environment[name] = source[name]
        if self.path is not None:
            environment["PATH"] = self.path
        if self.home is not None:
            environment["HOME"] = self.home
        if self.proxy is not None:
            for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                environment[name] = self.proxy
        if self.no_proxy is not None:
            environment["NO_PROXY"] = environment["no_proxy"] = self.no_proxy
        return environment

    def build_for_agent(
        self,
        kind: Optional[str],
        *,
        include_credentials: bool,
        source: Optional[Mapping[str, str]] = None,
    ) -> Optional[dict]:
        """The complete environment for one agent spawn, or None to inherit.

        ``None`` is only returned in the insecure legacy mode. In allowlist
        mode a missing required variable or configured credential raises
        :class:`AgentEnvironmentError` so the agent is never started with a
        partial environment.
        """
        if not self.controlled:
            return None
        source = os.environ if source is None else source
        environment = self.build(source)
        missing = [name for name in REQUIRED_VARIABLES if not environment.get(name)]
        if missing:
            raise AgentEnvironmentError(
                "Agent environment is missing required variables: " + ", ".join(missing)
            )
        if include_credentials:
            names = self.credential_names(kind)
            absent = [name for name in names if not source.get(name)]
            if absent:
                raise AgentEnvironmentError(
                    f"Configured {kind} credentials are not set: " + ", ".join(absent)
                )
            for name in names:
                environment[name] = source[name]
        leaked = sorted(name for name in environment if is_denied(name))
        if leaked:  # Defense in depth; build() already filters these.
            raise AgentEnvironmentError("Denied variables in agent environment: " + ", ".join(leaked))
        return environment


class EnvironmentControlledProcessRunner(ProcessRunner):
    """A ProcessRunner that never lets a caller inherit the daemon environment."""

    def __init__(self, policy: AgentEnvironmentPolicy, source: Optional[Mapping[str, str]] = None):
        if not policy.controlled:
            raise ValueError("EnvironmentControlledProcessRunner requires allowlist mode")
        self.policy = policy
        self._source = source

    def run(self, argv, *, environment=None, inherit_environment=True, **kwargs):
        built = self.policy.build(self._source)
        if environment:
            for name in environment:
                if is_denied(name):
                    raise ValueError(f"Agent environment variable is denied: {name}")
            built.update(environment)
        return super().run(argv, environment=built, inherit_environment=False, **kwargs)


def agent_process_runner(policy: AgentEnvironmentPolicy) -> Optional[ProcessRunner]:
    """A runner that enforces ``policy`` even for callers that pass no environment."""
    return EnvironmentControlledProcessRunner(policy) if policy.controlled else None


_check_credential_table()

__all__ = [
    "AGENT_ENVIRONMENT_MODES",
    "ALLOWLIST_MODE",
    "CREDENTIAL_VARIABLES",
    "LEGACY_INHERIT_MODE",
    "AgentEnvironmentError",
    "AgentEnvironmentPolicy",
    "EnvironmentControlledProcessRunner",
    "agent_process_runner",
    "is_denied",
    "is_passthrough_denied",
    "validate_credentials",
    "validate_passthrough",
]
