"""Explicit operator-controlled publish application boundary."""

import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional, Union

from virtuoso.storage.audit import AuditLogger
from virtuoso.storage.outbox import OutboxRecord, OutboxStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.publish_store import InvalidPublishTransition, PublishStore
from virtuoso.storage.requirement_store import RequirementStore
from virtuoso.storage.review_store import ReviewStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.validation_store import ValidationStore
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.vcs.base import PublishVCS

from .events import (
    AUTHORIZATION_DENIED,
    PUBLISH_AUTHORIZED,
    PUBLISH_COMPLETED,
    PUBLISH_CONFLICTED,
    PUBLISH_FAILED,
    PUBLISH_PREFLIGHT_PASSED,
    PUBLISH_PROPOSED,
    PUBLISH_READY,
    PUBLISH_VALIDATION_FAILED,
    EventDispatcher,
)
from .authorization import (
    AuthorizationDenied,
    AuthorizationService,
    Capability,
    Principal,
)
from .models import Event
from .models import PublishRecord, PublishStatus, ReviewStatus
from .outbox import EventOutboxReconciler
from .read_only_report import (
    PUBLISH_NOT_APPLICABLE_READ_ONLY,
    is_read_only_no_changes,
)
from .validation import ValidationPipeline
from .workspaces import TaskWorkspaceManager


