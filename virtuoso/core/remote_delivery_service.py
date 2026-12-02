"""Human-authorized remote delivery and pull-request application boundary."""

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from virtuoso.storage.operation_journal import (
    FilesystemOperation,
    FilesystemOperationJournal,
)
from virtuoso.storage.outbox import OutboxRecord, OutboxStore
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.publish_store import PublishStore
from virtuoso.storage.remote_delivery_store import RemoteDeliveryStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.git_command import DEFAULT_PROTOCOLS
from virtuoso.vcs.target_sync import GitTargetSync, TargetSyncError

from .authorization import AuthorizationService, Capability, PrincipalType
from .models import PublishStatus
from .outbox import EventOutboxReconciler
from .planning import PlanPublishStatus
from .redaction import ConservativeContextRedactor
from .remote_delivery import (
    PullRequestRecord,
    PullRequestStatus,
    RemoteDeliveryRecord,
    RemoteDeliveryStatus,
    RemoteSubjectType,
    safe_pr_url,
    stable_remote_id,
    validate_branch,
    validate_commit,
    validate_remote_name,
    RemoteCancellationRecord,
)


REMOTE_DELIVERY_EVENTS = (
    "remote.delivery_proposed",
    "remote.delivery_ready",
    "remote.delivery_pushed",
    "remote.delivery_failed",
    "remote.pr_proposed",
    "remote.pr_created",
    "remote.pr_failed",
    "remote.pr_state_observed",
    "remote.delivery_cancelled",
    "remote.pr_cancelled",
    "remote.target_synced",
)


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


class RemoteDeliveryError(RuntimeError):
    pass


