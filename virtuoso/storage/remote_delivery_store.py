"""Immutable-source project storage for remote deliveries and PR records."""

import json
from pathlib import Path

from virtuoso.core.remote_delivery import (
    PullRequestRecord,
    PullRequestStatus,
    RemoteDeliveryRecord,
    RemoteDeliveryStatus,
    RemoteCancellationRecord,
)
from virtuoso.storage.filesystem import atomic_create_json, atomic_write_json
from virtuoso.storage.locking import FileLock
from virtuoso.storage.project_store import ProjectBoundaryError
from virtuoso.storage.task_store import StorageIssue


class RemoteDeliveryStore:
    DELIVERY_TRANSITIONS = {
        RemoteDeliveryStatus.PROPOSED: {RemoteDeliveryStatus.CHECKING, RemoteDeliveryStatus.CANCELLED},
        RemoteDeliveryStatus.CHECKING: {RemoteDeliveryStatus.READY, RemoteDeliveryStatus.FAILED},
        RemoteDeliveryStatus.READY: {RemoteDeliveryStatus.CHECKING, RemoteDeliveryStatus.AUTHORIZED, RemoteDeliveryStatus.CANCELLED},
        RemoteDeliveryStatus.FAILED: {RemoteDeliveryStatus.CHECKING, RemoteDeliveryStatus.CANCELLED},
        RemoteDeliveryStatus.AUTHORIZED: {RemoteDeliveryStatus.PUSHED, RemoteDeliveryStatus.FAILED},
        RemoteDeliveryStatus.PUSHED: set(),
        RemoteDeliveryStatus.CANCELLED: set(),
    }
    PR_TRANSITIONS = {
        PullRequestStatus.PROPOSED: {PullRequestStatus.READY, PullRequestStatus.FAILED, PullRequestStatus.CANCELLED},
        PullRequestStatus.READY: {PullRequestStatus.AUTHORIZED, PullRequestStatus.FAILED, PullRequestStatus.CANCELLED},
        PullRequestStatus.FAILED: {PullRequestStatus.READY, PullRequestStatus.FAILED, PullRequestStatus.CANCELLED},
        PullRequestStatus.AUTHORIZED: {PullRequestStatus.CREATED, PullRequestStatus.FAILED},
        PullRequestStatus.CREATED: set(),
        PullRequestStatus.CANCELLED: set(),
    }
    def __init__(self, project):
        self.project = project
        self.root = project.ai_dir / "remote-delivery"
        self.deliveries_root = self.root / "deliveries"
        self.prs_root = self.root / "pull-requests"
        self.cancellations_root = self.root / "cancellations"

    def create_delivery(self, record):
        path = self._delivery_path(record.delivery_id)
        if atomic_create_json(path, record.to_dict()):
            return record
        existing = self.get_delivery(record.delivery_id)
        if existing != record:
            raise ValueError("remote_delivery_identity_collision")
        return existing

    def update_delivery(self, record):
        with self.lock(record.delivery_id, "update-delivery"):
            return self.update_delivery_locked(record)

    def update_delivery_locked(self, record):
        current = self.get_delivery(record.delivery_id)
        immutable = (
            "project", "subject_type", "source_publish_id", "source_commit",
            "local_target_branch", "local_target_head", "source_provenance",
            "remote_name", "remote_repository", "remote_url",
            "remote_branch", "target_branch", "created_by", "created_at",
        )
        if any(getattr(current, name) != getattr(record, name) for name in immutable):
            raise ValueError("remote_delivery_source_is_immutable")
        if (record.status != current.status
                and record.status not in self.DELIVERY_TRANSITIONS[current.status]):
            raise ValueError("remote_delivery_transition_invalid")
        atomic_write_json(self._delivery_path(record.delivery_id), record.to_dict())
        return record

    def get_delivery(self, delivery_id):
        return RemoteDeliveryRecord.from_dict(self._read(self._delivery_path(delivery_id)))

    def deliveries(self):
        return self._scan(
            self.deliveries_root, "delivery_*.json",
            RemoteDeliveryRecord.from_dict, "remote_delivery",
        )

    def create_pr(self, record):
        path = self._pr_path(record.pr_record_id)
        if atomic_create_json(path, record.to_dict()):
            return record
        existing = self.get_pr(record.pr_record_id)
        if existing != record:
            raise ValueError("remote_pr_identity_collision")
        return existing

    def update_pr(self, record):
        with self.lock(record.pr_record_id, "update-pr"):
            return self.update_pr_locked(record)

    def update_pr_locked(self, record):
        current = self.get_pr(record.pr_record_id)
        immutable = (
            "delivery_id", "provider", "repository", "source_branch",
            "target_branch", "created_by", "created_at",
            "expected_source_commit",
        )
        if any(getattr(current, name) != getattr(record, name) for name in immutable):
            raise ValueError("remote_pr_source_is_immutable")
        if (record.status != current.status
                and record.status not in self.PR_TRANSITIONS[current.status]):
            raise ValueError("remote_pr_transition_invalid")
        atomic_write_json(self._pr_path(record.pr_record_id), record.to_dict())
        return record

    def get_pr(self, pr_record_id):
        return PullRequestRecord.from_dict(self._read(self._pr_path(pr_record_id)))

    def pull_requests(self):
        return self._scan(
            self.prs_root, "pr_*.json", PullRequestRecord.from_dict,
            "remote_pull_request",
        )

    def prs_for_delivery(self, delivery_id):
        values, issues = self.pull_requests()
        return [item for item in values if item.delivery_id == delivery_id], issues

    def create_cancellation(self, record):
        path=self._safe(self.cancellations_root,record.cancellation_id,"cancellation_")
        if not atomic_create_json(path,record.to_dict()):
            existing=RemoteCancellationRecord.from_dict(self._read(path))
            if existing!=record:raise ValueError("remote_cancellation_identity_collision")
        return record

    def cancellations(self):
        return self._scan(self.cancellations_root,"cancellation_*.json",RemoteCancellationRecord.from_dict,"remote_cancellation")

    def lock(self, subject_id, operation):
        return FileLock(
            self.project.ai_dir / "locks" / f"remote-{subject_id}.lock",
            owner=f"remote:{operation}:{subject_id}", timeout_seconds=30,
            stale_after_seconds=300,
        )

    def _scan(self, root, pattern, parser, record_type):
        values, issues = [], []
        if not root.is_dir():
            return values, issues
        for path in sorted(root.glob(pattern)):
            try:
                values.append(parser(self._read(path)))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                issues.append(StorageIssue(
                    self.project.project_name, path, record_type, str(error)
                ))
        return values, issues

    @staticmethod
    def _read(path):
        with Path(path).open("r", encoding="utf-8") as handle:
            value = json.load(handle)
        if not isinstance(value, dict):
            raise ValueError("Remote delivery record must be an object")
        return value

    def _delivery_path(self, delivery_id):
        return self._safe(self.deliveries_root, delivery_id, "delivery_")

    def _pr_path(self, pr_record_id):
        return self._safe(self.prs_root, pr_record_id, "pr_")

    @staticmethod
    def _safe(root, identity, prefix):
        if not isinstance(identity, str) or not identity.startswith(prefix):
            raise ProjectBoundaryError("Invalid remote record identity")
        path = (root / f"{identity}.json").resolve()
        try:
            path.relative_to(root.resolve())
        except ValueError as error:
            raise ProjectBoundaryError("Remote record path escapes project") from error
        return path