PUBLISH_EVENTS = (
    AUTHORIZATION_DENIED,
    PUBLISH_PROPOSED,
    PUBLISH_PREFLIGHT_PASSED,
    PUBLISH_CONFLICTED,
    PUBLISH_VALIDATION_FAILED,
    PUBLISH_READY,
    PUBLISH_AUTHORIZED,
    PUBLISH_COMPLETED,
    PUBLISH_FAILED,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class PublishService:
    def __init__(
        self,
        *,
        projects_root: Path,
        integration_root: Path,
        vcs: PublishVCS,
        validation_pipeline: ValidationPipeline,
        workspace_manager: TaskWorkspaceManager,
        allowed_publish_branches: Iterable[str] = (),
        dispatcher_factory: Optional[Callable[[ProjectStore], EventDispatcher]] = None,
        authorization: AuthorizationService,
        policy_service=None,
    ) -> None:
        self.projects_root = Path(projects_root).resolve()
        self.integration_root = Path(integration_root).resolve()
        self.vcs = vcs
        self.validation_pipeline = validation_pipeline
        self.workspace_manager = workspace_manager
        self.allowed_publish_branches = tuple(allowed_publish_branches)
        self.dispatcher_factory = dispatcher_factory
        self.authorization = authorization
        self.policy_service = policy_service

    def create_publish_proposal(
        self,
        project_name: str,
        task_id: str,
        target_branch: Optional[str] = None,
        *,
        principal: Principal,
    ) -> PublishRecord:
        if self.policy_service is not None:
            self.policy_service.require(project_name, "publish.task_publish_enabled")
        project = ProjectStore.from_name(self.projects_root, project_name)
        self._require(
            project,
            principal,
            Capability.PUBLISH_PROPOSE,
            resource_type="task",
            resource_id=task_id,
        )
        task_store = TaskStore(project)
        task_record = task_store.get_task(task_id)
        reviews, review_issues = ReviewStore(project).scan(task_id)
        if review_issues:
            raise InvalidPublishTransition("Publish review history is corrupt")
        accepted = [item for item in reviews if item.status == ReviewStatus.ACCEPTED]
        if not accepted:
            raise InvalidPublishTransition("publish_review_not_accepted")
        review = max(accepted, key=lambda item: item.completed_at or item.created_at)
        if not review.snapshot_commit:
            raise InvalidPublishTransition("publish_snapshot_missing")
        workspace = WorkspaceStore(project).get(task_id, review.workspace_id)
        if workspace.snapshot_commit != review.snapshot_commit:
            raise InvalidPublishTransition("publish_snapshot_mismatch")
        run_records, run_issues = task_store.scan_runs(task_id)
        resolutions, requirement_issues = RequirementStore(project).scan(task_id)
        if is_read_only_no_changes(
            task_record.state,
            [item.state for item in run_records],
            resolutions,
            workspace,
            run_issues=run_issues,
            requirement_issues=requirement_issues,
        ):
            raise InvalidPublishTransition(PUBLISH_NOT_APPLICABLE_READ_ONLY)
        validation_id = review.validation_id or workspace.validation_id
        if not validation_id:
            raise InvalidPublishTransition("publish_validation_missing")
        validation = ValidationStore(project).get(task_id, validation_id)
        if not validation.allows_progression:
            raise InvalidPublishTransition("publish_validation_failed")
        if review.snapshot_fingerprint:
            if review.snapshot_fingerprint != validation.workspace_fingerprint:
                raise InvalidPublishTransition("publish_validation_snapshot_mismatch")
        else:
            current = self.workspace_manager.fingerprint_workspace(project, workspace)
            if current != validation.workspace_fingerprint:
                raise InvalidPublishTransition("publish_validation_snapshot_mismatch")
        if not self.vcs.verify_snapshot(
            project.project_path, workspace.branch, review.snapshot_commit
        ):
            raise InvalidPublishTransition("publish_source_invalid")
        target = self.vcs.resolve_target(
            project.project_path, target_branch, self.allowed_publish_branches
        )
        record = PublishRecord(
            schema_version=1,
            publish_id=f"publish_{uuid.uuid4().hex}",
            task_id=task_id,
            workspace_id=workspace.workspace_id,
            review_id=review.review_id,
            snapshot_commit=review.snapshot_commit,
            source_branch=workspace.branch,
            target_branch=target.branch,
            base_revision=workspace.base_revision,
            status=PublishStatus.PROPOSED,
            created_at=_utc_now(),
            preflight_result={"proposed_target_head": target.head},
        )
        PublishStore(project).create(record)
        self._event(project, record, PUBLISH_PROPOSED, principal, {
            "result": "proposed",
            "target_head_before": target.head,
        }, capability=Capability.PUBLISH_PROPOSE)
        return record

    def get(self, project_name: str, task_id: str, publish_id: str) -> PublishRecord:
        project = ProjectStore.from_name(self.projects_root, project_name)
        return PublishStore(project).get(task_id, publish_id)

    def list_for_task(self, project_name: str, task_id: str):
        project = ProjectStore.from_name(self.projects_root, project_name)
        return PublishStore(project).scan(task_id)

    def run_preflight(
        self,
        project_name: str,
        task_id: str,
        publish_id: str,
        *,
        principal: Principal,
    ) -> PublishRecord:
        project = ProjectStore.from_name(self.projects_root, project_name)
        self._require(
            project,
            principal,
            Capability.PUBLISH_PREFLIGHT,
            resource_type="publish",
            resource_id=publish_id,
        )
        store = PublishStore(project)
        with store.operation_lock(publish_id):
            record = store.get(task_id, publish_id)
            if record.status in {PublishStatus.PUBLISHED, PublishStatus.CANCELLED, PublishStatus.AUTHORIZED}:
                raise InvalidPublishTransition(
                    f"Cannot preflight {record.status.value} publish"
                )
            target = self.vcs.resolve_target(
                project.project_path,
                record.target_branch,
                self.allowed_publish_branches,
            )
            record = store.update(replace(
                record,
                status=PublishStatus.CHECKING,
                started_at=_utc_now(),
                completed_at=None,
                expected_target_head=target.head,
                failure_reason=None,
                integration_validation_id=None,
                integration_workspace=None,
                event_id=None,
            ))
            if not self.vcs.verify_snapshot(
                project.project_path, record.source_branch, record.snapshot_commit
            ):
                failed = store.update(replace(
                    record,
                    status=PublishStatus.FAILED,
                    completed_at=_utc_now(),
                    failure_reason="publish_source_invalid",
                    event_id=f"event_{uuid.uuid4().hex}",
                ))
                self._event(project, failed, PUBLISH_FAILED, principal, {
                    "result": "failed", "reason": failed.failure_reason
                }, event_id=failed.event_id, capability=Capability.PUBLISH_PREFLIGHT)
                return failed
            preparation = self.vcs.prepare_integration_workspace(
                project.project_path,
                self.integration_root,
                publish_id,
                target,
                record.snapshot_commit,
            )
            summary = dict(preparation.diff_summary or {})
            summary["target_head"] = target.head
            summary["source_commit"] = record.snapshot_commit
            if preparation.workspace is not None:
                summary["integration_path"] = preparation.workspace.path
                summary["conflicted_files"] = list(preparation.workspace.conflicts)
            if not preparation.success:
                failed = store.update(replace(
                    record,
                    status=PublishStatus.FAILED,
                    completed_at=_utc_now(),
                    failure_reason=preparation.reason or "publish_preflight_failed",
                    preflight_result=summary,
                    integration_workspace=preparation.workspace,
                    event_id=f"event_{uuid.uuid4().hex}",
                ))
                self._event(project, failed, PUBLISH_FAILED, principal, {
                    "result": "failed", "reason": failed.failure_reason
                }, event_id=failed.event_id, capability=Capability.PUBLISH_PREFLIGHT)
                return failed
            if preparation.workspace and preparation.workspace.conflicts:
                conflicted = store.update(replace(
                    record,
                    status=PublishStatus.CONFLICTED,
                    completed_at=_utc_now(),
                    failure_reason="publish_conflicted",
                    preflight_result=summary,
                    integration_workspace=preparation.workspace,
                ))
                self._event(project, conflicted, PUBLISH_CONFLICTED, principal, {
                    "result": "conflicted",
                    "reason": "publish_conflicted",
                    "conflicted_files": preparation.workspace.conflicts,
                }, capability=Capability.PUBLISH_PREFLIGHT)
                return conflicted
            if preparation.workspace is None or not preparation.fingerprint:
                raise InvalidPublishTransition("Integration preparation is incomplete")
            workspace = preparation.workspace
            summary["integration_fingerprint"] = preparation.fingerprint
            record = store.update(replace(
                record,
                preflight_result=summary,
                integration_workspace=preparation.workspace,
            ))
            self._event(project, record, PUBLISH_PREFLIGHT_PASSED, principal, {
                "result": "passed", "target_head_before": target.head
            }, capability=Capability.PUBLISH_PREFLIGHT)
            validation = self.validation_pipeline.run_integration(
                project,
                task_id=record.task_id,
                publish_id=publish_id,
                workspace_id=f"integration_{publish_id}",
                path=self.vcs.integration_path(preparation.workspace),
                fingerprint=lambda: self.vcs.integration_fingerprint(workspace),
            )
            unchanged = validation.workspace_fingerprint == preparation.fingerprint
            if not validation.allows_progression or not unchanged:
                reason = (
                    "integration_workspace_dirty"
                    if validation.allows_progression and not unchanged
                    else "integration_validation_failed"
                )
                failed = store.update(replace(
                    record,
                    status=PublishStatus.VALIDATION_FAILED,
                    completed_at=_utc_now(),
                    integration_validation_id=validation.validation_id,
                    failure_reason=reason,
                    integration_workspace=replace(
                        preparation.workspace, status="validation_failed"
                    ),
                ))
                self._event(project, failed, PUBLISH_VALIDATION_FAILED, principal, {
                    "result": "validation_failed",
                    "reason": reason,
                    "integration_validation_id": validation.validation_id,
                }, capability=Capability.PUBLISH_PREFLIGHT)
                return failed
            ready = store.update(replace(
                record,
                status=PublishStatus.READY,
                completed_at=_utc_now(),
                integration_validation_id=validation.validation_id,
                failure_reason=None,
                integration_workspace=replace(
                    preparation.workspace, status="validated"
                ),
            ))
            self._event(project, ready, PUBLISH_READY, principal, {
                "result": "ready",
                "integration_validation_id": validation.validation_id,
                "target_head_before": target.head,
            }, capability=Capability.PUBLISH_PREFLIGHT)
            return ready

    def authorize_publish(
        self,
        project_name: str,
        task_id: str,
        publish_id: str,
        *,
        principal: Principal,
    ) -> PublishRecord:
        project = ProjectStore.from_name(self.projects_root, project_name)
        self._require(
            project,
            principal,
            Capability.PUBLISH_EXECUTE,
            resource_type="publish",
            resource_id=publish_id,
        )
        store = PublishStore(project)
        with store.operation_lock(publish_id):
            record = store.get(task_id, publish_id)
            return self._authorize(project, store, record, principal)

    def publish(
        self,
        project_name: str,
        task_id: str,
        publish_id: str,
        *,
        principal: Principal,
    ) -> PublishRecord:
        if self.policy_service is not None:
            self.policy_service.require(project_name, "publish.task_publish_enabled")
        project = ProjectStore.from_name(self.projects_root, project_name)
        self._require(
            project,
            principal,
            Capability.PUBLISH_EXECUTE,
            resource_type="publish",
            resource_id=publish_id,
        )
        store = PublishStore(project)
        clean_operator = principal.principal_id
        with store.operation_lock(publish_id):
            record = store.get(task_id, publish_id)
            if record.status == PublishStatus.PUBLISHED:
                return record
            if record.status == PublishStatus.AUTHORIZED:
                reconciled = self._reconcile_record(project, store, record)
                if reconciled.status == PublishStatus.PUBLISHED:
                    return reconciled
                if reconciled.status == PublishStatus.FAILED:
                    return reconciled
                record = reconciled
            elif record.status == PublishStatus.READY:
                record = self._authorize(project, store, record, principal)
            else:
                raise InvalidPublishTransition("Publish must be ready or authorized")
            workspace = record.integration_workspace
            fingerprint = record.preflight_result.get("integration_fingerprint")
            if workspace is None or not isinstance(fingerprint, str):
                raise InvalidPublishTransition("Publish integration state is incomplete")
            result = self.vcs.merge_snapshot(
                project.project_path,
                workspace,
                fingerprint,
                publish_id,
                clean_operator,
            )
            if not result.success:
                failed = store.update(replace(
                    record,
                    status=PublishStatus.FAILED,
                    completed_at=_utc_now(),
                    failure_reason=result.reason or "publish_failed",
                    merge_commit=result.merge_commit,
                    target_head_before=result.target_head_before,
                    event_id=f"event_{uuid.uuid4().hex}",
                ))
                self._event(project, failed, PUBLISH_FAILED, principal, {
                    "result": "failed", "reason": failed.failure_reason,
                    "target_head_before": result.target_head_before,
                    "merge_commit": result.merge_commit,
                }, event_id=failed.event_id, capability=Capability.PUBLISH_EXECUTE)
                return failed
            return self._complete(
                project,
                store,
                record,
                result.merge_commit,
                result.target_head_before,
                result.target_head_after,
                principal,
            )

    def reconcile(
        self, project_name: str, task_id: Optional[str] = None
    ) -> list[PublishRecord]:
        project = ProjectStore.from_name(self.projects_root, project_name)
        store = PublishStore(project)
        records, _ = store.scan(task_id) if task_id else store.scan_all()
        results = []
        for record in records:
            if record.status != PublishStatus.AUTHORIZED:
                continue
            with store.operation_lock(record.publish_id):
                current = store.get(record.task_id, record.publish_id)
                results.append(self._reconcile_record(project, store, current))
        return results

    def cancel(
        self,
        project_name: str,
        task_id: str,
        publish_id: str,
        *,
        principal: Principal,
    ) -> PublishRecord:
        project = ProjectStore.from_name(self.projects_root, project_name)
        self._require(
            project,
            principal,
            Capability.PUBLISH_CANCEL,
            resource_type="publish",
            resource_id=publish_id,
        )
        store = PublishStore(project)
        with store.operation_lock(publish_id):
            record = store.get(task_id, publish_id)
            if record.status in {PublishStatus.AUTHORIZED, PublishStatus.PUBLISHED}:
                raise InvalidPublishTransition("Authorized/published publish cannot be cancelled")
            return store.update(replace(
                record,
                status=PublishStatus.CANCELLED,
                completed_at=_utc_now(),
                failure_reason=f"cancelled_by:{principal.principal_id}",
            ))

    def _authorize(
        self,
        project: ProjectStore,
        store: PublishStore,
        record: PublishRecord,
        principal: Principal,
    ) -> PublishRecord:
        clean_operator = principal.principal_id
        if record.status == PublishStatus.AUTHORIZED:
            return record
        if record.status != PublishStatus.READY:
            raise InvalidPublishTransition("Only ready publish can be authorized")
        authorized = store.update(replace(
            record,
            status=PublishStatus.AUTHORIZED,
            authorized_by=clean_operator,
            authorization_at=_utc_now(),
            completed_at=None,
        ))
        self._event(project, authorized, PUBLISH_AUTHORIZED, principal, {
            "result": "authorized",
            "target_head_before": authorized.expected_target_head,
        }, capability=Capability.PUBLISH_EXECUTE)
        return authorized

    def _reconcile_record(
        self, project: ProjectStore, store: PublishStore, record: PublishRecord
    ) -> PublishRecord:
        if record.status != PublishStatus.AUTHORIZED:
            return record
        if record.integration_workspace is None:
            return record
        result = self.vcs.reconcile_merge(
            project.project_path, record.integration_workspace, record.publish_id
        )
        if result.outcome == "published":
            return self._complete(
                project,
                store,
                record,
                result.merge_commit,
                record.expected_target_head,
                result.target_head,
                record.authorized_by or "operator",
            )
        if result.outcome == "uncertain":
            failed = store.update(replace(
                record,
                status=PublishStatus.FAILED,
                completed_at=_utc_now(),
                failure_reason="publish_reconciliation_uncertain",
                merge_commit=result.merge_commit,
                target_head_after=result.target_head,
                event_id=f"event_{uuid.uuid4().hex}",
            ))
            self._event(project, failed, PUBLISH_FAILED, record.authorized_by or "operator", {
                "result": "failed",
                "reason": failed.failure_reason,
                "merge_commit": result.merge_commit,
            }, event_id=failed.event_id)
            return failed
        return record

    def _complete(
        self,
        project: ProjectStore,
        store: PublishStore,
        record: PublishRecord,
        merge_commit: Optional[str],
        target_before: Optional[str],
        target_after: Optional[str],
        operator: Union[Principal, str],
    ) -> PublishRecord:
        if record.status == PublishStatus.PUBLISHED:
            return record
        if not merge_commit or target_after != merge_commit:
            raise InvalidPublishTransition("Published merge provenance is incomplete")
        event_id = record.event_id or f"event_{uuid.uuid4().hex}"
        published_at = _utc_now()
        published = store.update(replace(
            record,
            status=PublishStatus.PUBLISHED,
            completed_at=published_at,
            published_at=published_at,
            merge_commit=merge_commit,
            target_head_before=target_before,
            target_head_after=target_after,
            failure_reason=None,
            event_id=event_id,
            integration_workspace=(
                replace(record.integration_workspace, status="published")
                if record.integration_workspace is not None
                else None
            ),
        ))
        self._event(project, published, PUBLISH_COMPLETED, operator, {
            "result": "published",
            "target_head_before": target_before,
            "target_head_after": target_after,
            "merge_commit": merge_commit,
        }, event_id=event_id, capability=Capability.PUBLISH_EXECUTE)
        return published

    def _event(
        self,
        project: ProjectStore,
        record: PublishRecord,
        event_name: str,
        operator: Union[Principal, str],
        extra: dict,
        *,
        event_id: Optional[str] = None,
        capability: Optional[Capability] = None,
    ) -> None:
        if isinstance(operator, Principal):
            principal_id = operator.principal_id
            identity = {
                "principal_id": operator.principal_id,
                "principal_type": operator.principal_type.value,
                "principal_source": operator.source.value,
            }
        else:
            principal_id = operator.strip()[:128] or "service:reconciler"
            identity = {"principal_id": principal_id}
        selected_event_id = event_id or f"event_{uuid.uuid4().hex}"
        payload = {
            "publish_id": record.publish_id,
            "task_id": record.task_id,
            "review_id": record.review_id,
            "source_commit": record.snapshot_commit,
            "target_branch": record.target_branch,
            "operator": principal_id,
            **identity,
            **({"capability": capability.value} if capability else {}),
            **extra,
        }
        outbox = OutboxStore(project).create(OutboxRecord(
            schema_version=1,
            event_id=selected_event_id,
            event_name=event_name,
            scope="project",
            project=project.project_name,
            task_id=record.task_id,
            run_id=record.publish_id,
            agent=principal_id,
            created_at=_utc_now(),
            payload=payload,
        ))
        EventOutboxReconciler(
            TaskStore(project), self._dispatcher(project), retry_seconds=0
        ).deliver(outbox.event_id)

    def _require(
        self,
        project: ProjectStore,
        principal: Principal,
        capability: Capability,
        *,
        resource_type: str,
        resource_id: str,
    ) -> None:
        try:
            self.authorization.require(
                principal, capability, project.project_name
            )
        except AuthorizationDenied as error:
            self._dispatcher(project).emit(
                Event(
                    AUTHORIZATION_DENIED,
                    _utc_now(),
                    project.project_name,
                    payload={
                        "principal_id": principal.principal_id[:128],
                        "principal_type": principal.principal_type.value,
                        "principal_source": principal.source.value,
                        "capability": capability.value,
                        "project": project.project_name,
                        "resource_type": resource_type[:64],
                        "resource_id": resource_id[:128],
                        "reason": error.decision.reason[:128],
                    },
                )
            )
            raise

    def _dispatcher(self, project: ProjectStore) -> EventDispatcher:
        if self.dispatcher_factory is not None:
            return self.dispatcher_factory(project)
        dispatcher = EventDispatcher()
        AuditLogger(project.log_path, project.project_name).subscribe(
            dispatcher, PUBLISH_EVENTS
        )
        return dispatcher
