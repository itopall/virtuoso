"""Environment-backed application settings with safe local defaults."""

import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional


class ConfigurationError(ValueError):
    pass


def _boolean(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ConfigurationError(f"Invalid boolean value: {value!r}")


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
    max_upload_bytes: int = 10 * 1024 * 1024
    telegram_token: Optional[str] = field(default=None, repr=False)
    allowed_user_id: int = 0

    def __post_init__(self) -> None:
        if self.web_port <= 0 or self.web_port > 65535:
            raise ConfigurationError("Web port must be between 1 and 65535")
        if self.max_upload_bytes <= 0:
            raise ConfigurationError("Upload limit must be positive")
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
            allow_external_web=_boolean(
                values.get("VIRTUOSO_ALLOW_EXTERNAL_WEB", "false")
            ),
            max_upload_bytes=int(
                values.get("VIRTUOSO_MAX_UPLOAD_BYTES", str(10 * 1024 * 1024))
            ),
            telegram_token=values.get("TELEGRAM_BOT_TOKEN"),
            allowed_user_id=int(values.get("ALLOWED_USER_ID", "0")),
        )
