"""Project-scoped coordination storage with legacy-compatible paths."""

import json
import os
import platform
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .filesystem import atomic_create_text
from .audit import append_jsonl
from .locking import FileLock
from .metadata import ensure_metadata


class ProjectBoundaryError(ValueError):
    pass


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


class ProjectStore:
    """Own all well-known paths and initialization for one project."""

    def __init__(
        self, project_path: Path, allowed_root: Optional[Path] = None
    ) -> None:
        self.project_path = Path(project_path).resolve()
        self.allowed_root = Path(allowed_root).resolve() if allowed_root else None
        if self.allowed_root and not _is_within(self.project_path, self.allowed_root):
            raise ProjectBoundaryError(
                f"Project path is outside allowed root: {self.project_path}"
            )

        self.ai_dir = self.project_path / ".ai"
        self.context_path = self.ai_dir / "CONTEXT.md"
        self.conventions_path = self.ai_dir / "conventions.md"
        self.handoff_path = self.ai_dir / "handoff.md"
        self.log_path = self.ai_dir / "log.jsonl"
        self.tasks_dir = self.ai_dir / "tasks"
        self.assets_dir = self.ai_dir / "assets"
        self.decisions_dir = self.ai_dir / "decisions"
        self.outbox_dir = self.ai_dir / "outbox"
        self.meta_path = self.ai_dir / "meta.json"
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
        """Durable `.ai` files, excluding uploads and ephemeral locks."""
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
        for directory in (self.tasks_dir, self.assets_dir, self.decisions_dir):
            directory.mkdir(parents=True, exist_ok=True)

        today = datetime.now().strftime("%Y-%m-%d")
        templates = {
            self.context_path: (
                f"# {self.project_name} - Proje Bağlamı\n\n"
                f"## Amaç\n\n{self.project_name} projesinin amaç ve kapsamı burada tutulur.\n\n"
                "## Mevcut Durum\n\n- **Durum:** Yeni Başlatıldı\n"
                f"- **Oluşturulma Tarihi:** {today}\n\n"
                "## Modüller ve Bileşenler\n\nHenüz tanımlanmadı.\n"
            ),
            self.conventions_path: (
                "# Geliştirme Kuralları\n\n"
                "## Kod Standartları\n\n"
                "- Okunabilir, test edilebilir ve küçük değişiklikler yapın.\n"
                "- Projenin mevcut biçimlendirme ve adlandırma kurallarını izleyin.\n"
                "- Değişikliklerle birlikte ilgili testleri güncelleyin.\n\n"
                "## Commit Kuralları\n\n"
                "- Her commit tek bir mantıksal değişiklik içermelidir.\n"
                "- Açıklayıcı ve emir kipinde commit mesajları kullanın.\n"
                "- Gizli bilgi, üretilmiş dosya veya gereksiz çıktıları commit etmeyin.\n"
            ),
            self.handoff_path: (
                "# Ajan Devir Teslimi\n\n"
                "## Son Yapılan İşler\n\nHenüz tamamlanan bir iş yok.\n\n"
                "## Devir Notları\n\nYeni görev için proje bağlamını ve kuralları inceleyin.\n"
            ),
        }
        for path, content in templates.items():
            atomic_create_text(path, content)

        if not self.log_path.exists():
            payload = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "event": "PROJECT_INIT",
            }
            atomic_create_text(
                self.log_path,
                json.dumps(payload, ensure_ascii=False) + "\n",
            )
        ensure_metadata(self.project_path)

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
