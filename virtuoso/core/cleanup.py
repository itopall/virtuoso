"""Preserve-first retention planning and authorized cleanup orchestration."""

import hashlib
import json
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

from virtuoso.storage.cleanup_store import CleanupStore, InvalidCleanupTransition
from virtuoso.storage.outbox import OutboxRecord, OutboxStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.publish_store import PublishStore
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.requirement_store import RequirementStore
from virtuoso.storage.review_store import ReviewStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.workspace_store import WorkspaceStore
from virtuoso.vcs.base import PublishVCS

from .authorization import AuthorizationDenied, AuthorizationService, Capability, Principal
from .events import (
    AUTHORIZATION_DENIED,
    CLEANUP_AUTHORIZED,
    CLEANUP_COMPLETED,
    CLEANUP_FAILED,
    CLEANUP_PLAN_CREATED,
    EventDispatcher,
)
from .models import (
    CleanupAction,
    CleanupActionStatus,
    CleanupActionType,
    CleanupCandidate,
    CleanupPlan,
    CleanupPlanStatus,
    Event,
    IntegrationWorkspaceState,
    PublishStatus,
    RetentionPolicy,
    ReviewStatus,
    RunStatus,
    TaskStatus,
    WorkspaceStatus,
)
from .outbox import EventOutboxReconciler
from .read_only_report import is_read_only_no_changes
from .workspaces import TaskWorkspaceManager


