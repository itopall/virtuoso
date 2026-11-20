"""Discover and validate script plugins without hard-coded plugin names."""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Protocol

from virtuoso.core.events import EventDispatcher
from virtuoso.core.models import Event

MAX_SCRIPT_ERROR_STDERR_CHARS = 500


def _format_script_failure(
    name: str,
    error_type: Optional[str],
    stderr: Optional[str],
) -> str:
    cleaned = (stderr or "").replace("\x00", "").strip()
    if len(cleaned) > MAX_SCRIPT_ERROR_STDERR_CHARS:
        cleaned = f"{cleaned[:MAX_SCRIPT_ERROR_STDERR_CHARS]}..."
    detail = (
        f"{error_type}: {cleaned}"
        if error_type and cleaned
        else (error_type or cleaned or "unknown_error")
    )
    return f"Script {name} failed: {detail}"


class ManifestError(ValueError):
    pass


@dataclass(frozen=True)
class ScriptManifest:
    name: str
    version: str
    entrypoint: List[str]
    events: List[str]
    timeout_seconds: float
    failure_policy: str
    working_directory: str
    idempotent: bool
    plugin_dir: Path
    inputs: Mapping[str, Any] = field(default_factory=dict)
    outputs: Mapping[str, Any] = field(default_factory=dict)
    permissions: List[str] = field(default_factory=list)

    @classmethod
    def from_file(cls, path: Path) -> "ScriptManifest":
        try:
            with Path(path).open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError) as error:
            raise ManifestError(f"Cannot read manifest {path}: {error}") from error
        if not isinstance(payload, dict):
            raise ManifestError(f"Manifest must be a JSON object: {path}")

        required = {
            "name",
            "version",
            "entrypoint",
            "events",
            "timeout_seconds",
            "failure_policy",
            "working_directory",
            "idempotent",
        }
        missing = sorted(required - payload.keys())
        if missing:
            raise ManifestError(f"Manifest {path} is missing: {', '.join(missing)}")
        if not isinstance(payload["name"], str) or not payload["name"].strip():
            raise ManifestError(f"Manifest name must be a non-empty string: {path}")
        if not isinstance(payload["version"], str) or not payload["version"]:
            raise ManifestError(f"Manifest version must be a string: {path}")
        if not _string_list(payload["entrypoint"]):
            raise ManifestError(f"Manifest entrypoint must be a non-empty argv list: {path}")
        if not _string_list(payload["events"]):
            raise ManifestError(f"Manifest events must be a non-empty string list: {path}")
        if not isinstance(payload["timeout_seconds"], (int, float)) or payload["timeout_seconds"] <= 0:
            raise ManifestError(f"Manifest timeout_seconds must be positive: {path}")
        if payload["failure_policy"] not in {"continue", "fail"}:
            raise ManifestError(f"Manifest failure_policy must be continue or fail: {path}")
        if payload["working_directory"] not in {
            "plugin",
            "project",
            "canonical_project",
            "task_workspace",
            "repository",
        }:
            raise ManifestError(f"Manifest working_directory is invalid: {path}")
        if not isinstance(payload["idempotent"], bool):
            raise ManifestError(f"Manifest idempotent must be boolean: {path}")
        permissions = payload.get("permissions", [])
        if permissions and not _string_list(permissions):
            raise ManifestError(f"Manifest permissions must be a string list: {path}")

        return cls(
            name=payload["name"],
            version=payload["version"],
            entrypoint=list(payload["entrypoint"]),
            events=list(payload["events"]),
            timeout_seconds=float(payload["timeout_seconds"]),
            failure_policy=payload["failure_policy"],
            working_directory=payload["working_directory"],
            idempotent=payload["idempotent"],
            plugin_dir=Path(path).resolve().parent,
            inputs=payload.get("inputs", {}),
            outputs=payload.get("outputs", {}),
            permissions=list(permissions),
        )


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(
        isinstance(item, str) and bool(item) for item in value
    )


class ScriptRegistry:
    def __init__(self, plugin_roots: Iterable[Path]) -> None:
        self.plugin_roots = [Path(path).resolve() for path in plugin_roots]
        self._manifests: Dict[str, ScriptManifest] = {}

    def discover(self) -> Dict[str, ScriptManifest]:
        discovered: Dict[str, ScriptManifest] = {}
        for root in self.plugin_roots:
            if not root.exists():
                continue
            for manifest_path in sorted(root.glob("*/manifest.json")):
                manifest = ScriptManifest.from_file(manifest_path)
                if manifest.name in discovered:
                    previous = discovered[manifest.name].plugin_dir
                    raise ManifestError(
                        f"Duplicate script name {manifest.name!r}: {previous} and {manifest.plugin_dir}"
                    )
                discovered[manifest.name] = manifest
        self._manifests = discovered
        return dict(self._manifests)

    def get(self, name: str) -> ScriptManifest:
        try:
            return self._manifests[name]
        except KeyError as error:
            raise KeyError(f"Unknown script plugin: {name}") from error

    def all(self) -> List[ScriptManifest]:
        return list(self._manifests.values())

    def subscribe_all(
        self,
        dispatcher: EventDispatcher,
        runner: "ScriptRunnerProtocol",
        *,
        project_path: Path,
        repository_path: Path,
    ) -> None:
        for manifest in self._manifests.values():
            for event_name in manifest.events:
                def handler(event: Event, selected: ScriptManifest = manifest):
                    result = runner.run(
                        selected,
                        event,
                        project_path=project_path,
                        repository_path=repository_path,
                    )
                    if not result.success:
                        raise RuntimeError(
                            _format_script_failure(
                                selected.name, result.error_type, result.stderr
                            )
                        )
                    return result

                dispatcher.subscribe(
                    event_name,
                    handler,
                    critical=manifest.failure_policy == "fail",
                    name=f"script:{manifest.name}",
                )


class ScriptRunnerProtocol(Protocol):
    def run(
        self,
        manifest: ScriptManifest,
        event: Event,
        *,
        project_path: Path,
        repository_path: Path,
    ):  # pragma: no cover - structural documentation only
        raise NotImplementedError
