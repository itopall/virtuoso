"""Durable records and exclusive coordination for pilot deployments."""

from __future__ import annotations

import grp
import json
import os
from pathlib import Path
from typing import Mapping, Optional

from .filesystem import atomic_create_json, atomic_write_json
from .locking import FileLock


class PilotDeploymentStore:
    def __init__(
        self,
        projects_root: Path,
        *,
        lock_root: Path,
        reader_group: Optional[str] = None,
    ) -> None:
        self.root = Path(projects_root) / ".virtuoso" / "pilot"
        self.deployments_root = self.root / "deployments"
        requested_lock_root = Path(lock_root).absolute()
        if (
            requested_lock_root == Path("/")
            or ".." in requested_lock_root.parts
            or requested_lock_root.is_symlink()
        ):
            raise ValueError("pilot_deployment_lock_root_invalid")
        self.lock_root = requested_lock_root
        self.lock_path = self.lock_root / ".virtuoso-deployment.lock"
        self.reader_gid = None
        if reader_group is not None:
            try:
                self.reader_gid = grp.getgrnam(reader_group).gr_gid
            except KeyError as error:
                raise ValueError("pilot_deployment_reader_group_missing") from error

    def lock(self, owner: str, *, timeout_seconds: float = 0.0) -> FileLock:
        if not self.lock_root.is_dir() or self.lock_root.is_symlink():
            raise ValueError("pilot_deployment_lock_root_invalid")
        if self.lock_root.resolve(strict=True) != self.lock_root:
            raise ValueError("pilot_deployment_lock_root_invalid")
        metadata = self.lock_root.stat()
        if os.geteuid() == 0 and (
            metadata.st_uid != 0 or metadata.st_mode & 0o022
        ):
            raise ValueError("pilot_deployment_lock_root_not_root_controlled")
        return FileLock(
            self.lock_path,
            owner=f"pilot-deployment:{owner}",
            timeout_seconds=timeout_seconds,
            stale_after_seconds=3600,
        )

    def create(self, transaction: Mapping[str, object]) -> dict:
        record = dict(transaction)
        path = self._path(str(record.get("transaction_id", "")))
        self._publish_directory(self.deployments_root)
        if not atomic_create_json(path, record):
            raise ValueError("pilot_deployment_transaction_exists")
        self._publish_file(path)
        return record

    def write(self, transaction: Mapping[str, object]) -> dict:
        record = dict(transaction)
        path = self._path(str(record.get("transaction_id", "")))
        if not path.is_file() or path.is_symlink():
            raise ValueError("pilot_deployment_transaction_missing")
        atomic_write_json(path, record)
        self._publish_file(path)
        return record

    def get(self, transaction_id: str) -> dict:
        return json.loads(self._path(transaction_id).read_text(encoding="utf-8"))

    def _path(self, transaction_id: str) -> Path:
        if not transaction_id.startswith("deployment_") or not all(
            item.isalnum() or item in "_.-" for item in transaction_id
        ):
            raise ValueError("pilot_deployment_transaction_id_invalid")
        path = self.deployments_root / f"{transaction_id}.json"
        if path.parent != self.deployments_root:
            raise ValueError("pilot_deployment_transaction_path_invalid")
        return path

    def _publish_directory(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or not path.is_dir():
            raise ValueError("pilot_deployment_directory_invalid")
        if self.reader_gid is not None:
            os.chown(path, -1, self.reader_gid, follow_symlinks=False)
            os.chmod(path, 0o750, follow_symlinks=False)

    def _publish_file(self, path: Path) -> None:
        if path.is_symlink() or not path.is_file():
            raise ValueError("pilot_deployment_file_invalid")
        if self.reader_gid is not None:
            os.chown(path, -1, self.reader_gid, follow_symlinks=False)
            os.chmod(path, 0o640, follow_symlinks=False)
