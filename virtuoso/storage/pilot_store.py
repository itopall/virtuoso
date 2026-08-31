"""Small durable store for local pilot evidence and maintenance state."""

import grp
import json
import os
from pathlib import Path
from typing import Optional

from virtuoso.core.pilot import (
    BackupVerificationRecord,
    DeploymentIdentity,
    MaintenanceState,
)

from .filesystem import atomic_create_json, atomic_write_json
from .locking import FileLock


class PilotStateStore:
    def __init__(
        self, projects_root: Path, *, reader_group: Optional[str] = None
    ) -> None:
        self.root = Path(projects_root) / ".virtuoso" / "pilot"
        self.deployment_path = self.root / "deployment.json"
        self.maintenance_path = self.root / "maintenance.json"
        self.verifications_dir = self.root / "backup-verifications"
        self.latest_verification_path = self.root / "latest-backup-verification.json"
        self.lock_path = self.root / "pilot.lock"
        try:
            self.reader_gid = (
                grp.getgrnam(reader_group).gr_gid
                if reader_group is not None
                else None
            )
        except KeyError as error:
            raise ValueError("pilot_state_reader_group_missing") from error

    def lock(self, operation: str):
        return FileLock(
            self.lock_path,
            owner=f"pilot:{operation}",
            timeout_seconds=5,
            stale_after_seconds=300,
        )

    def write_deployment(self, record: DeploymentIdentity) -> None:
        atomic_write_json(self.deployment_path, record.to_dict())

    def deployment(self):
        if not self.deployment_path.exists():
            return None
        return DeploymentIdentity.from_dict(json.loads(self.deployment_path.read_text(encoding="utf-8")))

    def maintenance(self):
        if not self.maintenance_path.exists():
            return None
        return MaintenanceState.from_dict(json.loads(self.maintenance_path.read_text(encoding="utf-8")))

    def write_maintenance(self, record: MaintenanceState) -> None:
        atomic_write_json(self.maintenance_path, record.to_dict())
        self._publish_maintenance_file()

    def _publish_maintenance_file(self) -> None:
        if self.reader_gid is None:
            return
        path = self.maintenance_path
        if path.is_symlink() or not path.is_file():
            raise ValueError("pilot_maintenance_file_invalid")
        os.chown(path, -1, self.reader_gid, follow_symlinks=False)
        os.chmod(path, 0o640, follow_symlinks=False)

    def record_verification(self, record: BackupVerificationRecord) -> None:
        path = self.verifications_dir / f"{record.event_id}.json"
        if not atomic_create_json(path, record.to_dict()):
            existing = BackupVerificationRecord.from_dict(json.loads(path.read_text(encoding="utf-8")))
            if existing != record:
                raise ValueError("backup_verification_event_collision")
        atomic_write_json(self.latest_verification_path, record.to_dict())

    def latest_verification(self):
        if not self.latest_verification_path.exists():
            return None
        return BackupVerificationRecord.from_dict(
            json.loads(self.latest_verification_path.read_text(encoding="utf-8"))
        )