class RemoteDeliveryService:
    """Keeps local publish, push, PR creation, and remote merge distinct."""

    def __init__(
        self,
        *,
        projects_root: Path,
        authorization: AuthorizationService,
        git_provider,
        pr_provider,
        dispatcher_factory,
        runtime,
        enabled: bool = False,
        github_pr_enabled: bool = False,
        allowed_remotes=(),
        default_remote: Optional[str] = None,
        redactor=None,
        policy_service=None,
        target_sync=None,
    ):
        self.projects_root = Path(projects_root).resolve()
        self.authorization = authorization
        self.git_provider = git_provider
        self.pr_provider = pr_provider
        self.dispatcher_factory = dispatcher_factory
        self.runtime = runtime
        self.enabled = bool(enabled)
        self.github_pr_enabled = bool(github_pr_enabled)
        self.allowed_remotes = tuple(sorted(set(allowed_remotes)))
        for item in self.allowed_remotes:
            validate_remote_name(item)
        self.default_remote = validate_remote_name(default_remote) if default_remote else None
        self.redactor = redactor or ConservativeContextRedactor()
        self.policy_service = policy_service
        self.target_sync = target_sync or GitTargetSync(
            protocols=getattr(git_provider, "protocols", DEFAULT_PROTOCOLS)
        )
        if self.default_remote and self.default_remote not in self.allowed_remotes:
            raise ValueError("default_remote_not_allowed")

    def discover_remotes(self, project_name, principal):
        project = self._project(project_name)
        self.authorization.require(principal, Capability.REMOTE_READ, project_name)
        return tuple(
            item for item in self._git().discover_remotes(project.project_path)
            if item["name"] in self.allowed_remotes
        )

    def create_delivery(
        self, project_name, subject_type, source_publish_id, principal,
        *, remote_name=None, remote_branch=None, target_branch=None,
    ):
        self._mutation(principal, Capability.REMOTE_DELIVERY_PROPOSE, project_name)
        project = self._project(project_name)
        subject = self._subject(project, RemoteSubjectType(subject_type), source_publish_id)
        remote = self._select_remote(project, remote_name)
        target = validate_branch(target_branch or subject["local_target_branch"])
        if self.policy_service:
            policy=self.policy_service.resolve(project_name).rules.remote_delivery
            if policy.allowed_remotes and remote["name"] not in policy.allowed_remotes: raise RemoteDeliveryError("remote_denied_by_project_policy")
            if policy.allowed_targets and target not in policy.allowed_targets: raise RemoteDeliveryError("remote_target_denied_by_project_policy")
        branch = validate_branch(
            remote_branch or self._default_branch(subject["subject_type"], source_publish_id),
            dedicated=True,
        )
        identity = stable_remote_id("delivery_", {
            "project": project_name, "subject_type": subject["subject_type"].value,
            "publish": source_publish_id, "commit": subject["source_commit"],
            "remote": remote["name"], "branch": branch, "target": target,
        })
        now = _utc_now()
        record = RemoteDeliveryRecord(
            1, identity, project_name, subject["subject_type"], source_publish_id,
            subject["source_commit"], subject["local_target_branch"],
            subject["local_target_head"], subject["source_provenance"],
            remote["name"], remote.get("repository_identity"),
            remote["redacted_url"], branch, target, RemoteDeliveryStatus.PROPOSED,
            principal.principal_id, now,
        )
        record = RemoteDeliveryStore(project).create_delivery(record)
        self._event(project, "remote.delivery_proposed", record.delivery_id,
                    principal.principal_id, record.created_at, self._delivery_payload(record),
                    stable_remote_id("event_", {"event": "remote.delivery_proposed", "delivery": record.delivery_id}))
        return record

    def preflight_delivery(self, project_name, delivery_id, principal):
        self._mutation(principal, Capability.REMOTE_DELIVERY_PREFLIGHT, project_name)
        project = self._project(project_name)
        store = RemoteDeliveryStore(project)
        with store.lock(delivery_id, "preflight"):
            record = store.get_delivery(delivery_id)
            if record.status in {RemoteDeliveryStatus.PUSHED, RemoteDeliveryStatus.CANCELLED}:
                raise RemoteDeliveryError("remote_delivery_terminal")
            self._allowed(record.remote_name)
            store.update_delivery_locked(replace(record, status=RemoteDeliveryStatus.CHECKING))
            result = self._git().inspect(
                project.project_path, record.remote_name, record.remote_branch,
                record.target_branch, record.source_commit, record.local_target_head,
            )
            reason = result.reason
            if result.success and result.divergence in {"remote_target_ahead", "diverged", "unknown"}:
                reason = "remote_target_" + result.divergence.removeprefix("remote_target_")
            ready = result.success and reason is None
            now = _utc_now()
            updated = replace(
                record,
                status=RemoteDeliveryStatus.READY if ready else RemoteDeliveryStatus.FAILED,
                preflight_at=now,
                preflight_result=result.to_dict(),
                expected_remote_branch_head=result.branch_head,
                expected_remote_target_head=result.target_head,
                failure_reason=None if ready else (reason or "remote_preflight_failed"),
            )
            store.update_delivery_locked(updated)
        event = "remote.delivery_ready" if ready else "remote.delivery_failed"
        self._event(project, event, delivery_id, principal.principal_id, now,
                    self._delivery_payload(updated))
        return updated

    def push(self, project_name, delivery_id, principal):
        self._mutation(principal, Capability.REMOTE_DELIVERY_PUSH, project_name)
        project = self._project(project_name)
        store = RemoteDeliveryStore(project)
        with store.lock(delivery_id, "push"):
            record = store.get_delivery(delivery_id)
            if record.status == RemoteDeliveryStatus.PUSHED:
                return record
            if record.status != RemoteDeliveryStatus.READY:
                raise RemoteDeliveryError("remote_delivery_not_ready")
            operation_id = stable_remote_id("operation_", {
                "type": "remote_delivery_push", "delivery": delivery_id,
                "commit": record.source_commit,
            })
            intent = {
                "delivery_id": delivery_id, "remote": record.remote_name,
                "branch": record.remote_branch, "source_commit": record.source_commit,
                "expected_previous_head": record.expected_remote_branch_head,
                "expected_target_head": record.expected_remote_target_head,
            }
            journal = FilesystemOperationJournal(project)
            journal.start(FilesystemOperation(
                1, operation_id, "remote_delivery_push", delivery_id,
                intent, _utc_now(), None, "started",
            ))
            now = _utc_now()
            record = store.update_delivery_locked(replace(
                record, status=RemoteDeliveryStatus.AUTHORIZED,
                authorized_by=principal.principal_id, authorized_at=now,
                failure_reason=None,
            ))
            inspected = self._inspect(project, record)
            if (inspected.branch_head == record.source_commit
                    and inspected.target_head == record.expected_remote_target_head):
                completed = self._complete_push(project, store, record, principal, journal, operation_id, locked=True)
                return completed
            if (
                not inspected.success
                or inspected.branch_head != record.expected_remote_branch_head
                or inspected.target_head != record.expected_remote_target_head
            ):
                return self._fail_delivery(project, store, record, principal, "remote_state_stale", locked=True)
            # 25F.3C: the pull request's base is never a push destination.
            if record.remote_branch.lower() == record.target_branch.lower():
                return self._fail_delivery(project, store, record, principal, "remote_branch_protected", locked=True)
            pushed = self._git().push_branch(
                project.project_path, record.remote_name, record.remote_branch,
                record.source_commit,
            )
            if not pushed.success:
                return self._fail_delivery(
                    project, store, record, principal,
                    pushed.reason or "remote_push_failed", locked=True,
                )
            verified = self._inspect(project, record)
            if verified.branch_head != record.source_commit:
                self._issue(project, delivery_id, "remote_delivery_uncertain")
                return self._fail_delivery(
                    project, store, record, principal, "remote_delivery_uncertain", locked=True
                )
            return self._complete_push(project, store, record, principal, journal, operation_id, locked=True)

    def propose_pull_request(
        self, project_name, delivery_id, principal, *, title=None, body=None,
    ):
        self._pr_mutation(principal, Capability.REMOTE_PR_PROPOSE, project_name)
        project = self._project(project_name)
        delivery = RemoteDeliveryStore(project).get_delivery(delivery_id)
        if delivery.status != RemoteDeliveryStatus.PUSHED:
            raise RemoteDeliveryError("remote_delivery_not_pushed")
        if not delivery.remote_repository:
            raise RemoteDeliveryError("remote_repository_identity_unproven")
        final_title, final_body = self._pr_text(delivery, title, body)
        pr_id = stable_remote_id("pr_", {
            "delivery": delivery_id, "repository": delivery.remote_repository,
            "source": delivery.remote_branch, "target": delivery.target_branch,
        })
        now = _utc_now()
        record = PullRequestRecord(
            1, pr_id, delivery_id, self._pr().name,
            delivery.remote_repository, delivery.remote_branch,
            delivery.target_branch, final_title, final_body,
            PullRequestStatus.PROPOSED, principal.principal_id, now,
            delivery.source_commit,
        )
        record = RemoteDeliveryStore(project).create_pr(record)
        self._event(project, "remote.pr_proposed", pr_id, principal.principal_id,
                    record.created_at, self._pr_payload(record),
                    stable_remote_id("event_", {"event": "remote.pr_proposed", "pr": pr_id}))
        return record

    def preflight_pull_request(
        self, project_name, pr_record_id, principal, *, title=None, body=None,
    ):
        self._pr_mutation(principal, Capability.REMOTE_PR_PROPOSE, project_name)
        project = self._project(project_name)
        store = RemoteDeliveryStore(project)
        with store.lock(pr_record_id, "preflight-pr"):
            record = store.get_pr(pr_record_id)
            if record.status in {PullRequestStatus.CREATED, PullRequestStatus.CANCELLED}:
                raise RemoteDeliveryError("remote_pr_terminal")
            delivery = store.get_delivery(record.delivery_id)
            final_title, final_body = self._pr_text(delivery, title or record.title, body if body is not None else record.body_summary)
            inspected = self._inspect(project, delivery)
            contract = self._pr().verify_contract(record.repository.split("/", 1)[0])
            found = self._pr().find_pull_requests(
                record.repository, record.source_branch, record.target_branch
            ) if contract.success and inspected.branch_head == delivery.source_commit else contract
            reason = None
            if not contract.success:
                reason = contract.reason or "github_provider_unavailable"
            elif inspected.branch_head != delivery.source_commit:
                reason = "remote_delivery_branch_stale"
            elif not found.success:
                reason = found.reason or "remote_pr_preflight_failed"
            elif len(found.pull_requests) > 1:
                reason = "remote_pr_uncertain"
            now = _utc_now()
            ready = reason is None
            updated = replace(
                record, title=final_title, body_summary=final_body,
                status=PullRequestStatus.READY if ready else PullRequestStatus.FAILED,
                expected_remote_target_head=inspected.target_head,
                preflight_at=now,
                preflight_result={
                    "provider_contract": contract.success,
                    "credential_state": contract.credential_state,
                    "existing_pr_count": len(found.pull_requests) if found.success else None,
                    "target_head": inspected.target_head,
                    "source_head": inspected.branch_head,
                    "divergence": inspected.divergence,
                    "rate_limit": found.rate_limit,
                },
                failure_reason=reason,
            )
            store.update_pr_locked(updated)
        if not ready:
            self._event(project, "remote.pr_failed", pr_record_id,
                        principal.principal_id, now, self._pr_payload(updated))
        return updated

    def create_pull_request(self, project_name, pr_record_id, principal):
        self._pr_mutation(principal, Capability.REMOTE_PR_CREATE, project_name)
        project = self._project(project_name)
        store = RemoteDeliveryStore(project)
        with store.lock(pr_record_id, "create-pr"):
            record = store.get_pr(pr_record_id)
            if record.status == PullRequestStatus.CREATED:
                return record
            if record.status != PullRequestStatus.READY:
                raise RemoteDeliveryError("remote_pr_not_ready")
            delivery = store.get_delivery(record.delivery_id)
            operation_id = stable_remote_id("operation_", {
                "type": "remote_pr_create", "pr": pr_record_id,
                "source": record.source_branch, "target": record.target_branch,
            })
            journal = FilesystemOperationJournal(project)
            journal.start(FilesystemOperation(
                1, operation_id, "remote_pr_create", pr_record_id,
                {"pr_record_id": pr_record_id, "repository": record.repository,
                 "source_branch": record.source_branch, "target_branch": record.target_branch,
                 "expected_source_commit": record.expected_source_commit,
                 "expected_target_head": record.expected_remote_target_head},
                _utc_now(), None, "started",
            ))
            now = _utc_now()
            record = store.update_pr_locked(replace(
                record, status=PullRequestStatus.AUTHORIZED,
                authorized_by=principal.principal_id, authorized_at=now,
                failure_reason=None,
            ))
            inspected = self._inspect(project, delivery)
            if (
                inspected.branch_head != record.expected_source_commit
                or inspected.target_head != record.expected_remote_target_head
            ):
                return self._fail_pr(project, store, record, principal, "remote_state_stale", locked=True)
            found = self._pr().find_pull_requests(
                record.repository, record.source_branch, record.target_branch
            )
            if not found.success:
                return self._fail_pr(project, store, record, principal, found.reason or "remote_pr_lookup_failed", locked=True)
            if len(found.pull_requests) > 1:
                self._issue(project, pr_record_id, "remote_pr_uncertain")
                return self._fail_pr(project, store, record, principal, "remote_pr_uncertain", locked=True)
            if found.pull_requests:
                remote_pr = found.pull_requests[0]
            else:
                created = self._pr().create_pull_request(
                    record.repository, record.source_branch, record.target_branch,
                    record.title, record.body_summary,
                )
                if not created.success or len(created.pull_requests) != 1:
                    reason = created.reason or (
                        "remote_pr_uncertain" if len(created.pull_requests) > 1
                        else "remote_pr_create_failed"
                    )
                    if reason == "remote_pr_uncertain":
                        self._issue(project, pr_record_id, reason)
                    return self._fail_pr(project, store, record, principal, reason, locked=True)
                remote_pr = created.pull_requests[0]
            completed = self._bind_pr(project, store, record, remote_pr, principal, locked=True)
            journal.commit(operation_id, completed.created_at if not completed.authorized_at else _utc_now())
            return completed

    def refresh_pull_request(self, project_name, pr_record_id, principal):
        project = self._project(project_name)
        self.authorization.require(principal, Capability.REMOTE_PR_READ, project_name)
        store = RemoteDeliveryStore(project)
        record = store.get_pr(pr_record_id)
        if record.status != PullRequestStatus.CREATED or record.remote_pr_number is None:
            raise RemoteDeliveryError("remote_pr_not_created")
        result = self._pr().get_pull_request_status(
            record.repository, record.remote_pr_number
        )
        if not result.success or len(result.pull_requests) != 1:
            raise RemoteDeliveryError(result.reason or "remote_pr_status_unavailable")
        remote_pr = result.pull_requests[0]
        old_state = record.remote_state
        updated = self._bind_pr(project, store, record, remote_pr, principal,
                                emit_created=False, observed_at=_utc_now())
        if updated.remote_state != old_state:
            self._event(project, "remote.pr_state_observed", pr_record_id,
                        principal.principal_id, _utc_now(), {
                            **self._pr_payload(updated), "observed_external": True,
                        })
        return updated

    def inspect_target_sync(self, project_name, principal, *, remote_name=None):
        """Fetch the remote branch of the checked-out target and compare (#88 P2-1).

        Only the remote-tracking ref changes; the branch itself stays as it is.
        """
        project, remote = self._target_sync_scope(project_name, principal, remote_name)
        try:
            return self.target_sync.inspect(project.project_path, remote["name"])
        except TargetSyncError as error:
            raise RemoteDeliveryError(error.reason) from error

    def sync_target(
        self, project_name, principal, *, expected_local_head, expected_remote_head,
        remote_name=None,
    ):
        """Fast-forward the checked-out target to the remote head the operator saw.

        Fail closed: a dirty tree, a diverged history or a moved head is refused
        and the branch is left untouched.
        """
        project, remote = self._target_sync_scope(project_name, principal, remote_name)
        try:
            state = self.target_sync.fast_forward(
                project.project_path, remote["name"],
                expected_local_head=expected_local_head,
                expected_remote_head=expected_remote_head,
            )
        except TargetSyncError as error:
            raise RemoteDeliveryError(error.reason) from error
        if state.changed:
            self._event(project, "remote.target_synced", state.branch,
                        principal.principal_id, _utc_now(), {
                            "project": project_name, "branch": state.branch,
                            "remote_name": state.remote_name,
                            "local_head_before": expected_local_head,
                            "local_head_after": state.local_head,
                        })
        return state

    def _target_sync_scope(self, project_name, principal, remote_name):
        self._mutation(principal, Capability.PROJECT_TARGET_SYNC, project_name)
        project = self._project(project_name)
        return project, self._select_remote(project, remote_name)

    def records(self, project_name, principal):
        project = self._project(project_name)
        self.authorization.require(principal, Capability.REMOTE_READ, project_name)
        store=RemoteDeliveryStore(project)
        deliveries, delivery_issues = store.deliveries()
        prs, pr_issues = store.pull_requests()
        cancellations, cancellation_issues = store.cancellations()
        return {
            "enabled": self.enabled,
            "github_pr_enabled": self.github_pr_enabled,
            "deliveries": [item.to_dict() for item in deliveries],
            "pull_requests": [item.to_dict() for item in prs],
            "cancellations": [item.to_dict() for item in cancellations],
            "issues": [str(item.error) for item in (*delivery_issues, *pr_issues, *cancellation_issues)],
        }

    def cancel_delivery(self, project_name, delivery_id, principal, reason):
        self._local_cancel(principal, Capability.REMOTE_DELIVERY_PROPOSE, project_name)
        project=self._project(project_name);store=RemoteDeliveryStore(project);clean=self._cancel_reason(reason)
        with store.lock(delivery_id,"cancel-delivery"):
            current=store.get_delivery(delivery_id)
            if current.status==RemoteDeliveryStatus.CANCELLED:
                existing,issues=store.cancellations()
                matches=[item for item in existing if item.subject_type=="remote_delivery" and item.subject_id==delivery_id]
                if issues or len(matches)!=1:raise RemoteDeliveryError("remote_cancellation_history_ambiguous")
                return matches[0]
            if current.status not in {RemoteDeliveryStatus.PROPOSED,RemoteDeliveryStatus.READY}:raise RemoteDeliveryError("remote_delivery_not_locally_cancellable")
            now=_utc_now();identity=stable_remote_id("cancellation_",{"subject":"remote_delivery","id":delivery_id})
            record=RemoteCancellationRecord(1,identity,project_name,"remote_delivery",delivery_id,principal.principal_id,clean,now,stable_remote_id("event_",{"cancel":identity}))
            store.create_cancellation(record);store.update_delivery_locked(replace(current,status=RemoteDeliveryStatus.CANCELLED,failure_reason="cancelled_by_operator"))
        self._event(project,"remote.delivery_cancelled",delivery_id,principal.principal_id,now,{"cancellation_id":identity,"remote_side_effect":False},record.event_id)
        return record

    def cancel_pull_request(self, project_name, pr_record_id, principal, reason):
        self._local_cancel(principal, Capability.REMOTE_PR_PROPOSE, project_name)
        project=self._project(project_name);store=RemoteDeliveryStore(project);clean=self._cancel_reason(reason)
        with store.lock(pr_record_id,"cancel-pr"):
            current=store.get_pr(pr_record_id)
            if current.status==PullRequestStatus.CANCELLED:
                existing,issues=store.cancellations()
                matches=[item for item in existing if item.subject_type=="pull_request" and item.subject_id==pr_record_id]
                if issues or len(matches)!=1:raise RemoteDeliveryError("remote_cancellation_history_ambiguous")
                return matches[0]
            if current.status not in {PullRequestStatus.PROPOSED,PullRequestStatus.READY}:raise RemoteDeliveryError("remote_pr_not_locally_cancellable")
            now=_utc_now();identity=stable_remote_id("cancellation_",{"subject":"pull_request","id":pr_record_id})
            record=RemoteCancellationRecord(1,identity,project_name,"pull_request",pr_record_id,principal.principal_id,clean,now,stable_remote_id("event_",{"cancel":identity}))
            store.create_cancellation(record);store.update_pr_locked(replace(current,status=PullRequestStatus.CANCELLED,failure_reason="cancelled_by_operator"))
        self._event(project,"remote.pr_cancelled",pr_record_id,principal.principal_id,now,{"cancellation_id":identity,"remote_side_effect":False},record.event_id)
        return record

    def uncertainty_view(self, project_name, principal):
        self.authorization.require(principal,Capability.REMOTE_READ,project_name)
        project=self._project(project_name);store=RemoteDeliveryStore(project);journal=FilesystemOperationJournal(project)
        deliveries,_=store.deliveries();prs,_=store.pull_requests();operations,_=journal.scan()
        indexed={item.delivery_id:item.to_dict() for item in deliveries};indexed.update({item.pr_record_id:item.to_dict() for item in prs})
        output=[]
        for issue in self.runtime.read_issues():
            if issue.get("project")!=project_name or issue.get("record_type") not in {"remote_delivery_uncertain","remote_pr_uncertain","remote_operation_intent_missing"}:continue
            subject=str(issue.get("path","")).split(":",1)[-1];operation=next((item for item in operations if item.subject_id==subject),None);record=indexed.get(subject)
            output.append({"issue":issue,"journal_intent":operation.to_dict() if operation else None,"record":record,"last_normalized_provider_response":self._normalized_provider_evidence(record)})
        return output

    def _normalized_provider_evidence(self, record):
        if record is None:
            return None
        evidence = {
            "status": record.get("status"),
            "preflight_result": record.get("preflight_result") or {},
            "failure_reason": self.redactor.redact_text(
                str(record.get("failure_reason") or ""), max_chars=500
            ) or None,
        }
        if "delivery_id" in record:
            evidence.update({
                "remote_commit": record.get("remote_commit"),
                "expected_remote_branch_head": record.get("expected_remote_branch_head"),
                "expected_remote_target_head": record.get("expected_remote_target_head"),
            })
        else:
            evidence.update({
                "remote_pr_number": record.get("remote_pr_number"),
                "remote_state": record.get("remote_state"),
                "checks_state": record.get("checks_state"),
            })
        return evidence

    def reconcile(self, project_name, principal):
        """Forward-only recovery; it never performs push or PR creation."""
        self._mutation(principal, Capability.REMOTE_DELIVERY_PREFLIGHT, project_name)
        project = self._project(project_name)
        store = RemoteDeliveryStore(project)
        reconciled, uncertain = [], []
        deliveries, _ = store.deliveries()
        for record in deliveries:
            if record.status == RemoteDeliveryStatus.PUSHED and record.event_id:
                self._ensure_event(
                    project, "remote.delivery_pushed", record.delivery_id,
                    record.authorized_by or record.created_by,
                    record.pushed_at or record.created_at,
                    self._delivery_payload(record), record.event_id,
                )
        for record in deliveries:
            if record.status != RemoteDeliveryStatus.AUTHORIZED:
                continue
            operation_id = stable_remote_id("operation_", {
                "type": "remote_delivery_push", "delivery": record.delivery_id,
                "commit": record.source_commit,
            })
            try:
                operation = FilesystemOperationJournal(project).get(operation_id)
            except (OSError, ValueError):
                self._issue(project, record.delivery_id, "remote_operation_intent_missing")
                uncertain.append(record.delivery_id)
                continue
            if operation.intent.get("source_commit") != record.source_commit:
                self._issue(project, record.delivery_id, "remote_delivery_uncertain")
                uncertain.append(record.delivery_id)
                continue
            inspected = self._inspect(project, record)
            if inspected.branch_head == record.source_commit:
                record = self._complete_push(
                    project, store, record, principal,
                    FilesystemOperationJournal(project), operation_id,
                )
                reconciled.append(record.delivery_id)
            elif inspected.branch_head not in {None, record.expected_remote_branch_head}:
                self._issue(project, record.delivery_id, "remote_delivery_uncertain")
                uncertain.append(record.delivery_id)
        prs, _ = store.pull_requests()
        for record in prs:
            if record.status == PullRequestStatus.CREATED and record.event_id:
                self._ensure_event(
                    project, "remote.pr_created", record.pr_record_id,
                    record.authorized_by or record.created_by,
                    record.remote_created_at or record.authorized_at or record.created_at,
                    self._pr_payload(record), record.event_id,
                )
        for record in prs:
            if record.status != PullRequestStatus.AUTHORIZED:
                continue
            operation_id = stable_remote_id("operation_", {
                "type": "remote_pr_create", "pr": record.pr_record_id,
                "source": record.source_branch, "target": record.target_branch,
            })
            try:
                operation = FilesystemOperationJournal(project).get(operation_id)
            except (OSError, ValueError):
                self._issue(project, record.pr_record_id, "remote_operation_intent_missing")
                uncertain.append(record.pr_record_id)
                continue
            if operation.intent.get("expected_source_commit") != record.expected_source_commit:
                self._issue(project, record.pr_record_id, "remote_pr_uncertain")
                uncertain.append(record.pr_record_id)
                continue
            found = self._pr().find_pull_requests(
                record.repository, record.source_branch, record.target_branch
            )
            if found.success and len(found.pull_requests) == 1:
                self._bind_pr(project, store, record, found.pull_requests[0], principal)
                FilesystemOperationJournal(project).commit(operation_id, _utc_now())
                reconciled.append(record.pr_record_id)
            elif found.success and len(found.pull_requests) > 1:
                self._issue(project, record.pr_record_id, "remote_pr_uncertain")
                uncertain.append(record.pr_record_id)
        return {"reconciled": reconciled, "uncertain": uncertain}

    def _subject(self, project, subject_type, publish_id):
        if subject_type == RemoteSubjectType.TASK_PUBLISH:
            matches = [item for item in PublishStore(project).scan_all()[0]
                       if item.publish_id == publish_id]
            if len(matches) != 1 or matches[0].status != PublishStatus.PUBLISHED:
                raise RemoteDeliveryError("published_task_source_required")
            item = matches[0]
            commit = validate_commit(item.merge_commit or "")
            return {
                "subject_type": subject_type, "source_commit": commit,
                "local_target_branch": item.target_branch,
                "local_target_head": validate_commit(item.target_head_after or commit),
                "source_provenance": {
                    "task_id": item.task_id, "workspace_id": item.workspace_id,
                    "snapshot_commit": item.snapshot_commit, "review_id": item.review_id,
                    "integration_validation_id": item.integration_validation_id,
                },
            }
        matches = []
        plans = PlanStore(project)
        for goal in plans.scan_goals()[0]:
            matches.extend(item for item in plans.publishes(goal.goal_id)[0]
                           if item.publish_id == publish_id)
        if len(matches) != 1 or matches[0].status != PlanPublishStatus.PUBLISHED:
            raise RemoteDeliveryError("published_plan_source_required")
        item = matches[0]
        commit = validate_commit(item.merge_commit or "")
        return {
            "subject_type": subject_type, "source_commit": commit,
            "local_target_branch": item.target_branch,
            "local_target_head": validate_commit(item.target_head_after or commit),
            "source_provenance": {
                "goal_id": item.goal_id, "plan_version_id": item.plan_version_id,
                "integration_id": item.integration_id,
                "integration_source_commit": item.source_commit,
            },
        }

    def _select_remote(self, project, selected):
        name = selected or self.default_remote
        if not name and len(self.allowed_remotes) == 1:
            name = self.allowed_remotes[0]
        if not name:
            raise RemoteDeliveryError("remote_selection_required")
        self._allowed(validate_remote_name(name))
        values = {item["name"]: item for item in self._git().discover_remotes(project.project_path)}
        if name not in values:
            raise RemoteDeliveryError("remote_not_configured")
        return values[name]

    def _allowed(self, name):
        if name not in self.allowed_remotes:
            raise RemoteDeliveryError("remote_not_allowed")

    def _inspect(self, project, record):
        self._allowed(record.remote_name)
        return self._git().inspect(
            project.project_path, record.remote_name, record.remote_branch,
            record.target_branch, record.source_commit, record.local_target_head,
        )

    def _complete_push(self, project, store, record, principal, journal, operation_id, *, locked=False):
        now = _utc_now()
        event_id = stable_remote_id("event_", {
            "event": "remote.delivery_pushed", "delivery": record.delivery_id,
            "commit": record.source_commit,
        })
        writer = store.update_delivery_locked if locked else store.update_delivery
        completed = writer(replace(
            record, status=RemoteDeliveryStatus.PUSHED, pushed_at=now,
            remote_commit=record.source_commit, failure_reason=None,
            event_id=event_id,
        ))
        self._event(project, "remote.delivery_pushed", record.delivery_id,
                    principal.principal_id, now, self._delivery_payload(completed), event_id)
        journal.commit(operation_id, now)
        return completed

    def _fail_delivery(self, project, store, record, principal, reason, *, locked=False):
        now = _utc_now()
        writer = store.update_delivery_locked if locked else store.update_delivery
        failed = writer(replace(
            record, status=RemoteDeliveryStatus.FAILED, failure_reason=reason,
        ))
        self._event(project, "remote.delivery_failed", record.delivery_id,
                    principal.principal_id, now, self._delivery_payload(failed))
        return failed

    def _bind_pr(self, project, store, record, remote_pr, principal, *, emit_created=True, locked=False, observed_at=None):
        host = record.repository.split("/", 1)[0]
        url = safe_pr_url(remote_pr.url, host)
        if url is None:
            return self._fail_pr(project, store, record, principal, "remote_pr_url_unsafe", locked=locked)
        now = _utc_now()
        event_id = stable_remote_id("event_", {
            "event": "remote.pr_created", "pr": record.pr_record_id,
            "number": remote_pr.number,
        })
        writer = store.update_pr_locked if locked else store.update_pr
        completed = writer(replace(
            record, status=PullRequestStatus.CREATED,
            remote_pr_number=remote_pr.number, remote_pr_url=url,
            remote_created_at=record.remote_created_at or now,
            remote_state_observed_at=observed_at or record.remote_state_observed_at,
            remote_state=remote_pr.state, checks_state=remote_pr.checks_state,
            checks=tuple(remote_pr.checks), failure_reason=None, event_id=event_id,
        ))
        if emit_created:
            self._event(project, "remote.pr_created", record.pr_record_id,
                        principal.principal_id, now, self._pr_payload(completed), event_id)
        return completed

    def _fail_pr(self, project, store, record, principal, reason, *, locked=False):
        now = _utc_now()
        writer = store.update_pr_locked if locked else store.update_pr
        failed = writer(replace(
            record, status=PullRequestStatus.FAILED, failure_reason=reason,
        ))
        self._event(project, "remote.pr_failed", record.pr_record_id,
                    principal.principal_id, now, self._pr_payload(failed))
        return failed

    def _event(self, project, name, subject_id, actor, timestamp, payload, event_id=None):
        event_id = event_id or stable_remote_id("event_", {
            "event": name, "subject": subject_id, "timestamp": timestamp,
        })
        OutboxStore(project).create(OutboxRecord(
            1, event_id, name, "project", project.project_name,
            payload.get("task_id") or payload.get("goal_id") or subject_id,
            subject_id, actor, timestamp, payload,
        ))
        EventOutboxReconciler(
            TaskStore(project), self.dispatcher_factory(project), retry_seconds=0
        ).deliver(event_id)

    @staticmethod
    def _delivery_payload(record):
        return {
            "delivery_id": record.delivery_id, "subject_type": record.subject_type.value,
            "source_publish_id": record.source_publish_id,
            "source_commit": record.source_commit, "remote_name": record.remote_name,
            "remote_branch": record.remote_branch, "target_branch": record.target_branch,
            "status": record.status.value, "failure_reason": record.failure_reason,
            **{key: value for key, value in record.source_provenance.items()
               if key in {"task_id", "goal_id", "plan_version_id"}},
        }

    @staticmethod
    def _pr_payload(record):
        return {
            "pr_record_id": record.pr_record_id, "delivery_id": record.delivery_id,
            "repository": record.repository, "source_branch": record.source_branch,
            "target_branch": record.target_branch, "status": record.status.value,
            "remote_pr_number": record.remote_pr_number,
            "remote_state": record.remote_state.value,
            "failure_reason": record.failure_reason,
        }

    @staticmethod
    def _default_branch(subject_type, publish_id):
        suffix = "".join(character if character.isalnum() or character in "._-" else "-"
                         for character in publish_id)[:48]
        kind = "task" if subject_type == RemoteSubjectType.TASK_PUBLISH else "plan"
        return f"virtuoso/{kind}/{suffix}"

    def _pr_text(self, delivery, title, body):
        default_title = (
            f"Virtuoso: {delivery.source_provenance.get('task_id')}"
            if delivery.subject_type == RemoteSubjectType.TASK_PUBLISH else
            f"Virtuoso Plan: {delivery.source_provenance.get('goal_id')} / "
            f"{delivery.source_provenance.get('plan_version_id')}"
        )
        raw_title = (title or default_title).strip()
        default_body = (
            "Virtuoso remote delivery\n\n"
            f"- Source publish: `{delivery.source_publish_id}`\n"
            f"- Source commit: `{delivery.source_commit}`\n"
            f"- Delivery: `{delivery.delivery_id}`\n\n"
            "Created only after explicit operator authorization. Virtuoso does not merge this PR."
        )
        raw_body = (body if body is not None else default_body).strip()
        if not raw_title or len(raw_title) > 256:
            raise ValueError("remote_pr_title_invalid")
        if not raw_body or len(raw_body) > 8000:
            raise ValueError("remote_pr_body_invalid")
        final_title = self.redactor.redact_text(raw_title, max_chars=256)
        final_body = self.redactor.redact_text(raw_body, max_chars=8000)
        return final_title, final_body

    def _mutation(self, principal, capability, project_name):
        if not self.enabled:
            raise RemoteDeliveryError("remote_delivery_disabled")
        if principal.principal_type != PrincipalType.OPERATOR:
            raise RemoteDeliveryError("remote_mutation_requires_human_operator")
        self.authorization.require(principal, capability, project_name)
        if self.policy_service:self.policy_service.require(project_name,"remote_delivery.remote_delivery_enabled")

    def _pr_mutation(self, principal, capability, project_name):
        if not self.github_pr_enabled:
            raise RemoteDeliveryError("github_pr_disabled")
        self._mutation(principal, capability, project_name)
        if self.policy_service:self.policy_service.require(project_name,"remote_delivery.github_pr_enabled")

    def _local_cancel(self,principal,capability,project_name):
        if principal.principal_type!=PrincipalType.OPERATOR:raise RemoteDeliveryError("remote_mutation_requires_human_operator")
        self.authorization.require(principal,capability,project_name)

    def _project(self, project_name):
        return ProjectStore.from_name(self.projects_root, project_name)

    def _git(self):
        if self.git_provider is None:
            raise RemoteDeliveryError("remote_git_provider_unavailable")
        return self.git_provider

    def _pr(self):
        if self.pr_provider is None:
            raise RemoteDeliveryError("remote_pr_provider_unavailable")
        return self.pr_provider

    @staticmethod
    def _cancel_reason(reason):
        if not isinstance(reason,str) or not reason.strip() or len(reason)>2000:
            raise RemoteDeliveryError("remote_cancellation_reason_invalid")
        return reason.strip()

    def _issue(self, project, subject_id, reason):
        self.runtime.record_issue(
            project=project.project_name,
            path=f"remote:{subject_id}", record_type=reason, error=reason,
        )

    def _ensure_event(self, project, name, subject_id, actor, timestamp, payload, event_id):
        try:
            OutboxStore(project).get(event_id)
        except FileNotFoundError:
            self._event(project, name, subject_id, actor, timestamp, payload, event_id)
