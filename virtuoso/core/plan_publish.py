"""Exact DAG integration and explicit operator-authorized plan publishing."""

import json
import uuid
from dataclasses import replace
from pathlib import Path

from virtuoso.core.authorization import AuthorizationService, Capability
from virtuoso.core.plan_evolution import accepted_snapshot
from virtuoso.core.models import IntegrationWorkspaceState, ReviewStatus, TaskStatus
from virtuoso.core.outbox import EventOutboxReconciler
from virtuoso.core.planning import (
    PlanExecutionStatus,
    PlanIntegrationRecord,
    PlanIntegrationStatus,
    PlanNodeSnapshot,
    PlanPublishRecord,
    PlanPublishStatus,
    utc_now,
)
from virtuoso.core.validation import ValidationPipeline, ValidationProfile
from virtuoso.storage.outbox import OutboxRecord, OutboxStore
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.review_store import ReviewStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.vcs.base import PlanCompositionSource, PublishVCS


PLAN_INTEGRATION_COMPLETED = "plan.integration_completed"
PLAN_INTEGRATION_FAILED = "plan.integration_failed"
PLAN_PUBLISH_COMPLETED = "plan.publish_completed"
PLAN_PUBLISH_FAILED = "plan.publish_failed"
PLAN_PUBLISH_EVENTS = (
    PLAN_INTEGRATION_COMPLETED,
    PLAN_INTEGRATION_FAILED,
    PLAN_PUBLISH_COMPLETED,
    PLAN_PUBLISH_FAILED,
)


class InvalidPlanPublishTransition(ValueError):
    pass


