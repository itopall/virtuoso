"""Project-authored inputs and external durable coordination state."""

import hashlib
import json
import os
import platform
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .filesystem import atomic_copy_file, atomic_create_json, atomic_create_text
from .audit import append_jsonl
from .locking import FileLock
from .metadata import ensure_metadata


class ProjectBoundaryError(ValueError):
    pass


class LegacyStateConflictError(ProjectBoundaryError):
    pass


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


class ProjectStore:
    """Own all well-known paths and initialization for one project."""

    LEGACY_RUNTIME_NAMES = (
        "assets",
        "cleanup",
        "decisions",
        "goals",
        "operations",
        "outbox",
        "policy",
        "remote-delivery",
        "tasks",
        "audit.jsonl",
        "handoff.md",
        "log.jsonl",
        "meta.json",
    )

    def __init__(
        self, project_path: Path, allowed_root: Optional[Path] = None
    ) -> None:
        self.project_path = Path(project_path).resolve()
        self.allowed_root = Path(allowed_root).resolve() if allowed_root else None
        if self.allowed_root and not _is_within(self.project_path, self.allowed_root):
            raise ProjectBoundaryError(
                f"Project path is outside allowed root: {self.project_path}"
            )

        projects_root = self.allowed_root or self.project_path.parent.resolve()
        if self.project_path.name == ".virtuoso":
            raise ProjectBoundaryError("Reserved project name: '.virtuoso'")
        self.project_ai_dir = self.project_path / ".ai"
        self.state_dir = projects_root / ".virtuoso" / "projects" / self.project_name
        self._validate_state_boundary(projects_root)

        # ai_dir remains a compatibility alias for stores that historically
        # received the mutable <project>/.ai root.
        self.ai_dir = self.state_dir
        self.context_path = self.project_ai_dir / "CONTEXT.md"
        self.conventions_path = self.project_ai_dir / "conventions.md"
        self.project_handoff_path = self.project_ai_dir / "handoff.md"
        self.handoff_path = self.state_dir / "handoff.md"
        self.log_path = self.state_dir / "log.jsonl"
        self.tasks_dir = self.state_dir / "tasks"
        self.assets_dir = self.state_dir / "assets"
        self.decisions_dir = self.state_dir / "decisions"
        self.outbox_dir = self.state_dir / "outbox"
        self.meta_path = self.state_dir / "meta.json"
        self.legacy_adoption_path = self.state_dir / "legacy-adoption.json"
        self.initialize()

    @property
    def project_name(self) -> str:
        return self.project_path.name or "project"

    @classmethod
    def from_name(cls, projects_root: Path, project_name: str) -> "ProjectStore":
        if not project_name or Path(project_name).name != project_name:
            raise ProjectBoundaryError(f"Invalid project name: {project_name!r}")
        return cls(Path(projects_root) / project_name, allowed_root=projects_root)

    def resolve_asset(self, filename: str) -> Path:
        if not filename or Path(filename).name != filename:
            raise ProjectBoundaryError(f"Invalid asset filename: {filename!r}")
        path = (self.assets_dir / filename).resolve()
        if not _is_within(path, self.assets_dir.resolve()):
            raise ProjectBoundaryError(f"Asset path escapes project: {filename!r}")
        return path

    def coordination_snapshot_paths(self):
        """Durable state files, excluding uploads and ephemeral locks."""
        excluded_roots = {self.assets_dir.resolve(), (self.ai_dir / "locks").resolve()}
        paths = []
        for path in self.ai_dir.rglob("*"):
            if not path.is_file() or path.name.endswith(".tmp"):
                continue
            resolved = path.resolve()
            if any(root == resolved or root in resolved.parents for root in excluded_roots):
                continue
            paths.append(resolved)
        return sorted(paths)

    def initialize(self) -> None:
        self.project_path.mkdir(parents=True, exist_ok=True)
        self._ensure_directory(self.project_ai_dir)
        self._ensure_directory(self.state_dir)
        self._adopt_legacy_state()
        for directory in (self.tasks_dir, self.assets_dir, self.decisions_dir):
            self._ensure_directory(directory)

        atomic_create_text(self.handoff_path, self.default_handoff())

        if not self.log_path.exists():
            payload = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "event": "PROJECT_INIT",
            }
            atomic_create_text(
                self.log_path,
                json.dumps(payload, ensure_ascii=False) + "\n",
            )
        ensure_metadata(self.project_path, self.state_dir)

    def read_context(self) -> str:
        return self._read_authored(self.context_path, self.default_context())

    def read_conventions(self) -> str:
        return self._read_authored(self.conventions_path, self.default_conventions())

    def read_handoff(self) -> str:
        try:
            return self.handoff_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return self.default_handoff()

    def runtime_reference(self, path: Path) -> str:
        resolved = Path(path).resolve()
        try:
            relative = resolved.relative_to(self.state_dir.resolve())
        except ValueError as error:
            raise ProjectBoundaryError("Runtime record is outside project state") from error
        return f".virtuoso/projects/{self.project_name}/{relative.as_posix()}"

    def legacy_state_diagnostics(self) -> dict:
        transient = []
        if self.project_ai_dir.is_dir():
            transient = sorted(
                path.name
                for path in self.project_ai_dir.glob(".*.tmp")
                if path.is_file() or path.is_symlink()
            )
        adopted = self.legacy_adoption_path.is_file()
        return {
            "legacy_runtime_present": any(
                (self.project_ai_dir / name).exists()
                for name in self.LEGACY_RUNTIME_NAMES
            ),
            "adopted": adopted,
            "transient_paths": transient,
        }

    def default_context(self) -> str:
        today = datetime.now().strftime("%Y-%m-%d")
        return (
            f"# {self.project_name} - Proje Bağlamı\n\n"
            f"## Amaç\n\n{self.project_name} projesinin amaç ve kapsamı burada tutulur.\n\n"
            "## Mevcut Durum\n\n- **Durum:** Yeni Başlatıldı\n"
            f"- **Oluşturulma Tarihi:** {today}\n\n"
            "## Modüller ve Bileşenler\n\nHenüz tanımlanmadı.\n"
        )

    @staticmethod
    def default_conventions() -> str:
        return (
            "# Geliştirme Kuralları\n\n"
            "## Kod Standartları\n\n"
            "- Okunabilir, test edilebilir ve küçük değişiklikler yapın.\n"
            "- Projenin mevcut biçimlendirme ve adlandırma kurallarını izleyin.\n"
            "- Değişikliklerle birlikte ilgili testleri güncelleyin.\n\n"
            "## Commit Kuralları\n\n"
            "- Her commit tek bir mantıksal değişiklik içermelidir.\n"
            "- Açıklayıcı ve emir kipinde commit mesajları kullanın.\n"
            "- Gizli bilgi, üretilmiş dosya veya gereksiz çıktıları commit etmeyin.\n"
        )

    @staticmethod
    def default_handoff() -> str:
        return (
            "# Ajan Devir Teslimi\n\n"
            "## Son Yapılan İşler\n\nHenüz tamamlanan bir iş yok.\n\n"
            "## Devir Notları\n\nYeni görev için proje bağlamını ve kuralları inceleyin.\n"
        )

    def _read_authored(self, path: Path, default: str) -> str:
        if path.is_symlink():
            raise ProjectBoundaryError(f"Project-authored path is a symlink: {path}")
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return default

    def _validate_state_boundary(self, projects_root: Path) -> None:
        candidate = self.state_dir
        try:
            candidate.resolve().relative_to(projects_root.resolve())
        except ValueError as error:
            raise ProjectBoundaryError("Project state path escapes projects root") from error
        current = projects_root.resolve()
        for component in (".virtuoso", "projects", self.project_name):
            current = current / component
            if current.is_symlink():
                raise ProjectBoundaryError(f"Project state path is a symlink: {current}")

    @staticmethod
    def _ensure_directory(path: Path) -> None:
        path = Path(path)
        if path.is_symlink():
            raise ProjectBoundaryError(f"State directory is a symlink: {path}")
        path.mkdir(parents=True, exist_ok=True, mode=0o750)
        if not path.is_dir() or path.is_symlink():
            raise ProjectBoundaryError(f"State directory is invalid: {path}")

    def _adopt_legacy_state(self) -> None:
        sources = [
            self.project_ai_dir / name
            for name in self.LEGACY_RUNTIME_NAMES
            if (self.project_ai_dir / name).exists()
            or (self.project_ai_dir / name).is_symlink()
        ]
        if not sources:
            return
        lock = FileLock(
            self.state_dir / "locks" / "legacy-adoption.lock",
            owner="legacy-state-adoption",
            timeout_seconds=5,
            stale_after_seconds=300,
        )
        with lock:
            if self.legacy_adoption_path.exists():
                try:
                    payload = json.loads(
                        self.legacy_adoption_path.read_text(encoding="utf-8")
                    )
                except (OSError, json.JSONDecodeError) as error:
                    raise LegacyStateConflictError(
                        "legacy_state_adoption_manifest_invalid"
                    ) from error
                if payload.get("schema_version") != 1 or (
                    payload.get("project") != self.project_name
                ):
                    raise LegacyStateConflictError(
                        "legacy_state_adoption_manifest_mismatch"
                    )
                return
            adopted = []
            ignored = []
            for source in sources:
                if source.is_symlink():
                    raise ProjectBoundaryError(
                        f"Legacy state path is a symlink: {source}"
                    )
                if source.is_dir():
                    for root, directories, files in os.walk(
                        source, topdown=True, followlinks=False
                    ):
                        root_path = Path(root)
                        directories[:] = sorted(
                            name for name in directories if name != "locks"
                        )
                        for name in directories:
                            if (root_path / name).is_symlink():
                                raise ProjectBoundaryError(
                                    f"Legacy state path is a symlink: {root_path / name}"
                                )
                        for name in sorted(files):
                            path = root_path / name
                            relative = path.relative_to(self.project_ai_dir)
                            if path.is_symlink():
                                raise ProjectBoundaryError(
                                    f"Legacy state path is a symlink: {path}"
                                )
                            if name.endswith(".tmp") or name.endswith(".lock"):
                                ignored.append(relative.as_posix())
                                continue
                            self._adopt_file(path, relative, adopted)
                elif source.is_file():
                    self._adopt_file(
                        source, source.relative_to(self.project_ai_dir), adopted
                    )
                else:
                    raise ProjectBoundaryError(
                        f"Legacy state path is not regular: {source}"
                    )
            manifest = {
                "schema_version": 1,
                "project": self.project_name,
                "source": ".ai",
                "destination": f".virtuoso/projects/{self.project_name}",
                "adopted": adopted,
                "ignored_transient": sorted(ignored),
            }
            if not atomic_create_json(self.legacy_adoption_path, manifest):
                raise LegacyStateConflictError("legacy_state_adoption_manifest_collision")

    def _adopt_file(self, source: Path, relative: Path, adopted: list) -> None:
        destination = (self.state_dir / relative).resolve()
        try:
            destination.relative_to(self.state_dir.resolve())
        except ValueError as error:
            raise ProjectBoundaryError("Legacy state destination escapes root") from error
        digest = self._sha256(source)
        if destination.exists():
            if destination.is_symlink() or not destination.is_file():
                raise LegacyStateConflictError(
                    f"legacy_state_target_invalid:{relative.as_posix()}"
                )
            if self._sha256(destination) != digest:
                raise LegacyStateConflictError(
                    f"legacy_state_conflict:{relative.as_posix()}"
                )
        elif not atomic_copy_file(source, destination):
            if not destination.is_file() or self._sha256(destination) != digest:
                raise LegacyStateConflictError(
                    f"legacy_state_conflict:{relative.as_posix()}"
                )
        adopted.append({"path": relative.as_posix(), "sha256": digest})

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with Path(path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def log_action(self, agent_name: str, action: str, status: str) -> None:
        payload = {
            "schema_version": 1,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": "agent.action",
            "project": self.project_name,
            "task_id": None,
            "agent": agent_name,
            "status": status,
            "payload": {"action": action, "os": platform.system()},
        }
        append_jsonl(
            self.log_path,
            payload,
            lock_path=self.ai_dir / "locks" / "audit.lock",
        )

    def update_handoff(self, agent_name: str, summary: str) -> None:
        content = (
            f"\n\n## [{datetime.now().strftime('%Y-%m-%d %H:%M')}] "
            f"[{platform.system()}] {agent_name}\n{summary}\n"
        )
        with FileLock(
            self.ai_dir / "locks" / "handoff.lock",
            owner="handoff",
            timeout_seconds=5,
            stale_after_seconds=300,
        ):
            descriptor = os.open(
                str(self.handoff_path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600
            )
            try:
                encoded = content.encode("utf-8")
                written = os.write(descriptor, encoded)
                if written != len(encoded):
                    raise OSError("Partial handoff write")
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