ACTIVE_TASK = {
    TaskStatus.QUEUED,
    TaskStatus.RUNNING,
    TaskStatus.CANCEL_REQUESTED,
    TaskStatus.RETRY_WAIT,
}
ACTIVE_RUN = {RunStatus.STARTING, RunStatus.RUNNING, RunStatus.CANCEL_REQUESTED}
ACTIVE_PUBLISH = {
    PublishStatus.PROPOSED,
    PublishStatus.CHECKING,
    PublishStatus.READY,
    PublishStatus.AUTHORIZED,
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _age(value: Optional[str]) -> int:
    if not value:
        return 0
    try:
        observed = datetime.fromisoformat(value)
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
        return max(0, int((datetime.now(timezone.utc) - observed).total_seconds()))
    except ValueError:
        return 0


def _digest(payload: dict) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


class CleanupService:
    def __init__(
        self,
        *,
        projects_root,
        policy: RetentionPolicy,
        authorization: AuthorizationService,
        workspace_manager: TaskWorkspaceManager,
        publish_vcs: PublishVCS,
        dispatcher_factory: Callable[[ProjectStore], EventDispatcher],
    ) -> None:
        if policy.auto_cleanup:
            raise ValueError("Automatic cleanup is forbidden")
        self.projects_root = projects_root
        self.policy = policy
        self.authorization = authorization
        self.workspace_manager = workspace_manager
        self.publish_vcs = publish_vcs
        self.dispatcher_factory = dispatcher_factory

    def discover_candidates(
        self, project_name: str, *, principal: Principal
    ) -> list[CleanupCandidate]:
        project = ProjectStore.from_name(self.projects_root, project_name)
        self._require(project, principal, Capability.CLEANUP_READ, "project", project_name)
        return self._discover(project)

    def list_plans(self, project_name: str, *, principal: Principal):
        project = ProjectStore.from_name(self.projects_root, project_name)
        self._require(project, principal, Capability.CLEANUP_READ, "project", project_name)
        return CleanupStore(project).scan()

    def get_plan(self, project_name: str, plan_id: str, *, principal: Principal):
        project = ProjectStore.from_name(self.projects_root, project_name)
        self._require(project, principal, Capability.CLEANUP_READ, "cleanup_plan", plan_id)
        return CleanupStore(project).get(plan_id)

    def create_plan(
        self,
        project_name: str,
        *,
        principal: Principal,
        candidate_ids: Optional[Iterable[str]] = None,
    ) -> CleanupPlan:
        project = ProjectStore.from_name(self.projects_root, project_name)
        self._require(project, principal, Capability.CLEANUP_PLAN, "project", project_name)
        selected_ids = set(candidate_ids or ())
        candidates = self._discover(project)
        eligible = [
            item for item in candidates
            if item.eligible and (not selected_ids or item.candidate_id in selected_ids)
        ]
        unknown = selected_ids.difference(item.candidate_id for item in candidates)
        if unknown:
            raise ValueError("cleanup_candidate_unknown")
        actions = [
            CleanupAction(
                action_id=f"action_{uuid.uuid4().hex}",
                action_type=item.action_type,
                resource_id=item.resource_id,
                task_id=item.task_id,
                path=item.path,
                branch=item.branch,
                category=item.category,
                expected=dict(item.expected),
                estimated_reclaim_bytes=item.estimated_reclaim_bytes,
            )
            for item in eligible
        ]
        warnings = [
            f"{item.resource_id}:{item.reason}"
            for item in candidates if not item.eligible
        ][:100]
        if not actions:
            warnings.insert(0, "cleanup_no_eligible_actions")
        plan = CleanupPlan(
            schema_version=1,
            plan_id=f"cleanup_{uuid.uuid4().hex}",
            project=project.project_name,
            created_at=_now(),
            created_by=principal.principal_id,
            status=CleanupPlanStatus.READY,
            actions=actions,
            warnings=warnings,
            estimated_reclaim_bytes=sum(item.estimated_reclaim_bytes for item in actions),
        )
        CleanupStore(project).create(plan)
        self._event(project, plan, CLEANUP_PLAN_CREATED, principal, "planned")
        return plan

    def execute_plan(
        self, project_name: str, plan_id: str, *, principal: Principal
    ) -> CleanupPlan:
        project = ProjectStore.from_name(self.projects_root, project_name)
        self._require(project, principal, Capability.CLEANUP_EXECUTE, "cleanup_plan", plan_id)
        store = CleanupStore(project)
        with store.operation_lock(plan_id):
            plan = store.get(plan_id)
            if plan.status == CleanupPlanStatus.EXECUTED:
                return plan
            if plan.status == CleanupPlanStatus.FAILED:
                return plan
            if plan.status == CleanupPlanStatus.READY:
                if not plan.actions:
                    raise InvalidCleanupTransition("Cleanup plan has no actions")
                plan = store.update(replace(
                    plan,
                    status=CleanupPlanStatus.AUTHORIZED,
                    authorized_by=principal.principal_id,
                    authorized_at=_now(),
                ))
                self._event(project, plan, CLEANUP_AUTHORIZED, principal, "authorized")
            if plan.status != CleanupPlanStatus.AUTHORIZED:
                raise InvalidCleanupTransition("Cleanup plan is not executable")

            plan = self._reconcile_removed(project, store, plan)
            if all(item.status == CleanupActionStatus.EXECUTED for item in plan.actions):
                return self._complete(project, store, plan, principal)

            fresh = self._fresh_candidates(project)
            for action in plan.actions:
                if action.status != CleanupActionStatus.PENDING:
                    continue
                candidate = fresh.get((action.action_type, action.resource_id))
                if (
                    candidate is None
                    or not candidate.eligible
                    or candidate.path != action.path
                    or candidate.expected != action.expected
                ):
                    return self._fail(
                        project, store, plan, principal, "cleanup_plan_stale"
                    )

            for index, action in enumerate(plan.actions):
                if action.status != CleanupActionStatus.PENDING:
                    continue
                removal = self._remove(project, action, plan.plan_id)
                if not removal.success:
                    failed_action = replace(
                        action,
                        status=CleanupActionStatus.FAILED,
                        result_reason=removal.reason or "cleanup_failed",
                        completed_at=_now(),
                    )
                    actions = list(plan.actions)
                    actions[index] = failed_action
                    plan = store.update(replace(plan, actions=actions))
                    return self._fail(
                        project,
                        store,
                        plan,
                        principal,
                        removal.reason or "cleanup_failed",
                    )
                self._mark_resource_removed(project, action, plan.plan_id)
                completed = replace(
                    action,
                    status=CleanupActionStatus.EXECUTED,
                    result_reason="cleanup_removed" if removal.removed else "cleanup_already_removed",
                    actual_reclaim_bytes=removal.reclaimed_bytes,
                    completed_at=_now(),
                )
                actions = list(plan.actions)
                actions[index] = completed
                plan = store.update(replace(
                    plan,
                    actions=actions,
                    actual_reclaim_bytes=sum(item.actual_reclaim_bytes for item in actions),
                ))
            return self._complete(project, store, plan, principal)

    def reconcile(self, project_name: str) -> list[CleanupPlan]:
        project = ProjectStore.from_name(self.projects_root, project_name)
        store = CleanupStore(project)
        plans, _ = store.scan()
        reconciled = []
        for plan in plans:
            if plan.status != CleanupPlanStatus.AUTHORIZED:
                continue
            with store.operation_lock(plan.plan_id):
                current = store.get(plan.plan_id)
                updated = self._reconcile_removed(project, store, current)
                if all(item.status == CleanupActionStatus.EXECUTED for item in updated.actions):
                    # Reconciliation finalizes proven removals but never starts another.
                    updated = self._complete(project, store, updated, None)
                reconciled.append(updated)
        return reconciled

    def _discover(self, project: ProjectStore) -> list[CleanupCandidate]:
        candidates = self._task_candidates(project)
        candidates.extend(self._integration_candidates(project))
        candidates.extend(self._plan_integration_candidates(project))
        return sorted(candidates, key=lambda item: (item.action_type.value, item.resource_id))

    def _task_candidates(self, project: ProjectStore) -> list[CleanupCandidate]:
        tasks = TaskStore(project)
        workspaces, workspace_issues = WorkspaceStore(project).scan()
        corrupt = {item.path.parent.parent.name for item in workspace_issues}
        results = []
        for workspace in workspaces:
            try:
                task = tasks.get_task(workspace.task_id).state
                runs, run_issues = tasks.scan_runs(workspace.task_id)
                reviews, review_issues = ReviewStore(project).scan(workspace.task_id)
                publishes, publish_issues = PublishStore(project).scan(workspace.task_id)
                resolutions, requirement_issues = RequirementStore(project).scan(
                    workspace.task_id
                )
                category, reason = self._task_category(
                    workspace, task, runs, reviews, publishes,
                    resolutions, requirement_issues,
                )
                if workspace.task_id in corrupt or run_issues or review_issues or publish_issues:
                    category, reason = None, "cleanup_metadata_corrupt"
                results.append(self._task_candidate(
                    project, workspace, task.status, category, reason
                ))
            except (OSError, ValueError, TypeError):
                results.append(self._unsafe_task_candidate(
                    project, workspace, "cleanup_metadata_corrupt"
                ))
        return results

    def _task_category(
        self, workspace, task, runs, reviews, publishes,
        resolutions=(), requirement_issues=(),
    ):
        if workspace.cleanup_status == "removed":
            return None, "workspace_removed"
        if task.status in ACTIVE_TASK or any(item.state.status in ACTIVE_RUN for item in runs):
            return None, "cleanup_task_active"
        if workspace.status != WorkspaceStatus.COMPLETED:
            return None, "cleanup_workspace_not_terminal"
        linked_publish = [item for item in publishes if item.workspace_id == workspace.workspace_id]
        if any(item.status in ACTIVE_PUBLISH for item in linked_publish):
            return None, "cleanup_publish_active"
        published = [item for item in linked_publish if item.status == PublishStatus.PUBLISHED]
        linked_review = [item for item in reviews if item.workspace_id == workspace.workspace_id]
        if published:
            record = published[-1]
            review = next((item for item in linked_review if item.review_id == record.review_id), None)
            if (
                review is None
                or review.status != ReviewStatus.ACCEPTED
                or not workspace.snapshot_commit
                or record.snapshot_commit != workspace.snapshot_commit
                or not record.merge_commit
            ):
                return None, "cleanup_provenance_incomplete"
            return "published_task_workspace", "retention_eligible"
        if any(item.status == ReviewStatus.REJECTED for item in linked_review):
            return "rejected_task_workspace", "retention_eligible"
        if any(item.status == ReviewStatus.REWORK_REQUESTED for item in linked_review):
            newer = any(item.attempt > workspace.attempt for item in self._workspace_records(project=None, workspace=workspace))
            if newer:
                return "rework_superseded_workspace", "retention_eligible"
        accepted = [
            item for item in linked_review
            if item.status == ReviewStatus.ACCEPTED
            and item.snapshot_commit
            and item.snapshot_commit == workspace.snapshot_commit
        ]
        if accepted:
            # Since #67 an accepted read-only no-change task never gets a publish
            # record (older ones may hold a failed ``publish_no_changes`` one;
            # active and published records returned above), so it is terminal
            # here. Anything short of the full fail-closed predicate falls
            # through and stays preserved.
            if requirement_issues:
                return None, "cleanup_metadata_corrupt"
            if is_read_only_no_changes(
                task, [item.state for item in runs], resolutions, workspace,
                requirement_issues=requirement_issues,
            ):
                return "accepted_read_only_task_workspace", "retention_eligible"
        if workspace.composed_base_commit and task.plan_version_id:
            try:
                execution = PlanStore(self.project_from_workspace(workspace)).get_execution(
                    task.goal_id, task.plan_version_id
                )
                if execution.status.value == "completed":
                    return "completed_plan_composed_base", "retention_eligible"
                if execution.status.value in {"blocked", "cancelled", "superseded"}:
                    return "blocked_plan_composed_base", "retention_eligible"
            except (OSError, ValueError, TypeError):
                return None, "cleanup_metadata_corrupt"
        if task.status in {TaskStatus.FAILED, TaskStatus.BLOCKED}:
            return "failed_workspace", "retention_eligible"
        if task.status == TaskStatus.CANCELLED:
            return "cancelled_workspace", "retention_eligible"
        return None, "cleanup_history_not_terminal"

    def _workspace_records(self, project, workspace):
        # project is recovered from the configured root to keep classification local.
        selected = ProjectStore.from_name(self.projects_root, workspace.project)
        records, _ = WorkspaceStore(selected).scan(workspace.task_id)
        return records

    def project_from_workspace(self, workspace):
        return ProjectStore.from_name(self.projects_root, workspace.project)

    def _task_candidate(self, project, workspace, task_status, category, reason):
        inspection = self.workspace_manager.inspect_for_cleanup(project, workspace)
        age = _age(workspace.completed_at or workspace.created_at)
        rule = self.policy.categories.get(category) if category else None
        eligible = bool(
            rule
            and rule.eligible
            and age >= rule.min_age_seconds
            and inspection.valid
            and inspection.exists
            and inspection.clean
        )
        selected_reason = reason
        if rule and not rule.eligible:
            selected_reason = "retention_preserve_policy"
        elif rule and age < rule.min_age_seconds:
            selected_reason = "retention_too_young"
        elif not inspection.valid:
            selected_reason = inspection.reason or "cleanup_workspace_invalid"
        elif not inspection.exists:
            selected_reason = "cleanup_workspace_missing"
        elif not inspection.clean:
            selected_reason = "cleanup_workspace_dirty"
        expected_payload = {
            "workspace_status": workspace.status.value,
            "task_status": task_status.value,
            "path": workspace.path,
            "branch": workspace.branch,
            "head": inspection.head,
            "vcs_fingerprint": inspection.fingerprint,
            "metadata_fingerprint": _digest(workspace.to_dict()),
            "retention_policy_id": self.policy.policy_id,
        }
        return CleanupCandidate(
            f"task:{workspace.workspace_id}",
            project.project_name,
            CleanupActionType.REMOVE_TASK_WORKTREE,
            workspace.workspace_id,
            workspace.task_id,
            category or "preserved_task_workspace",
            workspace.path,
            workspace.branch,
            age,
            eligible,
            "retention_eligible" if eligible else selected_reason,
            inspection.estimated_bytes,
            ["task_branch_preserved"],
            expected_payload,
        )

    def _unsafe_task_candidate(self, project, workspace, reason):
        return CleanupCandidate(
            f"task:{workspace.workspace_id}", project.project_name,
            CleanupActionType.REMOVE_TASK_WORKTREE, workspace.workspace_id,
            workspace.task_id, "preserved_task_workspace", workspace.path,
            workspace.branch, 0, False, reason,
        )

    def _integration_candidates(self, project):
        publishes, issues = PublishStore(project).scan_all()
        if issues:
            return []
        results = []
        categories = {
            PublishStatus.PUBLISHED: "published_integration_workspace",
            PublishStatus.CONFLICTED: "conflicted_integration_workspace",
            PublishStatus.VALIDATION_FAILED: "validation_failed_integration_workspace",
            PublishStatus.FAILED: "failed_integration_workspace",
        }
        for publish in publishes:
            workspace = publish.integration_workspace
            if workspace is None:
                continue
            category = categories.get(publish.status)
            inspection = self.publish_vcs.inspect_integration_for_cleanup(
                project.project_path, workspace
            )
            age = _age(publish.completed_at or workspace.created_at)
            rule = self.policy.categories.get(category) if category else None
            eligible = bool(
                category
                and workspace.cleanup_status != "removed"
                and rule
                and rule.eligible
                and age >= rule.min_age_seconds
                and inspection.valid
                and inspection.exists
                and inspection.clean
            )
            reason = "retention_eligible" if eligible else "cleanup_publish_active"
            if workspace.cleanup_status == "removed":
                reason = "workspace_removed"
            elif rule and not rule.eligible:
                reason = "retention_preserve_policy"
            elif rule and age < rule.min_age_seconds:
                reason = "retention_too_young"
            elif not inspection.valid:
                reason = inspection.reason or "cleanup_workspace_invalid"
            elif not inspection.exists:
                reason = "cleanup_workspace_missing"
            elif not inspection.clean:
                reason = "cleanup_workspace_dirty"
            expected = {
                "publish_status": publish.status.value,
                "workspace_status": workspace.status,
                "path": workspace.path,
                "head": inspection.head,
                "vcs_fingerprint": inspection.fingerprint,
                "metadata_fingerprint": _digest(publish.to_dict()),
                "retention_policy_id": self.policy.policy_id,
            }
            results.append(CleanupCandidate(
                f"integration:{publish.publish_id}", project.project_name,
                CleanupActionType.REMOVE_INTEGRATION_WORKTREE, publish.publish_id,
                publish.task_id, category or "preserved_integration_workspace",
                workspace.path, None, age, eligible, reason,
                inspection.estimated_bytes, ["publish_history_preserved"], expected,
            ))
        return results

    def _plan_integration_candidates(self, project):
        store = PlanStore(project); goals, goal_issues = store.scan_goals()
        if goal_issues: return []
        results=[]
        for goal in goals:
            integrations, integration_issues=store.integrations(goal.goal_id)
            publishes, publish_issues=store.publishes(goal.goal_id)
            if integration_issues or publish_issues: continue
            published_ids={item.integration_id for item in publishes if item.status.value=="published"}
            for record in integrations:
                if not record.integration_workspace: continue
                workspace=IntegrationWorkspaceState.from_dict(record.integration_workspace)
                inspection=self.publish_vcs.inspect_integration_for_cleanup(project.project_path,workspace)
                category=("plan_integration_conflict" if record.status.value=="conflicted" else "plan_integration_workspace")
                terminal=record.status.value=="conflicted" or record.integration_id in published_ids
                age=_age(record.completed_at or record.created_at); rule=self.policy.categories.get(category)
                eligible=bool(terminal and workspace.cleanup_status!="removed" and rule and rule.eligible and age>=rule.min_age_seconds and inspection.valid and inspection.exists and inspection.clean)
                reason="retention_eligible" if eligible else "cleanup_plan_integration_not_terminal"
                if workspace.cleanup_status=="removed":reason="workspace_removed"
                elif rule and not rule.eligible:reason="retention_preserve_policy"
                elif rule and age<rule.min_age_seconds:reason="retention_too_young"
                elif not inspection.valid:reason=inspection.reason or "cleanup_workspace_invalid"
                elif not inspection.exists:reason="cleanup_workspace_missing"
                elif not inspection.clean:reason="cleanup_workspace_dirty"
                expected={"integration_status":record.status.value,"path":workspace.path,"head":inspection.head,"vcs_fingerprint":inspection.fingerprint,"metadata_fingerprint":_digest(record.to_dict()),"retention_policy_id":self.policy.policy_id}
                results.append(CleanupCandidate(f"integration:{record.integration_id}",project.project_name,CleanupActionType.REMOVE_INTEGRATION_WORKTREE,record.integration_id,goal.goal_id,category,workspace.path,None,age,eligible,reason,inspection.estimated_bytes,["plan_history_preserved"],expected))
            for record in publishes:
                if not record.integration_workspace: continue
                workspace=IntegrationWorkspaceState.from_dict(record.integration_workspace)
                inspection=self.publish_vcs.inspect_integration_for_cleanup(project.project_path,workspace)
                category="plan_integration_workspace"; terminal=record.status.value in {"published","failed","conflicted","cancelled"}
                age=_age(record.completed_at or record.created_at); rule=self.policy.categories.get(category)
                eligible=bool(terminal and workspace.cleanup_status!="removed" and rule and rule.eligible and age>=rule.min_age_seconds and inspection.valid and inspection.exists and inspection.clean)
                reason="retention_eligible" if eligible else "cleanup_plan_publish_active"
                if workspace.cleanup_status=="removed":reason="workspace_removed"
                elif rule and not rule.eligible:reason="retention_preserve_policy"
                elif rule and age<rule.min_age_seconds:reason="retention_too_young"
                elif not inspection.valid:reason=inspection.reason or "cleanup_workspace_invalid"
                elif not inspection.exists:reason="cleanup_workspace_missing"
                elif not inspection.clean:reason="cleanup_workspace_dirty"
                expected={"publish_status":record.status.value,"path":workspace.path,"head":inspection.head,"vcs_fingerprint":inspection.fingerprint,"metadata_fingerprint":_digest(record.to_dict()),"retention_policy_id":self.policy.policy_id}
                results.append(CleanupCandidate(f"integration:{record.publish_id}",project.project_name,CleanupActionType.REMOVE_INTEGRATION_WORKTREE,record.publish_id,goal.goal_id,category,workspace.path,None,age,eligible,reason,inspection.estimated_bytes,["plan_publish_history_preserved"],expected))
        return results

    def _fresh_candidates(self, project):
        return {
            (item.action_type, item.resource_id): item
            for item in self._discover(project)
        }

    def _remove(self, project, action, plan_id):
        fingerprint = action.expected.get("vcs_fingerprint")
        if not isinstance(fingerprint, str):
            raise InvalidCleanupTransition("Cleanup fingerprint missing")
        if action.action_type == CleanupActionType.REMOVE_TASK_WORKTREE:
            workspace = self._workspace(project, action.resource_id)
            return self.workspace_manager.remove_worktree(
                project, workspace, fingerprint, plan_id
            )
        if action.action_type == CleanupActionType.REMOVE_INTEGRATION_WORKTREE:
            publish = self._integration_resource(project, action.resource_id)
            return self.publish_vcs.remove_integration_worktree(
                project.project_path, publish, fingerprint, plan_id
            )
        raise InvalidCleanupTransition("Branch deletion is not implemented")

    def _reconcile_removed(self, project, store, plan):
        actions = list(plan.actions)
        changed = False
        for index, action in enumerate(actions):
            if action.status != CleanupActionStatus.PENDING:
                continue
            inspection = self._inspect_action(project, action)
            if inspection.valid and not inspection.exists:
                self._mark_resource_removed(project, action, plan.plan_id)
                actions[index] = replace(
                    action,
                    status=CleanupActionStatus.EXECUTED,
                    result_reason="cleanup_reconciled",
                    completed_at=_now(),
                )
                changed = True
        return store.update(replace(plan, actions=actions)) if changed else plan

    def _inspect_action(self, project, action):
        if action.action_type == CleanupActionType.REMOVE_TASK_WORKTREE:
            return self.workspace_manager.inspect_for_cleanup(
                project, self._workspace(project, action.resource_id)
            )
        publish = self._integration_resource(project, action.resource_id)
        return self.publish_vcs.inspect_integration_for_cleanup(
            project.project_path, publish
        )

    def _mark_resource_removed(self, project, action, plan_id):
        removed_at = _now()
        if action.action_type == CleanupActionType.REMOVE_TASK_WORKTREE:
            workspace = self._workspace(project, action.resource_id)
            WorkspaceStore(project).update(
                workspace.task_id,
                workspace.workspace_id,
                cleanup_status="removed",
                removed_at=removed_at,
                cleanup_plan_id=plan_id,
            )
            return
        if action.resource_id.startswith(("integration_","plan_publish_")):
            store=PlanStore(project); goals,_=store.scan_goals()
            selected=[]
            for goal in goals:
                try:
                    record=(store.get_integration(goal.goal_id,action.resource_id) if action.resource_id.startswith("integration_") else store.get_publish(goal.goal_id,action.resource_id)); selected.append((record,goal.goal_id))
                except FileNotFoundError:pass
            if len(selected)!=1:raise InvalidCleanupTransition("cleanup_workspace_missing")
            record,goal_id=selected[0]; workspace=IntegrationWorkspaceState.from_dict(record.integration_workspace)
            updated=replace(workspace,cleanup_status="removed",removed_at=removed_at,cleanup_plan_id=plan_id)
            if action.resource_id.startswith("integration_"):store.update_integration(replace(record,integration_workspace=updated.to_dict()))
            else:store.update_publish(replace(record,integration_workspace=updated.to_dict()))
            return
        publish, workspace = self._publish(project, action.resource_id)
        integration = replace(
            workspace,
            cleanup_status="removed",
            removed_at=removed_at,
            cleanup_plan_id=plan_id,
        )
        PublishStore(project).update(replace(publish, integration_workspace=integration))

    def _workspace(self, project, workspace_id):
        records, issues = WorkspaceStore(project).scan()
        if issues:
            raise InvalidCleanupTransition("cleanup_metadata_corrupt")
        selected = [item for item in records if item.workspace_id == workspace_id]
        if len(selected) != 1:
            raise InvalidCleanupTransition("cleanup_workspace_missing")
        return selected[0]

    def _publish(self, project, publish_id):
        records, issues = PublishStore(project).scan_all()
        if issues:
            raise InvalidCleanupTransition("cleanup_metadata_corrupt")
        selected = [item for item in records if item.publish_id == publish_id]
        workspace = selected[0].integration_workspace if len(selected) == 1 else None
        if workspace is None:
            raise InvalidCleanupTransition("cleanup_workspace_missing")
        return selected[0], workspace

    def _integration_resource(self,project,resource_id) -> IntegrationWorkspaceState:
        if resource_id.startswith(("integration_","plan_publish_")):
            store=PlanStore(project); goals,_=store.scan_goals(); selected=[]
            for goal in goals:
                try:selected.append(store.get_integration(goal.goal_id,resource_id) if resource_id.startswith("integration_") else store.get_publish(goal.goal_id,resource_id))
                except FileNotFoundError:pass
            if len(selected)!=1 or not selected[0].integration_workspace:raise InvalidCleanupTransition("cleanup_workspace_missing")
            return IntegrationWorkspaceState.from_dict(selected[0].integration_workspace)
        _,workspace=self._publish(project,resource_id); return workspace

    def _complete(self, project, store, plan, principal):
        if plan.status == CleanupPlanStatus.EXECUTED:
            return plan
        event_id = plan.event_id or f"event_{uuid.uuid4().hex}"
        completed = store.update(replace(
            plan,
            status=CleanupPlanStatus.EXECUTED,
            executed_at=_now(),
            actual_reclaim_bytes=sum(item.actual_reclaim_bytes for item in plan.actions),
            event_id=event_id,
        ))
        self._event(
            project, completed, CLEANUP_COMPLETED,
            principal or (completed.authorized_by or "service:reconciler"),
            "executed", event_id=event_id,
        )
        return completed

    def _fail(self, project, store, plan, principal, reason):
        event_id = plan.event_id or f"event_{uuid.uuid4().hex}"
        failed = store.update(replace(
            plan,
            status=CleanupPlanStatus.FAILED,
            executed_at=_now(),
            failure_reason=reason,
            event_id=event_id,
        ))
        self._event(project, failed, CLEANUP_FAILED, principal, "failed", reason, event_id)
        return failed

    def _require(self, project, principal, capability, resource_type, resource_id):
        try:
            self.authorization.require(principal, capability, project.project_name)
        except AuthorizationDenied as error:
            self.dispatcher_factory(project).emit(Event(
                AUTHORIZATION_DENIED, _now(), project.project_name,
                payload={
                    "principal_id": principal.principal_id,
                    "principal_type": principal.principal_type.value,
                    "principal_source": principal.source.value,
                    "capability": capability.value,
                    "project": project.project_name,
                    "resource_type": resource_type,
                    "resource_id": resource_id[:128],
                    "reason": error.decision.reason,
                },
            ))
            raise

    def _event(
        self, project, plan, event_name, principal, result,
        reason=None, event_id=None,
    ):
        if isinstance(principal, Principal):
            principal_id = principal.principal_id
            identity = {
                "principal_id": principal_id,
                "principal_type": principal.principal_type.value,
                "principal_source": principal.source.value,
            }
        else:
            principal_id = str(principal)[:128]
            identity = {"principal_id": principal_id}
        selected = event_id or f"event_{uuid.uuid4().hex}"
        payload = {
            "plan_id": plan.plan_id,
            "project": project.project_name,
            "action_count": len(plan.actions),
            "executed_action_count": sum(
                item.status == CleanupActionStatus.EXECUTED for item in plan.actions
            ),
            "estimated_reclaim_bytes": plan.estimated_reclaim_bytes,
            "actual_reclaim_bytes": plan.actual_reclaim_bytes,
            "result": result,
            "reason": reason,
            **identity,
        }
        record = OutboxStore(project).create(OutboxRecord(
            1, selected, event_name, "project", project.project_name,
            plan.plan_id, plan.plan_id, principal_id, _now(), payload,
        ))
        EventOutboxReconciler(
            TaskStore(project), self.dispatcher_factory(project), retry_seconds=0
        ).deliver(record.event_id)
