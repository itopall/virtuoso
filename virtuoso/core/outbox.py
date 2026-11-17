"""Durable project-event delivery and restart reconciliation."""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional

from virtuoso.storage.outbox import OutboxIssue, OutboxRecord, OutboxStore
from virtuoso.storage.review_store import ReviewStore
from virtuoso.storage.publish_store import PublishStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.cleanup_store import CleanupStore
from virtuoso.storage.plan_store import PlanStore

from .events import EventDispatchError, EventDispatcher


LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReconciliationResult:
    rebuilt: int
    attempted: int
    delivered: int
    failed: int
    issues: List[OutboxIssue]


class EventOutboxReconciler:
    def __init__(
        self,
        task_store: TaskStore,
        dispatcher: EventDispatcher,
        *,
        retry_seconds: float = 30.0,
    ) -> None:
        self.task_store = task_store
        self.dispatcher = dispatcher
        self.retry_seconds = retry_seconds
        self.outbox = OutboxStore(task_store.project)

    def reconcile(
        self, *, limit: int = 50, force: bool = False
    ) -> ReconciliationResult:
        rebuilt, reconstruction_issues = (
            self.task_store.reconcile_terminal_outboxes()
        )
        review_rebuilt, review_issues = self._reconcile_review_outboxes()
        rebuilt += review_rebuilt
        reconstruction_issues.extend(review_issues)
        publish_rebuilt, publish_issues = self._reconcile_publish_outboxes()
        rebuilt += publish_rebuilt
        reconstruction_issues.extend(publish_issues)
        cleanup_rebuilt, cleanup_issues = self._reconcile_cleanup_outboxes()
        rebuilt += cleanup_rebuilt
        reconstruction_issues.extend(cleanup_issues)
        plan_rebuilt, plan_issues = self._reconcile_plan_outboxes()
        rebuilt += plan_rebuilt
        reconstruction_issues.extend(plan_issues)
        records, issues = self.outbox.scan()
        issues = reconstruction_issues + issues
        attempted = delivered = failed = 0
        for record in records:
            if attempted >= max(0, limit):
                break
            if record.delivery_status == "delivered":
                self._sync_delivered_link(record)
                continue
            if not force and not self._is_due(record):
                continue
            attempted += 1
            try:
                succeeded = self.deliver(record.event_id)
            except (OSError, ValueError):
                LOGGER.exception(
                    "Unexpected outbox storage failure for %s", record.event_id
                )
                succeeded = False
            if succeeded:
                delivered += 1
            else:
                failed += 1
        return ReconciliationResult(
            rebuilt, attempted, delivered, failed, issues
        )

    def _reconcile_review_outboxes(self):
        rebuilt = 0
        issues = []
        tasks, _ = self.task_store.scan_tasks()
        event_names = {
            "accepted": "review.accepted",
            "rework_requested": "review.rework_requested",
            "rejected": "review.rejected",
        }
        for task in tasks:
            reviews, review_issues = ReviewStore(self.task_store.project).scan(
                task.state.id
            )
            issues.extend(review_issues)
            for review in reviews:
                event_name = event_names.get(review.status.value)
                if not event_name or not review.event_id:
                    continue
                try:
                    self.outbox.get(review.event_id)
                    continue
                except FileNotFoundError:
                    pass
                except (OSError, ValueError) as error:
                    issues.append(
                        OutboxIssue(
                            self.task_store.project.project_name,
                            self.outbox.root / f"{review.event_id}.json",
                            "outbox_event",
                            str(error),
                        )
                    )
                    continue
                self.outbox.create(
                    OutboxRecord(
                        schema_version=1,
                        event_id=review.event_id,
                        event_name=event_name,
                        scope="project",
                        project=self.task_store.project.project_name,
                        task_id=review.task_id,
                        run_id=review.review_id,
                        agent=review.reviewer,
                        created_at=review.completed_at or review.created_at,
                        payload={
                            "review_id": review.review_id,
                            "workspace_id": review.workspace_id,
                            "decision": review.decision,
                            "reviewer": review.reviewer,
                            "principal_id": review.reviewer,
                            "principal_type": review.reviewer_type,
                            "reason": (review.reason or "")[:500] or None,
                            "snapshot_commit": review.snapshot_commit,
                        },
                    )
                )
                rebuilt += 1
        return rebuilt, issues

    def _reconcile_publish_outboxes(self):
        rebuilt = 0
        records, raw_issues = PublishStore(self.task_store.project).scan_all()
        issues = [
            OutboxIssue(item.project, item.path, item.record_type, item.error)
            for item in raw_issues
        ]
        event_names = {
            "published": "publish.completed",
            "failed": "publish.failed",
        }
        for publish in records:
            event_name = event_names.get(publish.status.value)
            if not event_name or not publish.event_id:
                continue
            try:
                self.outbox.get(publish.event_id)
                continue
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as error:
                issues.append(
                    OutboxIssue(
                        self.task_store.project.project_name,
                        self.outbox.root / f"{publish.event_id}.json",
                        "outbox_event",
                        str(error),
                    )
                )
                continue
            self.outbox.create(
                OutboxRecord(
                    schema_version=1,
                    event_id=publish.event_id,
                    event_name=event_name,
                    scope="project",
                    project=self.task_store.project.project_name,
                    task_id=publish.task_id,
                    run_id=publish.publish_id,
                    agent=publish.authorized_by or "operator",
                    created_at=publish.completed_at or publish.created_at,
                    payload={
                        "publish_id": publish.publish_id,
                        "review_id": publish.review_id,
                        "source_commit": publish.snapshot_commit,
                        "target_branch": publish.target_branch,
                        "target_head_before": publish.target_head_before,
                        "target_head_after": publish.target_head_after,
                        "merge_commit": publish.merge_commit,
                        "operator": publish.authorized_by,
                        "principal_id": publish.authorized_by,
                        "result": publish.status.value,
                        "reason": publish.failure_reason,
                    },
                )
            )
            rebuilt += 1
        return rebuilt, issues

    def _reconcile_cleanup_outboxes(self):
        rebuilt = 0
        records, raw_issues = CleanupStore(self.task_store.project).scan()
        issues = [
            OutboxIssue(
                self.task_store.project.project_name,
                path,
                "cleanup_plan",
                error,
            )
            for path, error in raw_issues
        ]
        event_names = {"executed": "cleanup.completed", "failed": "cleanup.failed"}
        for plan in records:
            event_name = event_names.get(plan.status.value)
            if not event_name or not plan.event_id:
                continue
            try:
                self.outbox.get(plan.event_id)
                continue
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as error:
                issues.append(OutboxIssue(
                    self.task_store.project.project_name,
                    self.outbox.root / f"{plan.event_id}.json",
                    "outbox_event",
                    str(error),
                ))
                continue
            self.outbox.create(OutboxRecord(
                1,
                plan.event_id,
                event_name,
                "project",
                self.task_store.project.project_name,
                plan.plan_id,
                plan.plan_id,
                plan.authorized_by,
                plan.executed_at or plan.created_at,
                {
                    "plan_id": plan.plan_id,
                    "project": plan.project,
                    "action_count": len(plan.actions),
                    "executed_action_count": sum(
                        item.status.value == "executed" for item in plan.actions
                    ),
                    "estimated_reclaim_bytes": plan.estimated_reclaim_bytes,
                    "actual_reclaim_bytes": plan.actual_reclaim_bytes,
                    "result": plan.status.value,
                    "reason": plan.failure_reason,
                    "principal_id": plan.authorized_by,
                },
            ))
            rebuilt += 1
        return rebuilt, issues

    def _reconcile_plan_outboxes(self):
        rebuilt = 0
        store = PlanStore(self.task_store.project)
        goals, raw_issues = store.scan_goals()
        issues = [
            OutboxIssue(item.project, item.path, item.record_type, item.error)
            for item in raw_issues
        ]
        for goal in goals:
            versions, version_issues = store.versions(goal.goal_id)
            issues.extend(
                OutboxIssue(item.project, item.path, item.record_type, item.error)
                for item in version_issues
            )
            for version in versions:
                event_name = (
                    "plan.modified"
                    if version.decision.value == "modified"
                    else "plan.approved"
                )
                rebuilt += self._create_plan_outbox_if_missing(
                    version.event_id,
                    event_name,
                    goal.goal_id,
                    version.version_id,
                    version.decided_by,
                    version.approved_at,
                    {
                        "goal_id": goal.goal_id,
                        "plan_id": version.source_plan_id,
                        "version_id": version.version_id,
                        "version": version.version,
                        "principal_id": version.decided_by,
                    },
                    issues,
                )
                try:
                    execution = store.get_execution(
                        goal.goal_id, version.version_id
                    )
                except (FileNotFoundError, OSError, ValueError) as error:
                    issues.append(
                        OutboxIssue(
                            self.task_store.project.project_name,
                            store.root / goal.goal_id / "executions"
                            / f"{version.version_id}.json",
                            "plan_execution",
                            str(error),
                        )
                    )
                    continue
                if not execution.terminal_event_id or execution.status.value not in {
                    "completed",
                    "blocked",
                    "cancelled",
                }:
                    continue
                rebuilt += self._create_plan_outbox_if_missing(
                    execution.terminal_event_id,
                    {"completed": "plan.completed", "blocked": "plan.blocked",
                     "cancelled": "plan.cancelled"}[execution.status.value],
                    goal.goal_id,
                    version.version_id,
                    execution.cancelled_by or "service:plan-scheduler",
                    execution.completed_at or version.approved_at,
                    {
                        "goal_id": goal.goal_id,
                        "version_id": version.version_id,
                        "result": execution.status.value,
                        "reason": execution.failure_reason,
                    },
                    issues,
                )
            integrations, integration_issues = store.integrations(goal.goal_id)
            issues.extend(
                OutboxIssue(item.project, item.path, item.record_type, item.error)
                for item in integration_issues
            )
            for integration in integrations:
                if not integration.event_id or integration.status.value not in {
                    "composed", "ready", "failed", "conflicted", "validation_failed"
                }:
                    continue
                failed = integration.status.value in {
                    "failed", "conflicted", "validation_failed"
                }
                rebuilt += self._create_plan_outbox_if_missing(
                    integration.event_id,
                    "plan.integration_failed" if failed else "plan.integration_completed",
                    goal.goal_id,
                    integration.integration_id,
                    "service:plan-integration",
                    integration.completed_at or integration.created_at,
                    {"integration_id": integration.integration_id,
                     "integration_commit": integration.integration_commit,
                     "result": integration.status.value,
                     "reason": integration.failure_reason},
                    issues,
                )
            publishes, publish_issues = store.publishes(goal.goal_id)
            issues.extend(
                OutboxIssue(item.project, item.path, item.record_type, item.error)
                for item in publish_issues
            )
            for publish in publishes:
                if not publish.event_id or publish.status.value not in {"published", "failed"}:
                    continue
                rebuilt += self._create_plan_outbox_if_missing(
                    publish.event_id,
                    "plan.publish_completed" if publish.status.value == "published" else "plan.publish_failed",
                    goal.goal_id,
                    publish.publish_id,
                    publish.authorized_by or "service:plan-publish",
                    publish.completed_at or publish.created_at,
                    {"publish_id": publish.publish_id,
                     "integration_id": publish.integration_id,
                     "merge_commit": publish.merge_commit,
                     "result": publish.status.value,
                     "reason": publish.failure_reason},
                    issues,
                )
        return rebuilt, issues

    def _create_plan_outbox_if_missing(
        self,
        event_id,
        event_name,
        goal_id,
        version_id,
        actor,
        created_at,
        payload,
        issues,
    ):
        try:
            self.outbox.get(event_id)
            return 0
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            issues.append(
                OutboxIssue(
                    self.task_store.project.project_name,
                    self.outbox.root / f"{event_id}.json",
                    "outbox_event",
                    str(error),
                )
            )
            return 0
        self.outbox.create(
            OutboxRecord(
                1,
                event_id,
                event_name,
                "project",
                self.task_store.project.project_name,
                goal_id,
                version_id,
                actor,
                created_at,
                payload,
            )
        )
        return 1

    def deliver(self, event_id: str) -> bool:
        try:
            record = self.outbox.begin_delivery(event_id)
        except (OSError, ValueError):
            LOGGER.exception("Could not begin outbox delivery %s", event_id)
            return False
        if record is None:
            existing = self.outbox.get(event_id)
            self._sync_delivered_link(existing)
            return True

        event = record.to_event()
        if not record.critical_handlers_completed:
            try:
                self.dispatcher.emit_critical(event)
                self.outbox.mark_critical_completed(event_id)
            except (EventDispatchError, OSError, ValueError) as error:
                self.outbox.mark_failed(event_id, str(error))
                return False

        results = self.dispatcher.emit_noncritical(event)
        audit_results = [item for item in results if item.handler == "audit-jsonl"]
        if not audit_results or not all(item.success for item in audit_results):
            error = "Required audit delivery failed"
            if audit_results:
                error = audit_results[-1].error or error
            self.outbox.mark_failed(event_id, error)
            return False

        failed_noncritical = [
            item
            for item in results
            if item.handler != "audit-jsonl" and not item.success
        ]
        warning: Optional[str] = None
        if failed_noncritical:
            warning = "Noncritical handlers failed: " + ", ".join(
                item.handler for item in failed_noncritical
            )
        delivered = self.outbox.mark_delivered(event_id, warning=warning)
        self._sync_delivered_link(delivered)
        return True

    def _sync_delivered_link(self, record: OutboxRecord) -> None:
        if record.event_name not in {
            "task.completed",
            "task.failed",
            "task.cancelled",
        }:
            return
        try:
            self.task_store.mark_terminal_event_delivered(
                record.task_id, record.run_id, record.event_id
            )
        except (FileNotFoundError, ValueError):
            LOGGER.exception(
                "Delivered outbox event has no matching run: %s", record.event_id
            )

    def _is_due(self, record: OutboxRecord) -> bool:
        if not record.last_attempt_at:
            return True
        try:
            observed = datetime.fromisoformat(record.last_attempt_at)
            if observed.tzinfo is None:
                observed = observed.replace(tzinfo=timezone.utc)
        except ValueError:
            return True
        age = (datetime.now(timezone.utc) - observed).total_seconds()
        return age >= self.retry_seconds