class PlanPublishService:
    def __init__(
        self,
        *,
        projects_root: Path,
        integration_root: Path,
        vcs: PublishVCS,
        validation_pipeline,
        authorization: AuthorizationService,
        dispatcher_factory,
        allowed_publish_branches=(),
        policy_service=None,
    ):
        self.projects_root = Path(projects_root).resolve()
        self.integration_root = Path(integration_root).resolve()
        self.vcs = vcs
        self.validation_pipeline = validation_pipeline
        self.authorization = authorization
        self.dispatcher_factory = dispatcher_factory
        self.allowed_publish_branches = tuple(allowed_publish_branches)
        self.policy_service = policy_service

    def create_integration(self, project_name, goal_id, version_id, target_branch=None, *, principal):
        project = ProjectStore.from_name(self.projects_root, project_name)
        self.authorization.require(principal, Capability.PLAN_PUBLISH_PROPOSE, project_name)
        store = PlanStore(project)
        with store.operation_lock(goal_id):
            version = store.get_version(goal_id, version_id)
            execution = store.get_execution(goal_id, version_id)
            self._require_completed_plan(store, version, execution)
            target = self.vcs.resolve_target(
                project.project_path, target_branch, self.allowed_publish_branches
            )
            snapshots, order = self._snapshot_set(project, store, version)
            records, issues = store.integrations(goal_id)
            if issues:
                raise InvalidPlanPublishTransition("plan_integration_history_corrupt")
            for old in records:
                if (
                    old.plan_version_id != version_id
                    and old.status != PlanIntegrationStatus.SUPERSEDED
                ):
                    store.update_integration(replace(
                        old, status=PlanIntegrationStatus.SUPERSEDED
                    ))
            for existing in records:
                if (
                    existing.plan_version_id == version_id
                    and existing.base_target_branch == target.branch
                    and existing.base_target_head == target.head
                    and existing.node_snapshots == snapshots
                    and existing.composition_order == order
                    and existing.status != PlanIntegrationStatus.SUPERSEDED
                ):
                    return existing
            integration = PlanIntegrationRecord(
                1,
                f"integration_{uuid.uuid4().hex}",
                goal_id,
                version_id,
                project_name,
                snapshots,
                order,
                target.branch,
                target.head,
                PlanIntegrationStatus.COMPOSING,
                utc_now(),
            )
            store.create_integration(integration)
        result = self.vcs.compose_plan_integration(
            project.project_path,
            self.integration_root,
            integration.integration_id,
            target,
            tuple(
                PlanCompositionSource(
                    item.node_id,
                    item.snapshot_commit,
                    item.base_revision,
                    allow_noop=(
                        item.snapshot_commit == item.base_revision
                        and not item.changed_files
                        and item.insertions == 0
                        and item.deletions == 0
                    ),
                )
                for item in snapshots
            ),
        )
        workspace = result.workspace.to_dict() if result.workspace else None
        if not result.success:
            status = (
                PlanIntegrationStatus.CONFLICTED
                if result.reason == "plan_integration_conflicted"
                else PlanIntegrationStatus.FAILED
            )
            failed = store.update_integration(replace(
                integration,
                status=status,
                integration_workspace=workspace,
                completed_at=utc_now(),
                failure_reason=result.reason or "plan_integration_failed",
                event_id=f"event_{uuid.uuid4().hex}",
            ))
            self._event(project, PLAN_INTEGRATION_FAILED, failed.event_id, goal_id,
                        failed.integration_id, principal.principal_id,
                        {"integration_id": failed.integration_id, "result": status.value,
                         "reason": failed.failure_reason})
            return failed
        completed = store.update_integration(replace(
            integration,
            status=PlanIntegrationStatus.COMPOSED,
            integration_workspace=workspace,
            integration_commit=result.integration_commit,
            integration_fingerprint=result.fingerprint,
            diff_summary=dict(result.diff_summary or {}),
            completed_at=utc_now(),
            event_id=f"event_{uuid.uuid4().hex}",
        ))
        self._event(project, PLAN_INTEGRATION_COMPLETED, completed.event_id, goal_id,
                    completed.integration_id, principal.principal_id,
                    {"integration_id": completed.integration_id,
                     "integration_commit": completed.integration_commit,
                     "result": "composed"})
        return completed

    def validate_integration(self, project_name, goal_id, integration_id, *, principal):
        project = ProjectStore.from_name(self.projects_root, project_name)
        self.authorization.require(principal, Capability.PLAN_PUBLISH_PREFLIGHT, project_name)
        store = PlanStore(project)
        with store.operation_lock(goal_id):
            record = store.get_integration(goal_id, integration_id)
            self._require_current_version(store, goal_id, record.plan_version_id)
            if record.status not in {
                PlanIntegrationStatus.COMPOSED,
                PlanIntegrationStatus.VALIDATION_FAILED,
                PlanIntegrationStatus.READY,
            }:
                raise InvalidPlanPublishTransition("plan_integration_not_composed")
            workspace = self._workspace(record.integration_workspace)
            expected = record.integration_fingerprint
            if not expected or self.vcs.committed_integration_fingerprint(workspace) != expected:
                raise InvalidPlanPublishTransition("plan_integration_workspace_dirty")
        validation = self._validation_pipeline(project).run_integration(
            project,
            task_id=goal_id,
            publish_id=integration_id,
            workspace_id=f"plan_{integration_id}",
            path=self.vcs.integration_path(workspace),
            fingerprint=lambda: self.vcs.committed_integration_fingerprint(workspace),
            purpose="plan_integration",
        )
        unchanged = validation.workspace_fingerprint == expected
        status = (
            PlanIntegrationStatus.READY
            if validation.allows_progression and unchanged
            else PlanIntegrationStatus.VALIDATION_FAILED
        )
        event_id = (
            f"event_{uuid.uuid4().hex}"
            if status == PlanIntegrationStatus.VALIDATION_FAILED
            else record.event_id
        )
        updated = store.update_integration(replace(
            record,
            status=status,
            validation_id=validation.validation_id,
            completed_at=utc_now(),
            failure_reason=(
                None if status == PlanIntegrationStatus.READY
                else "plan_integration_workspace_dirty" if not unchanged
                else "plan_integration_validation_failed"
            ),
            event_id=event_id,
        ))
        if status == PlanIntegrationStatus.VALIDATION_FAILED:
            self._event(project, PLAN_INTEGRATION_FAILED, event_id, goal_id,
                        integration_id, principal.principal_id,
                        {"integration_id": integration_id,
                         "result": "validation_failed",
                         "reason": updated.failure_reason})
        return updated

    def _validation_pipeline(self, project):
        policy_path = project.project_ai_dir / "plan-validation.json"
        compatibility_path = project.state_dir / "plan-validation.json"
        if not policy_path.exists() and compatibility_path.exists():
            policy_path = compatibility_path
        if not policy_path.exists():
            return self.validation_pipeline
        try:
            payload = json.loads(policy_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise InvalidPlanPublishTransition("plan_validation_policy_invalid") from error
        if (
            not isinstance(payload, dict)
            or set(payload) != {"schema_version", "profile"}
            or payload.get("schema_version") != 1
            or not isinstance(payload.get("profile"), str)
            or not payload["profile"].strip()
        ):
            raise InvalidPlanPublishTransition("plan_validation_policy_invalid")
        source = self.validation_pipeline.profile.source_path
        if source is None:
            raise InvalidPlanPublishTransition("plan_validation_profile_unavailable")
        return ValidationPipeline(
            ValidationProfile.from_file(source, payload["profile"].strip()),
            self.validation_pipeline.workspace_manager,
            self.validation_pipeline.process_runner,
        )

    def create_publish_proposal(self, project_name, goal_id, integration_id, *, principal):
        if self.policy_service is not None:
            self.policy_service.require(project_name, "publish.plan_publish_enabled")
        project = ProjectStore.from_name(self.projects_root, project_name)
        self.authorization.require(principal, Capability.PLAN_PUBLISH_PROPOSE, project_name)
        store = PlanStore(project)
        with store.operation_lock(goal_id):
            integration = store.get_integration(goal_id, integration_id)
            self._require_current_version(store, goal_id, integration.plan_version_id)
            if integration.status != PlanIntegrationStatus.READY or not integration.integration_commit:
                raise InvalidPlanPublishTransition("plan_integration_not_ready")
            target = self.vcs.resolve_target(
                project.project_path,
                integration.base_target_branch,
                self.allowed_publish_branches,
            )
            if target.head != integration.base_target_head:
                raise InvalidPlanPublishTransition("plan_publish_target_stale")
            records, issues = store.publishes(goal_id)
            if issues:
                raise InvalidPlanPublishTransition("plan_publish_history_corrupt")
            for existing in records:
                if existing.integration_id == integration_id and existing.status != PlanPublishStatus.CANCELLED:
                    return existing
            record = PlanPublishRecord(
                1,
                f"plan_publish_{uuid.uuid4().hex}",
                goal_id,
                integration.plan_version_id,
                integration_id,
                project_name,
                integration.integration_commit,
                target.branch,
                PlanPublishStatus.PROPOSED,
                utc_now(),
                expected_target_head=target.head,
            )
            return store.create_publish(record)

    def preflight(self, project_name, goal_id, publish_id, *, principal):
        project = ProjectStore.from_name(self.projects_root, project_name)
        self.authorization.require(principal, Capability.PLAN_PUBLISH_PREFLIGHT, project_name)
        store = PlanStore(project)
        with store.operation_lock(goal_id):
            record = store.get_publish(goal_id, publish_id)
            self._require_current_version(store, goal_id, record.plan_version_id)
            if record.status not in {
                PlanPublishStatus.PROPOSED, PlanPublishStatus.READY,
                PlanPublishStatus.CONFLICTED, PlanPublishStatus.FAILED,
            }:
                raise InvalidPlanPublishTransition("plan_publish_not_preflightable")
            target = self.vcs.resolve_target(
                project.project_path, record.target_branch, self.allowed_publish_branches
            )
            if target.head != record.expected_target_head:
                failed = store.update_publish(replace(
                    record, status=PlanPublishStatus.FAILED,
                    failure_reason="plan_publish_target_stale", completed_at=utc_now(),
                    event_id=f"event_{uuid.uuid4().hex}",
                ))
                self._event(project, PLAN_PUBLISH_FAILED, failed.event_id, goal_id,
                            publish_id, principal.principal_id,
                            {"publish_id": publish_id, "result": "failed",
                             "reason": failed.failure_reason})
                return failed
            checking = store.update_publish(replace(
                record, status=PlanPublishStatus.CHECKING, failure_reason=None,
                completed_at=None, integration_workspace=None,
                preflight_fingerprint=None,
            ))
        result = self.vcs.prepare_commit_integration_workspace(
            project.project_path, self.integration_root, publish_id, target,
            checking.source_commit,
        )
        workspace = result.workspace.to_dict() if result.workspace else None
        summary = dict(result.diff_summary or {})
        summary.update({"target_head": target.head, "source_commit": checking.source_commit})
        if result.workspace and result.workspace.conflicts:
            return store.update_publish(replace(
                checking, status=PlanPublishStatus.CONFLICTED,
                integration_workspace=workspace, preflight_result=summary,
                failure_reason="plan_publish_conflicted", completed_at=utc_now(),
            ))
        if not result.success or not result.fingerprint or not workspace:
            failed = store.update_publish(replace(
                checking, status=PlanPublishStatus.FAILED,
                integration_workspace=workspace, preflight_result=summary,
                failure_reason=result.reason or "plan_publish_preflight_failed",
                completed_at=utc_now(), event_id=f"event_{uuid.uuid4().hex}",
            ))
            self._event(project, PLAN_PUBLISH_FAILED, failed.event_id, goal_id,
                        publish_id, principal.principal_id,
                        {"publish_id": publish_id, "result": "failed",
                         "reason": failed.failure_reason})
            return failed
        return store.update_publish(replace(
            checking, status=PlanPublishStatus.READY,
            integration_workspace=workspace, preflight_fingerprint=result.fingerprint,
            preflight_result=summary, completed_at=utc_now(), failure_reason=None,
        ))

    def publish(self, project_name, goal_id, publish_id, *, principal):
        if self.policy_service is not None:
            self.policy_service.require(project_name, "publish.plan_publish_enabled")
        project = ProjectStore.from_name(self.projects_root, project_name)
        self.authorization.require(principal, Capability.PLAN_PUBLISH_EXECUTE, project_name)
        store = PlanStore(project)
        with store.operation_lock(goal_id):
            record = store.get_publish(goal_id, publish_id)
            if record.status == PlanPublishStatus.PUBLISHED:
                return record
            self._require_current_version(store, goal_id, record.plan_version_id)
            if record.status == PlanPublishStatus.AUTHORIZED:
                reconciled = self._reconcile_record(project, store, record)
                if reconciled.status in {PlanPublishStatus.PUBLISHED, PlanPublishStatus.FAILED}:
                    return reconciled
                record = reconciled
            elif record.status == PlanPublishStatus.READY:
                record = store.update_publish(replace(
                    record, status=PlanPublishStatus.AUTHORIZED,
                    authorized_by=principal.principal_id,
                    authorization_at=utc_now(), completed_at=None,
                ))
            else:
                raise InvalidPlanPublishTransition("plan_publish_not_ready")
            workspace = self._workspace(record.integration_workspace)
            if not record.preflight_fingerprint:
                raise InvalidPlanPublishTransition("plan_publish_preflight_incomplete")
            result = self.vcs.merge_snapshot(
                project.project_path, workspace, record.preflight_fingerprint,
                publish_id, principal.principal_id,
            )
            if not result.success:
                failed = store.update_publish(replace(
                    record, status=PlanPublishStatus.FAILED,
                    merge_commit=result.merge_commit,
                    target_head_before=result.target_head_before,
                    failure_reason=(
                        "plan_publish_target_stale"
                        if result.reason == "publish_target_stale" else result.reason
                    ),
                    completed_at=utc_now(), event_id=f"event_{uuid.uuid4().hex}",
                ))
                self._event(project, PLAN_PUBLISH_FAILED, failed.event_id, goal_id,
                            publish_id, principal.principal_id,
                            {"publish_id": publish_id, "result": "failed",
                             "reason": failed.failure_reason})
                return failed
            return self._complete(
                project, store, record, result.merge_commit,
                result.target_head_before, result.target_head_after,
            )

    def reconcile(self, project_name):
        project = ProjectStore.from_name(self.projects_root, project_name)
        store = PlanStore(project)
        goals, _ = store.scan_goals()
        output = []
        for goal in goals:
            records, _ = store.publishes(goal.goal_id)
            for record in records:
                if record.status != PlanPublishStatus.AUTHORIZED:
                    continue
                with store.operation_lock(goal.goal_id):
                    output.append(self._reconcile_record(
                        project, store, store.get_publish(goal.goal_id, record.publish_id)
                    ))
        return output

    def details(self, project_name, goal_id):
        project = ProjectStore.from_name(self.projects_root, project_name)
        store = PlanStore(project)
        integrations, integration_issues = store.integrations(goal_id)
        publishes, publish_issues = store.publishes(goal_id)
        return {
            "integrations": [item.to_dict() for item in integrations],
            "plan_publishes": [item.to_dict() for item in publishes],
            "issues": [item.error for item in [*integration_issues, *publish_issues]],
        }

    def _require_completed_plan(self, store, version, execution):
        versions, issues = store.versions(version.goal_id)
        if issues or not versions or max(item.version for item in versions) != version.version:
            raise InvalidPlanPublishTransition("plan_version_superseded")
        if execution.status != PlanExecutionStatus.COMPLETED:
            raise InvalidPlanPublishTransition("plan_not_review_complete")

    @staticmethod
    def _require_current_version(store, goal_id, version_id):
        versions, issues = store.versions(goal_id)
        if issues or not versions or max(versions, key=lambda item: item.version).version_id != version_id:
            raise InvalidPlanPublishTransition("plan_version_superseded")

    def _snapshot_set(self, project, store, version):
        links, issues = store.links(version.goal_id, version.version_id)
        if issues or len(links) != len(version.nodes):
            raise InvalidPlanPublishTransition("plan_linkage_inconsistent")
        mapping = {item.node_id: item for item in links}
        if set(mapping) != {item.node_id for item in version.nodes}:
            raise InvalidPlanPublishTransition("plan_linkage_inconsistent")
        order = tuple(self._topological(version))
        snapshots = []
        tasks = TaskStore(project)
        workspaces = WorkspaceStore(project)
        for node_id in order:
            link = mapping[node_id]
            task = tasks.get_task(link.task_id).state
            if (
                (not link.reused_task_id and task.plan_version_id != version.version_id)
                or (not link.reused_task_id and task.plan_node_id != node_id)
                or task.status != TaskStatus.SUCCEEDED
            ):
                raise InvalidPlanPublishTransition("plan_linkage_inconsistent")
            reviews, review_issues = ReviewStore(project).scan(task.id)
            if review_issues:
                raise InvalidPlanPublishTransition("plan_review_history_corrupt")
            accepted = [item for item in reviews if item.status == ReviewStatus.ACCEPTED]
            review = max(accepted, key=lambda item: item.completed_at or item.created_at, default=None)
            if review is None or not review.snapshot_commit:
                raise InvalidPlanPublishTransition("plan_node_not_accepted")
            if link.reused_task_id:
                provenance = link.accepted_snapshot or {}
                if (
                    link.task_id != link.reused_task_id
                    or provenance.get("review_id") != review.review_id
                    or provenance.get("snapshot_commit") != review.snapshot_commit
                    or provenance.get("workspace_id") != review.workspace_id
                ):
                    raise InvalidPlanPublishTransition("plan_reuse_provenance_mismatch")
            workspace = workspaces.get(task.id, review.workspace_id)
            if workspace.snapshot_commit != review.snapshot_commit:
                raise InvalidPlanPublishTransition("plan_snapshot_mismatch")
            noop = review.snapshot_commit == workspace.base_revision
            if noop:
                ordered = sorted(
                    reviews,
                    key=lambda item: (
                        item.completed_at or item.created_at,
                        item.review_id,
                    ),
                )
                evidence = accepted_snapshot(project, task.id)
                attempt = tasks.get_attempt(task.id, workspace.attempt)
                completion = attempt.get("completion_evidence") or {}
                expected = {
                    "review_id": review.review_id,
                    "workspace_id": workspace.workspace_id,
                    "snapshot_commit": review.snapshot_commit,
                    "base_revision": workspace.base_revision,
                }
                if (
                    not ordered
                    or ordered[-1].review_id != review.review_id
                    or ordered[-1].status != ReviewStatus.ACCEPTED
                    or evidence != expected
                    or workspace.changed_files
                    or workspace.insertions != 0
                    or workspace.deletions != 0
                    or completion.get("mutation_required") is not False
                    or completion.get("workspace_effect") != "no_changes"
                    or completion.get("effective_outcome") != "completed"
                    or completion.get("process_success") is not True
                    or (
                        link.reused_task_id
                        and any(
                            (link.accepted_snapshot or {}).get(key) != value
                            for key, value in expected.items()
                        )
                    )
                ):
                    raise InvalidPlanPublishTransition(
                        "plan_noop_snapshot_provenance_invalid"
                    )
            summary = self.vcs.snapshot_diff_summary(
                project.project_path,
                workspace.base_revision,
                review.snapshot_commit,
                allow_noop=noop,
            )
            snapshots.append(PlanNodeSnapshot(
                node_id, task.id, workspace.workspace_id, review.review_id,
                review.snapshot_commit, workspace.base_revision,
                tuple(summary.get("changed_files") or ()),  # pyright: ignore[reportArgumentType]  # baseline: see quality report
                int(summary.get("insertions") or 0),  # pyright: ignore[reportArgumentType]  # baseline: see quality report
                int(summary.get("deletions") or 0),  # pyright: ignore[reportArgumentType]  # baseline: see quality report
            ))
        return tuple(snapshots), order

    @staticmethod
    def _topological(version):
        indegree = {item.node_id: 0 for item in version.nodes}
        adjacency = {item.node_id: [] for item in version.nodes}
        for edge in version.edges:
            indegree[edge.to_node] += 1
            adjacency[edge.from_node].append(edge.to_node)
        ready = sorted(item for item, degree in indegree.items() if degree == 0)
        output = []
        while ready:
            node = ready.pop(0); output.append(node)
            for target in sorted(adjacency[node]):
                indegree[target] -= 1
                if indegree[target] == 0: ready.append(target); ready.sort()
        return output

    @staticmethod
    def _workspace(value):
        if not isinstance(value, dict):
            raise InvalidPlanPublishTransition("plan_integration_workspace_missing")
        return IntegrationWorkspaceState.from_dict(value)

    def _reconcile_record(self, project, store, record):
        workspace = self._workspace(record.integration_workspace)
        result = self.vcs.reconcile_merge(project.project_path, workspace, record.publish_id)
        if result.outcome == "published":
            return self._complete(
                project, store, record, result.merge_commit,
                record.expected_target_head, result.target_head,
            )
        if result.outcome == "uncertain":
            failed = store.update_publish(replace(
                record, status=PlanPublishStatus.FAILED,
                failure_reason="plan_publish_reconciliation_uncertain",
                merge_commit=result.merge_commit, target_head_after=result.target_head,
                completed_at=utc_now(), event_id=f"event_{uuid.uuid4().hex}",
            ))
            self._event(project, PLAN_PUBLISH_FAILED, failed.event_id, record.goal_id,
                        record.publish_id, record.authorized_by or "service:reconciler",
                        {"publish_id": record.publish_id, "result": "failed",
                         "reason": failed.failure_reason})
            return failed
        return record

    def _complete(self, project, store, record, merge_commit, before, after):
        if not merge_commit or after != merge_commit:
            raise InvalidPlanPublishTransition("plan_publish_provenance_incomplete")
        event_id = record.event_id or f"event_{uuid.uuid4().hex}"
        completed = store.update_publish(replace(
            record, status=PlanPublishStatus.PUBLISHED,
            merge_commit=merge_commit, target_head_before=before,
            target_head_after=after, completed_at=utc_now(), published_at=utc_now(),
            failure_reason=None, event_id=event_id,
        ))
        self._event(project, PLAN_PUBLISH_COMPLETED, event_id, record.goal_id,
                    record.publish_id, record.authorized_by or "service:reconciler",
                    {"publish_id": record.publish_id,
                     "integration_id": record.integration_id,
                     "merge_commit": merge_commit, "result": "published"})
        return completed

    def _event(self, project, name, event_id, goal_id, run_id, actor, payload):
        record = OutboxStore(project).create(OutboxRecord(
            1, event_id, name, "project", project.project_name,
            goal_id, run_id, actor, utc_now(), payload,
        ))
        EventOutboxReconciler(
            TaskStore(project), self.dispatcher_factory(project), retry_seconds=0
        ).deliver(record.event_id)
