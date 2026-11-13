"""Environment handed to agent processes.

In ``inherit`` mode (the default) agents get the daemon's whole environment,
which is the historical behaviour. In ``allowlist`` mode they get a fresh
environment built only from a few named variables, so the daemon's SSH agent,
display, D-Bus session, loader hooks and Virtuoso/Telegram settings never reach
model-controlled code.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Mapping, Optional, Sequence, Tuple

from virtuoso.process import ProcessRunner

AGENT_ENVIRONMENT_MODES = ("inherit", "allowlist")

# Always copied from the daemon when present (PATH and HOME may be overridden).
BASE_VARIABLES: Tuple[str, ...] = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")

# Never handed to an agent, even when an operator lists them as passthrough.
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
    }
)
DENIED_PREFIXES: Tuple[str, ...] = ("LD_", "PYTHON", "DBUS_", "VIRTUOSO_", "TELEGRAM_")

_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")


def is_denied(name: str) -> bool:
    return name in DENIED_EXACT or name.startswith(DENIED_PREFIXES)


def validate_passthrough(names: Sequence[str]) -> Tuple[str, ...]:
    """Return the names unchanged, or raise ValueError naming the first bad one."""
    result = []
    for name in names:
        if not _NAME.match(name):
            raise ValueError(f"Invalid agent environment variable name: {name!r}")
        if is_denied(name):
            raise ValueError(f"Agent environment variable may not be passed through: {name}")
        if name not in result:
            result.append(name)
    return tuple(result)


@dataclass(frozen=True)
class AgentEnvironmentPolicy:
    mode: str = "inherit"
    passthrough: Tuple[str, ...] = ()
    path: Optional[str] = None
    home: Optional[str] = None

    def __post_init__(self) -> None:
        if self.mode not in AGENT_ENVIRONMENT_MODES:
            raise ValueError(f"Unknown agent environment mode: {self.mode!r}")
        validate_passthrough(self.passthrough)

    @property
    def controlled(self) -> bool:
        return self.mode == "allowlist"

    def build(self, source: Optional[Mapping[str, str]] = None) -> dict:
        """The complete environment for an agent process in allowlist mode."""
        source = os.environ if source is None else source
        environment = {}
        for name in (*BASE_VARIABLES, *self.passthrough):
            if name in source and not is_denied(name):
                environment[name] = source[name]
        if self.path is not None:
            environment["PATH"] = self.path
        if self.home is not None:
            environment["HOME"] = self.home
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
    """The runner agents should use, or None to keep each adapter's default."""
    return EnvironmentControlledProcessRunner(policy) if policy.controlled else None


__all__ = [
    "AGENT_ENVIRONMENT_MODES",
    "AgentEnvironmentPolicy",
    "EnvironmentControlledProcessRunner",
    "agent_process_runner",
    "is_denied",
    "validate_passthrough",
]
