"""Read-only projections over Virtuoso's authoritative durable records."""

import json
import os
import shutil
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, cast

from virtuoso.core.authorization import Capability, PrincipalType
from virtuoso.core.events import Event
from virtuoso.core.models import ReviewStatus, TaskStatus
from virtuoso.core.observability import (
    ExecutionReplayBundle, PlanReplayBundle, ExecutionSpan, SpanKind, TimelineItem, TraceContext,
    HealthCheck, SupportBundle, SystemHealthReport, SystemHealthStatus,
    UsageCostRates, UsageRecord, canonical_fingerprint, duration_ms, paginate,
    stable_id, validate_provider_usage,
)
from virtuoso.core.redaction import ConservativeContextRedactor
from virtuoso.core.task_redaction import (
    redact_task_fields,
    redact_task_text,
    redact_workspace_fields,
)
from virtuoso.storage.advisory_review_store import AdvisoryReviewStore
from virtuoso.storage.artifact_store import ArtifactStore
from virtuoso.storage.delegation_store import DelegationStore
from virtuoso.storage.operation_journal import FilesystemOperationJournal
from virtuoso.storage.plan_store import PlanStore
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.publish_store import PublishStore
from virtuoso.storage.requirement_store import RequirementStore
from virtuoso.storage.remote_delivery_store import RemoteDeliveryStore
from virtuoso.storage.review_store import ReviewStore
from virtuoso.storage.reviewer_routing_store import ReviewerRoutingStore
from virtuoso.storage.routing_store import RoutingStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.validation_store import ValidationStore
from virtuoso.storage.workspace_store import WorkspaceStore


REPLAY_EXPORTED = "observability.replay_exported"
OBSERVABILITY_EVENTS = (REPLAY_EXPORTED,)


class ObservabilityService:
    def __init__(self, *, projects_root, authorization, runtime, delegation_service,
                 dispatcher_factory, cost_rates=UsageCostRates(), redactor=None,
                 policy_service=None, system_config_summary=None):
        self.projects_root = Path(projects_root)
        self.authorization = authorization
        self.runtime = runtime
        self.delegation_service = delegation_service
        self.dispatcher_factory = dispatcher_factory
        self.cost_rates = cost_rates
        self.redactor = redactor or ConservativeContextRedactor()
        self.policy_service=policy_service
        self.system_config_summary = dict(system_config_summary or {"schema_version": 1})

    def task_view(self, project_name, task_id, *, principal, cursor=None, limit=50):
        self.authorization.require(principal, Capability.OBSERVABILITY_READ, project_name)
        project = self._project(project_name)
        task = TaskStore(project).get_task(task_id).state
        spans = self._task_spans(project, task_id)
        timeline = self._task_timeline(project, task_id)
        usage = self._task_usage(project, task_id)
        return {
            "trace": self._trace(task, self._latest_run(project, task_id)).to_dict(),
            "timeline": paginate(timeline, cursor=cursor, limit=limit),
            "spans": [item.to_dict() for item in spans],
            "decision_trace": self._decision_trace(project, task_id),
            "blocker": self._blocker(project, task),
            "usage_records": [item.to_dict() for item in usage],
            "usage_summary": self._usage_summary(usage),
        }

    def goal_view(self, project_name, goal_id, *, principal, cursor=None, limit=50):
        self.authorization.require(principal, Capability.OBSERVABILITY_READ, project_name)
        project = self._project(project_name)
        store = PlanStore(project)
        goal = store.get_goal(goal_id)
        timeline = self._goal_timeline(project, goal_id)
        task_ids = self._goal_task_ids(store, goal_id)
        records = [record for task_id in task_ids for record in self._task_usage(project, task_id)]
        versions, _ = store.versions(goal_id)
        comparisons, _ = store.comparisons(goal_id)
        transitions, _ = store.transitions(goal_id)
        replans, _ = store.replan_requests(goal_id)
        return {
            "trace": TraceContext(stable_id("trace_", {"goal_id": goal_id}), goal_id, None, None, None, None).to_dict(),
            "goal": goal.to_dict(),
            "timeline": paginate(timeline, cursor=cursor, limit=limit),
            "usage_summary": self._usage_summary(records),
            "plan_change_explanation": {
                "replan_requests": [item.to_dict() for item in replans],
                "comparisons": [item.to_dict() for item in comparisons],
                "transitions": [item.to_dict() for item in transitions],
                "versions": [item.to_dict() for item in versions],
            },
        }

    def analytics(self, project_name, *, principal):
        self.authorization.require(principal, Capability.OBSERVABILITY_READ, project_name)
        project = self._project(project_name)
        tasks, task_issues = TaskStore(project).scan_tasks()
        usage = [item for task in tasks for item in self._task_usage(project, task.state.id)]
        by_agent = defaultdict(list)
        for item in usage:
            by_agent[item.agent_or_reviewer or "unknown"].append(item)
        agent_rows = [
            {"agent": agent, **self._usage_summary(records)}
            for agent, records in sorted(by_agent.items())
        ]
        reviewer_rows, overrides = self._reviewer_analytics(project, tasks)
        failures = Counter()
        for task in tasks:
            state = task.state
            reason = state.last_failure_type or state.error
            normalized = self._normalize_failure(reason, state)
            if normalized:
                failures[normalized] += 1
        return {
            "agents": agent_rows,
            "reviewers": reviewer_rows,
            "human_override_correlations": overrides,
            "delegations": self._delegation_analytics(project, tasks),
            "failures": dict(sorted(failures.items())),
            "issues": [str(item.error) for item in task_issues],
            "accuracy_note": "Correlation and measured usage only; no quality score or routing feedback.",
        }

    def operations(self, *, principal):
        self.authorization.require(principal, Capability.OBSERVABILITY_READ)
        cards = Counter()
        projects = []
        for root in sorted(self.projects_root.iterdir()) if self.projects_root.is_dir() else ():
            if not root.is_dir() or root.name.startswith("."):
                continue
            if not self.authorization.authorize(
                principal, Capability.OBSERVABILITY_READ, root.name
            ).allowed:
                continue
            try:
                project = self._project(root.name)
                tasks, _ = TaskStore(project).scan_tasks()
                plans = PlanStore(project)
                goals, _ = plans.scan_goals()
            except (OSError, ValueError):
                continue
            policy=self.policy_service.resolve(root.name) if self.policy_service else None
            policy_stale_plans = 0
            for task in tasks:
                status = task.state.status
                if status == TaskStatus.RUNNING: cards["active_tasks"] += 1
                elif status == TaskStatus.QUEUED: cards["queued"] += 1
                elif status == TaskStatus.BLOCKED: cards["blocked"] += 1
                reviews, _ = ReviewStore(project).scan(task.state.id)
                if any(item.status in {ReviewStatus.PENDING, ReviewStatus.IN_REVIEW} for item in reviews):
                    cards["review_pending"] += 1
            for goal in goals:
                versions, _ = plans.versions(goal.goal_id)
                for version in versions:
                    if policy and version.policy_fingerprint and version.policy_fingerprint != policy.fingerprint:
                        policy_stale_plans += 1
                    try:
                        if plans.get_execution(goal.goal_id, version.version_id).status.value == "blocked":
                            cards["plan_blocked"] += 1
                    except (OSError, ValueError):
                        pass
                publishes, _ = plans.publishes(goal.goal_id)
                cards["pending_publish"] += sum(item.status.value in {"proposed", "checking", "ready", "authorized"} for item in publishes)
            projects.append({"project": root.name, "tasks": len(tasks), "goals": len(goals),"workflow_profile":policy.profile.value if policy else "legacy","policy_version":policy.version if policy else None,"policy_fingerprint":policy.fingerprint if policy else None,"policy_stale_plans":policy_stale_plans})
        cards["quarantine_issues"] = len(self.runtime.read_open_issues())
        return {"cards": {key: int(cards[key]) for key in ("active_tasks","queued","blocked","review_pending","plan_blocked","pending_publish","quarantine_issues")}, "projects": projects}

    def system_health(self, *, principal):
        """Derive bounded local health without provider network calls or repairs."""
        self.authorization.require(principal, Capability.OBSERVABILITY_READ)
        checks = []
        root_available = (
            self.projects_root.is_dir()
            and os.access(self.projects_root, os.R_OK)
            and os.access(self.projects_root, os.W_OK)
        )
        checks.append(HealthCheck(
            "storage_path", "pass" if root_available else "attention",
            "Projects root is locally readable and writable."
            if root_available else "Projects root is unavailable or not writable.",
            {"available": root_available},
        ))

        visible = self._visible_project_names(principal)
        corrupt_records = 0
        unfinished = 0
        journal_scan_issues = 0
        for name in visible:
            try:
                project = self._project(name)
                _, task_issues = TaskStore(project).scan_tasks()
                corrupt_records += len(task_issues)
                operations, operation_issues = FilesystemOperationJournal(project).scan()
                unfinished += sum(item.status == "started" for item in operations)
                journal_scan_issues += len(operation_issues)
            except (OSError, ValueError):
                corrupt_records += 1
        store_status = "attention" if corrupt_records or journal_scan_issues else "pass"
        checks.append(HealthCheck(
            "store_readability", store_status,
            "Visible project records are readable."
            if store_status == "pass" else "One or more visible records failed closed during scan.",
            {
                "visible_projects": len(visible),
                "corrupt_record_count": corrupt_records,
                "journal_scan_issue_count": journal_scan_issues,
            },
        ))

        # Resolved issues stay on record but no longer count (ADR 0033).
        issues = [
            item for item in self.runtime.read_open_issues()
            if item.get("project") in visible
        ]
        checks.append(HealthCheck(
            "quarantine", "attention" if issues else "pass",
            "No visible quarantine issues." if not issues else "Quarantine requires operator inspection.",
            {"count": len(issues)},
        ))
        checks.append(HealthCheck(
            "unfinished_operations", "attention" if unfinished else "pass",
            "No unfinished journal intents." if not unfinished else "Forward reconciliation may be required.",
            {"count": unfinished},
        ))

        remote_uncertainty = sum(
            str(item.get("record_type") or "").startswith("remote_")
            and "uncertain" in str(item.get("record_type"))
            for item in issues
        )
        checks.append(HealthCheck(
            "remote_uncertainty", "attention" if remote_uncertainty else "pass",
            "No recorded remote uncertainty." if not remote_uncertainty else "Remote state requires read-only inspection before retry.",
            {"count": remote_uncertainty},
        ))

        runtime_health = self.runtime.read_health()
        supervisor_enabled = bool(self.system_config_summary.get("supervisor_enabled", True))
        supervisor_online = runtime_health.get("state") in {"active", "standby", "draining"}
        supervisor_status = "pass" if not supervisor_enabled or supervisor_online else "warning"
        checks.append(HealthCheck(
            "supervisor", supervisor_status,
            "Supervisor is disabled by configuration."
            if not supervisor_enabled else "Supervisor reports local activity."
            if supervisor_online else "Supervisor is configured but does not report activity.",
            {"enabled": supervisor_enabled, "state": str(runtime_health.get("state") or "offline")[:40]},
        ))

        git_available = shutil.which("git") is not None
        checks.append(HealthCheck(
            "git_executable", "pass" if git_available else "warning",
            "Git executable is available." if git_available else "Git executable is unavailable.",
            {"available": git_available},
        ))
        remote_enabled = bool(self.system_config_summary.get("remote_delivery_enabled", False))
        github_enabled = bool(self.system_config_summary.get("github_pr_enabled", False))
        git_provider_configured = bool(
            self.system_config_summary.get("remote_git_provider_configured", False)
        )
        pr_provider_configured = bool(
            self.system_config_summary.get("remote_pr_provider_configured", False)
        )
        provider_warning = (
            (remote_enabled and not git_provider_configured)
            or (github_enabled and not pr_provider_configured)
        )
        checks.append(HealthCheck(
            "providers", "warning" if provider_warning else "pass",
            "An enabled provider is not configured."
            if provider_warning else "Provider status is configuration-only; no network probe was performed.",
            {
                "remote_delivery_enabled": remote_enabled,
                "github_pr_enabled": github_enabled,
                "remote_git_provider_configured": git_provider_configured,
                "remote_pr_provider_configured": pr_provider_configured,
                "network_probe_performed": False,
            },
        ))

        _, event_issues = self.runtime.scan_events()
        checks.append(HealthCheck(
            "runtime_event_log", "attention" if event_issues else "pass",
            "Runtime event log is readable." if not event_issues else "Malformed runtime event lines were isolated.",
            {"corrupt_line_count": len(event_issues)},
        ))
        warning_count = sum(item.status == "warning" for item in checks)
        attention_count = sum(item.status == "attention" for item in checks)
        status = (
            SystemHealthStatus.OPERATOR_ATTENTION if attention_count
            else SystemHealthStatus.DEGRADED if warning_count
            else SystemHealthStatus.HEALTHY
        )
        return SystemHealthReport(
            1, status, self._now(), tuple(checks), warning_count, attention_count
        )

    def export_support_bundle(self, *, principal, limit=50):
        """Export bounded sanitized evidence; never source, blobs, or provider calls."""
        self.authorization.require(principal, Capability.OBSERVABILITY_EXPORT)
        if principal.principal_type == PrincipalType.AGENT:
            raise PermissionError("Agent support export is forbidden")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("support_bundle_limit_invalid")
        health = self.system_health(principal=principal)
        visible = self._visible_project_names(principal)
        all_issues = [
            item for item in self.runtime.read_issues()
            if item.get("project") in visible
        ]
        issue_summaries = tuple({
            "issue_id": str(item.get("issue_id") or "unknown")[:96],
            "project": str(item.get("project") or "unknown")[:128],
            "record_type": str(item.get("record_type") or "unknown")[:96],
            "error": self.redactor.redact_text(str(item.get("error") or ""), max_chars=300),
            "last_seen_at": item.get("last_seen_at"),
        } for item in all_issues[:limit])
        journal = []
        total_journal = 0
        for name in visible:
            try:
                operations, _ = FilesystemOperationJournal(self._project(name)).scan()
            except (OSError, ValueError):
                continue
            total_journal += len(operations)
            for item in operations:
                if len(journal) >= limit:
                    continue
                journal.append({
                    "project": name,
                    "operation_id": item.operation_id,
                    "operation_type": item.operation_type,
                    "subject_id": item.subject_id,
                    "status": item.status,
                    "started_at": item.started_at,
                    "committed_at": item.committed_at,
                })
        runtime_events, event_issues = self.runtime.scan_events()
        recent = []
        for item in runtime_events[-limit:]:
            recent.append({
                "event_id": str(item.get("event_id") or "unknown")[:96],
                "timestamp": item.get("timestamp"),
                "event": str(item.get("event") or "unknown")[:96],
                "owner_id": str(item.get("owner_id") or "")[:160] or None,
                "payload": self.redactor.redact_mapping(
                    item.get("payload") if isinstance(item.get("payload"), dict) else {},
                    max_chars=2000,
                ),
            })
        from virtuoso import __version__
        generated_at = self._now()
        body = {
            "schema_version": 1,
            "generated_at": generated_at,
            "generated_by": principal.principal_id,
            "sanitized_config": self._redact(self.system_config_summary),
            "health": health.to_dict(),
            "architecture_versions": {
                "virtuoso": __version__, "support_bundle_schema": 1,
                "project_policy_schema": 1, "replay_schema": 1,
                "operation_journal_schema": 1,
            },
            "issue_summaries": list(issue_summaries),
            "journal_summaries": journal,
            "recent_events": recent,
            "truncation": {
                "limit_per_category": limit,
                "issues_total": len(all_issues),
                "journal_total": total_journal,
                "events_total": len(runtime_events),
                "event_scan_issue_count": len(event_issues),
            },
        }
        fingerprint = canonical_fingerprint(body)
        return SupportBundle(
            1, generated_at, principal.principal_id, body["sanitized_config"],
            body["health"], body["architecture_versions"], issue_summaries,
            tuple(journal), tuple(recent), body["truncation"], fingerprint,
        )

    def export_replay(self, project_name, task_id, attempt, *, principal, format="json"):
        self.authorization.require(principal, Capability.OBSERVABILITY_EXPORT, project_name)
        if principal.principal_type == PrincipalType.AGENT:
            raise PermissionError("Agent replay export is forbidden")
        project = self._project(project_name)
        bundle = self._replay(project, task_id, attempt)
        event_id = stable_id("event_", {"replay": bundle.content_fingerprint, "principal": principal.principal_id})
        self.dispatcher_factory(project).emit(Event(
            REPLAY_EXPORTED, self._now(), project_name, task_id=task_id,
            event_id=event_id, payload={"attempt": attempt, "fingerprint": bundle.content_fingerprint, "format": format, "principal_id": principal.principal_id},
        ))
        if format == "json":
            return bundle.to_dict()
        if format == "markdown":
            return self._replay_markdown(bundle)
        raise ValueError("Replay format must be json or markdown")

    def export_plan_replay(self,project_name,goal_id,version_id,*,principal):
        self.authorization.require(principal,Capability.OBSERVABILITY_EXPORT,project_name)
        if principal.principal_type==PrincipalType.AGENT:raise PermissionError("Agent replay export is forbidden")
        if self.policy_service:self.policy_service.require(project_name,"observability.replay_export_enabled")
        project=self._project(project_name);store=PlanStore(project);goal=store.get_goal(goal_id);version=store.get_version(goal_id,version_id)
        links,li=store.links(goal_id,version_id);integrations,ii=store.integrations(goal_id);publishes,pi=store.publishes(goal_id)
        integrations=[item for item in integrations if item.plan_version_id==version_id]
        publishes=[item for item in publishes if item.plan_version_id==version_id]
        publish_ids={item.publish_id for item in publishes};remote_store=RemoteDeliveryStore(project)
        deliveries=[item for item in remote_store.deliveries()[0] if item.source_publish_id in publish_ids]
        delivery_ids={item.delivery_id for item in deliveries};prs=[item for item in remote_store.pull_requests()[0] if item.delivery_id in delivery_ids]
        accepted=[{"node_id":item.node_id,"task_id":item.task_id,"reused_from_plan_version":item.reused_from_plan_version,"reused_task_id":item.reused_task_id,"accepted_snapshot":item.accepted_snapshot} for item in links if item.accepted_snapshot]
        policy={"policy_id":version.policy_id,"policy_version":version.policy_version,"policy_fingerprint":version.policy_fingerprint}
        body={"schema_version":1,"goal":goal.to_dict(),"plan_version":version.to_dict(),"policy":policy,"node_task_links":[item.to_dict() for item in links],"accepted_snapshots":accepted,"integrations":[item.to_dict() for item in integrations],"local_publishes":[item.to_dict() for item in publishes],"remote_delivery_ids":sorted(delivery_ids),"pull_request_record_ids":sorted(item.pr_record_id for item in prs),"issues":[str(item.error) for item in (*li,*ii,*pi)]}
        body=cast(Dict[str,Any],self._redact(body));fingerprint=canonical_fingerprint(body)
        return PlanReplayBundle(1,body["goal"],body["plan_version"],body["policy"],tuple(body["node_task_links"]),tuple(body["accepted_snapshots"]),tuple(body["integrations"]),tuple(body["local_publishes"]),tuple(body["remote_delivery_ids"]),tuple(body["pull_request_record_ids"]),tuple(body["issues"]),fingerprint).to_dict()

    def journal_view(self, project_name, *, principal):
        self.authorization.require(principal, Capability.OBSERVABILITY_READ, project_name)
        project = self._project(project_name)
        records, scan_issues = FilesystemOperationJournal(project).scan()
        runtime_issues = self.runtime.read_issues()
        retries = {item.get("payload", {}).get("operation_id"): item for item in self.runtime.read_events() if item.get("event") == "observability.quarantine_retry" and item.get("payload", {}).get("project") == project_name}
        output = []
        for record in records:
            quarantined = next((item for item in runtime_issues if item.get("project") == project_name and item.get("record_type") in {"filesystem_operation_ambiguous", "policy_activation_ambiguous"} and record.operation_id in str(item.get("path"))), None)
            status = "reconciled" if record.operation_id in retries and retries[record.operation_id].get("payload", {}).get("result") == "reconciled" else "quarantined" if quarantined else record.status
            value = record.to_dict(); value.update({"derived_status": status, "quarantine_issue_id": quarantined.get("issue_id") if quarantined else None}); output.append(value)
        return {"operations": output, "issues": [{"path": str(path), "type": kind, "error": error} for path,kind,error in scan_issues]}

    def retry_quarantined_operation(self, project_name, issue_id, operation_id, *, principal):
        self.authorization.require(principal, Capability.OBSERVABILITY_RETRY, project_name)
        if principal.principal_type == PrincipalType.AGENT:
            raise PermissionError("Agent operation retry is forbidden")
        issue = next((item for item in self.runtime.read_issues() if item.get("issue_id") == issue_id and item.get("project") == project_name), None)
        if issue is None or issue.get("record_type") not in {"filesystem_operation_ambiguous", "policy_activation_ambiguous"} or operation_id not in str(issue.get("path")):
            raise ValueError("Quarantined operation issue does not match")
        operation = FilesystemOperationJournal(self._project(project_name)).get(operation_id)
        if operation.status == "committed":
            result = "already_committed"
        else:
            try:
                if operation.operation_type == "policy_activation" and self.policy_service is not None:
                    repaired = self.policy_service.reconcile_operation(project_name, operation_id)
                else:
                    repaired = self.delegation_service.reconcile_operation(
                        project_name, operation_id
                    )
            except Exception as error:
                self.runtime.append_event(
                    "observability.quarantine_retry",
                    owner_id=principal.principal_id,
                    payload={
                        "project": project_name, "issue_id": issue_id,
                        "operation_id": operation_id, "result": "still_invalid",
                        "error": str(error)[:500],
                    },
                )
                raise ValueError("Quarantined operation is still invalid") from error
            result = "reconciled" if repaired else "not_reconciled"
        self.runtime.append_event("observability.quarantine_retry", owner_id=principal.principal_id, payload={"project": project_name, "issue_id": issue_id, "operation_id": operation_id, "result": result})
        return {"issue_id": issue_id, "operation_id": operation_id, "result": result, "source_record_mutated": False}

    def _task_timeline(self, project, task_id):
        data = self._records(project, task_id); task = data["task"]
        items = [TimelineItem(task.created_at,"task","Task created",task_id,None,"created",None,"state.json")]
        def add(values, kind, title, subject, actor, status, reason, reference, timestamp="created_at", redact=False):
            for item in values:
                text=getattr(item,reason,None) if reason else None
                # redact: the reason may carry raw stderr/exception text (#70).
                items.append(TimelineItem(getattr(item,timestamp,None),kind,title,getattr(item,subject),getattr(item,actor,None) if actor else None,str(getattr(getattr(item,status,"unknown"),"value") if hasattr(getattr(item,status,""),"value") else getattr(item,status,"unknown")),redact_task_text(text,redactor=self.redactor) if redact else text,reference(item)))
        for resolution in data["requirements"]:
            items.append(TimelineItem(
                resolution.created_at, "requirement_resolution",
                "Requirements resolved", resolution.resolution_id, None,
                "completed", None,
                f"requirements/{resolution.resolution_id}.json",
            ))
        for routing in data["routing"]:
            items.append(TimelineItem(
                routing.created_at, "routing", "Agent routing decided",
                routing.routing_id, routing.selected_agent,
                "selected" if routing.succeeded else "failed", routing.reason,
                f"routing/{routing.routing_id}.json",
            ))
        add(data["workspaces"],"workspace","Workspace generation","workspace_id",None,"status","last_error",lambda x:f"workspaces/{x.workspace_id}.json",redact=True)
        add(data["runs"],"execution","Agent execution","run_id","agent","status","error_type",lambda x:f"runs/{x.run_id}.json",timestamp="started_at")
        add(data["validations"],"validation","Validation","validation_id",None,"status","summary",lambda x:f"validations/{x.validation_id}.json",timestamp="started_at")
        add(data["reviewer_routing"],"advisory_review","Reviewer routing decided","selection_id","selected_reviewer","reason","reason",lambda x:f"reviewer-routing/{x.selection_id}.json")
        add(data["advisory"],"advisory_review","Advisory review","suggestion_id","reviewer","verdict","failure_reason",lambda x:f"review_suggestions/{x.suggestion_id}.json")
        add(data["reviews"],"human_review","Human review","review_id","reviewer","status","reason",lambda x:f"reviews/{x.review_id}.json")
        add(data["artifacts"],"artifact","Artifact generated","artifact_id","source_agent","status",None,lambda x:f"artifacts/{x.artifact_id}.json")
        add(data["delegations"],"delegation","Delegation proposed","delegation_id","proposed_by_agent","status","reason",lambda x:f"delegations/{x.delegation_id}.json")
        add(data["continuations"],"continuation","Parent continuation created","continuation_id","created_by","status",None,lambda x:f"continuations/{x.continuation_id}.json")
        add(data["publishes"],"publish","Task publish","publish_id","authorized_by","status","failure_reason",lambda x:f"publishes/{x.publish_id}.json")
        delivery_store = RemoteDeliveryStore(project)
        publish_ids = {item.publish_id for item in data["publishes"]}
        deliveries = [item for item in delivery_store.deliveries()[0]
                      if item.source_publish_id in publish_ids]
        delivery_ids = {item.delivery_id for item in deliveries}
        for item in deliveries:
            reference=f"remote-delivery/deliveries/{item.delivery_id}.json"
            items.append(TimelineItem(item.created_at,"remote_delivery","Remote delivery proposed",item.delivery_id,item.created_by,"proposed",None,reference))
            if item.preflight_at:items.append(TimelineItem(item.preflight_at,"remote_delivery","Remote preflight",item.delivery_id,item.authorized_by,item.preflight_result.get("branch_state") or item.status.value,item.failure_reason,reference))
            if item.authorized_at:items.append(TimelineItem(item.authorized_at,"remote_delivery","Remote push authorized",item.delivery_id,item.authorized_by,"authorized",None,reference))
            if item.pushed_at:items.append(TimelineItem(item.pushed_at,"remote_delivery","Dedicated remote branch pushed",item.delivery_id,item.authorized_by,"pushed",None,reference))
        for item in delivery_store.pull_requests()[0]:
            if item.delivery_id in delivery_ids:
                reference=f"remote-delivery/pull-requests/{item.pr_record_id}.json"
                items.append(TimelineItem(item.created_at,"pull_request","Pull request proposed",item.pr_record_id,item.created_by,"proposed",None,reference))
                if item.preflight_at:items.append(TimelineItem(item.preflight_at,"pull_request","Pull request preflight",item.pr_record_id,item.authorized_by,item.status.value,item.failure_reason,reference))
                if item.authorized_at:items.append(TimelineItem(item.authorized_at,"pull_request","Pull request creation authorized",item.pr_record_id,item.authorized_by,"authorized",None,reference))
                if item.remote_created_at:items.append(TimelineItem(item.remote_created_at,"pull_request","Remote pull request created",item.pr_record_id,item.authorized_by,"created",None,reference))
                if item.remote_state_observed_at:items.append(TimelineItem(item.remote_state_observed_at,"pull_request","Remote pull request state observed",item.pr_record_id,None,item.remote_state.value,None,reference))
        items.append(TimelineItem(task.updated_at,"task","Current task state",task_id,task.completed_by,task.status.value,redact_task_text(task.last_error_message or task.error,redactor=self.redactor),"state.json"))
        return sorted(items,key=lambda x:(x.timestamp is None,x.timestamp or "",x.kind,x.record_reference))

    def _goal_timeline(self, project, goal_id):
        store=PlanStore(project);goal=store.get_goal(goal_id);items=[TimelineItem(goal.created_at,"goal","Goal created",goal_id,goal.created_by,goal.status.value,None,"goal.json")]
        sources=((store.proposals(goal_id)[0],"planning","Plan proposal","plan_id","planner","status","failure_reason","plans"),(store.decisions(goal_id)[0],"planning","Plan decision","decision_id","decided_by","status","reason","decisions"),(store.versions(goal_id)[0],"planning","Approved plan version","version_id","decided_by","decision","decision_reason","approved"),(store.replan_requests(goal_id)[0],"planning","Re-plan requested","request_id","requested_by",None,"reason","replans"),(store.comparisons(goal_id)[0],"planning","Plan comparison","comparison_id",None,"impact",None,"comparisons"),(store.transitions(goal_id)[0],"planning","Plan transition","transition_id","created_by","status","blocked_reason","transitions"),(store.integrations(goal_id)[0],"integration","Plan integration","integration_id",None,"status","failure_reason","integrations"),(store.publishes(goal_id)[0],"publish","Plan publish","publish_id","authorized_by","status","failure_reason","publishes"))
        for values,kind,title,subject,actor,status,reason,folder in sources:
            for value in values:
                timestamp=getattr(value,"created_at",None) or getattr(value,"decided_at",None) or getattr(value,"approved_at",None)
                state=getattr(value,status,None) if status else "recorded";state=getattr(state,"value") if hasattr(state,"value") else str(state)
                items.append(TimelineItem(timestamp,kind,title,getattr(value,subject),getattr(value,actor,None) if actor else None,state,getattr(value,reason,None) if reason else None,f"{folder}/{getattr(value,subject)}.json"))
        for task_id in self._goal_task_ids(store,goal_id):
            task=TaskStore(project).get_task(task_id).state
            items.append(TimelineItem(task.created_at,"task","Plan task materialized",task.id,None,task.status.value,None,f"tasks/{task.id}/state.json"))
        delivery_store = RemoteDeliveryStore(project)
        plan_publish_ids = {item.publish_id for item in store.publishes(goal_id)[0]}
        deliveries = [item for item in delivery_store.deliveries()[0]
                      if item.source_publish_id in plan_publish_ids]
        delivery_ids = {item.delivery_id for item in deliveries}
        for item in deliveries:
            reference=f"remote-delivery/deliveries/{item.delivery_id}.json";items.append(TimelineItem(item.created_at,"remote_delivery","Plan remote delivery proposed",item.delivery_id,item.created_by,"proposed",None,reference))
            if item.preflight_at:items.append(TimelineItem(item.preflight_at,"remote_delivery","Plan remote preflight",item.delivery_id,item.authorized_by,item.status.value,item.failure_reason,reference))
            if item.authorized_at:items.append(TimelineItem(item.authorized_at,"remote_delivery","Plan remote push authorized",item.delivery_id,item.authorized_by,"authorized",None,reference))
            if item.pushed_at:items.append(TimelineItem(item.pushed_at,"remote_delivery","Plan dedicated branch pushed",item.delivery_id,item.authorized_by,"pushed",None,reference))
        for item in delivery_store.pull_requests()[0]:
            if item.delivery_id in delivery_ids:
                reference=f"remote-delivery/pull-requests/{item.pr_record_id}.json";items.append(TimelineItem(item.created_at,"pull_request","Plan pull request proposed",item.pr_record_id,item.created_by,"proposed",None,reference))
                if item.remote_created_at:items.append(TimelineItem(item.remote_created_at,"pull_request","Plan remote pull request created",item.pr_record_id,item.authorized_by,"created",None,reference))
        return sorted(items,key=lambda x:(x.timestamp is None,x.timestamp or "",x.kind,x.record_reference))

    def _task_spans(self, project, task_id):
        data=self._records(project,task_id);task=data["task"];latest=self._latest_run(project,task_id);trace=self._trace(task,latest)
        spans=[]
        def add(kind,name,subject,start,finish,status,metadata=None,parent=None):
            spans.append(ExecutionSpan(stable_id("span_",{"trace":trace.trace_id,"kind":kind.value,"subject":subject}),trace.trace_id,parent,kind,name,start,finish,str(status.value if hasattr(status,"value") else status),subject,metadata or {}))
        for x in data["requirements"]:add(SpanKind.REQUIREMENT_RESOLUTION,"Resolve task requirements",x.resolution_id,x.created_at,x.created_at,"completed",{"required":[i.value for i in x.required_capabilities]})
        for x in data["routing"]:add(SpanKind.ROUTING,"Select execution agent",x.routing_id,x.created_at,x.created_at,"selected" if x.succeeded else "failed",{"reason":x.reason,"selected_agent":x.selected_agent})
        for x in data["workspaces"]:add(SpanKind.WORKSPACE,"Prepare isolated workspace",x.workspace_id,x.created_at,x.completed_at,x.status,{"snapshot_commit":x.snapshot_commit})
        for x in data["runs"]:add(SpanKind.EXECUTION,"Execute agent",x.run_id,x.started_at,x.finished_at,x.status,{"agent":x.agent,"exit_code":x.exit_code})
        for x in data["validations"]:add(SpanKind.VALIDATION,"Validate workspace",x.validation_id,x.started_at,x.completed_at,x.status,{"summary":x.summary})
        for x in data["reviewer_routing"]:add(SpanKind.ADVISORY_REVIEW,"Select advisory reviewer",x.selection_id,x.created_at,x.created_at,"selected" if x.succeeded else "failed",{"reason":x.reason})
        for x in data["advisory"]:add(SpanKind.ADVISORY_REVIEW,"Advisory review",x.suggestion_id,x.created_at,x.created_at,x.status,{"verdict":x.verdict.value})
        for x in data["reviews"]:add(SpanKind.HUMAN_REVIEW,"Human review",x.review_id,x.started_at or x.created_at,x.completed_at,x.status,{"decision":x.decision})
        for x in data["artifacts"]:add(SpanKind.ARTIFACT,"Generate typed artifact",x.artifact_id,x.created_at,x.created_at,x.status,{"artifact_type":x.artifact_type.value})
        for x in data["delegations"]:add(SpanKind.DELEGATION,"Propose delegation",x.delegation_id,x.created_at,x.created_at,x.status,{"depth":x.depth})
        for x in data["continuations"]:add(SpanKind.CONTINUATION,"Create parent continuation",x.continuation_id,x.created_at,x.created_at,x.status,{"delegation_id":x.delegation_id})
        for x in data["publishes"]:add(SpanKind.PUBLISH,"Task publish",x.publish_id,x.started_at or x.created_at,x.completed_at,x.status,{"target_branch":x.target_branch})
        return sorted(spans,key=lambda x:(x.started_at is None,x.started_at or "",x.span_id))

    def _task_usage(self, project, task_id):
        tasks=TaskStore(project);runs,_=tasks.scan_runs(task_id);records=[]
        for run_record in runs:
            run=run_record.state;attempt=None
            try:attempt=tasks.get_attempt(task_id,run.attempt)
            except (OSError,ValueError,TypeError):pass
            provider=validate_provider_usage((attempt or {}).get("provider_reported_usage"));stdout=(attempt or {}).get("stdout");stderr=(attempt or {}).get("stderr")
            context_path=project.tasks_dir/task_id/"execution-context"/f"attempt_{run.attempt:03d}.md";context_bytes=context_path.stat().st_size if context_path.is_file() else None
            measured_duration=duration_ms(run.started_at,run.finished_at)
            attempt_duration=(attempt or {}).get("duration_seconds")
            if measured_duration is None and isinstance(attempt_duration,(int,float)) and attempt_duration>=0:measured_duration=int(attempt_duration*1000)
            trace=self._trace(tasks.get_task(task_id).state,run)
            source=(attempt or {}).get("usage_source") if provider is not None else None
            if not isinstance(source,str) or not source.strip() or len(source)>200:source="durable_run+attempt"
            records.append(UsageRecord(schema_version=1,usage_id=stable_id("usage_",{"run_id":run.run_id}),subject_type="task_run",subject_id=run.run_id,agent_or_reviewer=run.agent,operation_kind="execution",status=run.status.value,started_at=run.started_at,duration_ms=measured_duration,exit_code=run.exit_code,stdout_bytes=len(stdout.encode()) if isinstance(stdout,str) else None,stderr_bytes=len(stderr.encode()) if isinstance(stderr,str) else None,input_context_bytes=context_bytes,output_bytes=(len(stdout.encode())+len(stderr.encode())) if isinstance(stdout,str) and isinstance(stderr,str) else None,provider_reported_usage=provider,estimated_cost=self.cost_rates.estimate(provider),currency=self.cost_rates.currency if self.cost_rates.estimate(provider) is not None else None,source=source,accuracy={"duration":"measured" if measured_duration is not None else "unknown","bytes":"measured" if isinstance(stdout,str) and isinstance(stderr,str) else "unknown","tokens":"provider_reported" if provider is not None else "unknown","cost":"estimated" if self.cost_rates.estimate(provider) is not None else "unknown"},trace_id=trace.trace_id))
        return sorted(records,key=lambda x:(x.started_at is None,x.started_at or "",x.usage_id))

    def _usage_summary(self, records):
        records=list(records);durations=[x.duration_ms for x in records if x.duration_ms is not None];tokens=[x.provider_reported_usage for x in records if x.provider_reported_usage is not None];costs=[x.estimated_cost for x in records if x.estimated_cost is not None]
        return {"count":len(records),"success":sum(x.status=="succeeded" for x in records),"failure":sum(x.status in {"failed","cancelled","orphaned"} for x in records),"duration_ms":sum(durations) if durations else None,"avg_duration_ms":int(sum(durations)/len(durations)) if durations else None,"known_input_tokens":sum(x["input_tokens"] for x in tokens) if tokens else None,"known_output_tokens":sum(x["output_tokens"] for x in tokens) if tokens else None,"known_estimated_cost":format(sum((self._decimal(x) for x in costs),self._decimal("0")).normalize(),"f") if costs else None,"currency":self.cost_rates.currency if costs else None}

    def _decision_trace(self,project,task_id):
        d=self._records(project,task_id);artifact_details=self.delegation_service.artifact_service.details(project.project_name,task_id);delegations=self.delegation_service.details(project.project_name,task_id)
        publish_ids={x.publish_id for x in d["publishes"]};remote_store=RemoteDeliveryStore(project);remote=[x for x in remote_store.deliveries()[0] if x.source_publish_id in publish_ids];remote_ids={x.delivery_id for x in remote}
        contexts=artifact_details["execution_contexts"]
        latest_context=max(contexts,key=lambda item:(item.get("attempt",0),item.get("created_at", "")),default=None)
        policy={"policy_id":latest_context.get("policy_id"),"policy_version":latest_context.get("policy_version"),"policy_fingerprint":latest_context.get("policy_fingerprint")} if latest_context else {"policy_id":None,"policy_version":None,"policy_fingerprint":None}
        return {"task":redact_task_fields(d["task"].to_dict(),redactor=self.redactor),"policy":policy,"requirements":[x.to_dict() for x in d["requirements"]],"routing":[{**x.to_dict(),"why_selected":x.reason} for x in d["routing"]],"selected_agent":d["task"].completed_by or d["task"].selected_agent,"workspaces":[redact_workspace_fields(x.to_dict(),redactor=self.redactor) for x in d["workspaces"]],"execution_contexts":contexts,"runs":[x.to_dict() for x in d["runs"]],"validations":[x.to_dict() for x in d["validations"]],"reviewer_routing":[{**x.to_dict(),"why_selected":x.reason} for x in d["reviewer_routing"]],"advisory_reviews":[x.to_dict() for x in d["advisory"]],"human_reviews":[x.to_dict() for x in d["reviews"]],"artifacts":artifact_details["artifacts"],"delegations":delegations["delegations"],"continuations":delegations["continuations"],"publishes":[x.to_dict() for x in d["publishes"]],"remote_deliveries":[x.to_dict() for x in remote],"pull_requests":[x.to_dict() for x in remote_store.pull_requests()[0] if x.delivery_id in remote_ids]}

    def _replay(self,project,task_id,attempt):
        if isinstance(attempt,bool) or not isinstance(attempt,int) or attempt<1:raise ValueError("Replay attempt must be positive")
        task_store=TaskStore(project);task_record=task_store.get_task(task_id)
        d=self._records(project,task_id);task=d["task"]
        if attempt>task.attempt:raise ValueError("Replay attempt does not exist")
        requirements=next((x for x in d["requirements"] if x.outer_attempt==attempt),None);routing=next((x for x in d["routing"] if x.attempt==attempt),None);run=next((x for x in d["runs"] if x.attempt==attempt),None);workspace=next((x for x in d["workspaces"] if x.attempt==attempt),None);contexts,_=ArtifactStore(project).contexts(task_id);context=next((x for x in contexts if x.attempt==attempt),None);trace=self._trace(task,run)
        validations=[x for x in d["validations"] if workspace and x.workspace_id==workspace.workspace_id];reviewer=[x for x in d["reviewer_routing"] if workspace and x.workspace_id==workspace.workspace_id];advisory=[x for x in d["advisory"] if workspace and x.workspace_id==workspace.workspace_id];reviews=[x for x in d["reviews"] if x.workspace_generation==attempt];usage=next((x for x in self._task_usage(project,task_id) if run and x.subject_id==run.run_id),None);issues=[]
        for label,value in (("routing",routing),("run",run),("execution_context",context)):
            if value is None:issues.append(f"trace_link_missing:{label}")
        try:attempt_data=task_store.get_attempt(task_id,attempt)
        except (OSError,ValueError,TypeError):attempt_data={}
        task_text=self.redactor.redact_text(task_record.task_path.read_text(encoding="utf-8"),max_chars=32000)
        run_result=None if run is None else {"run_id":run.run_id,"attempt":run.attempt,"agent":run.agent,"status":run.status.value,"started_at":run.started_at,"finished_at":run.finished_at,"exit_code":run.exit_code,"process_success":run.process_success,"effective_outcome":run.effective_outcome,"completion_evidence":run.completion_evidence,"box_evidence":run.box_evidence,"error_type":run.error_type,"error_excerpt":self.redactor.redact_text(str(attempt_data.get("stderr") or ""),max_chars=500),"stdout_bytes":len(str(attempt_data.get("stdout") or "").encode()),"stderr_bytes":len(str(attempt_data.get("stderr") or "").encode())}
        publish_ids={x.publish_id for x in d["publishes"]};remote_store=RemoteDeliveryStore(project);remote_ids=tuple(sorted(x.delivery_id for x in remote_store.deliveries()[0] if x.source_publish_id in publish_ids));pr_ids=tuple(sorted(x.pr_record_id for x in remote_store.pull_requests()[0] if x.delivery_id in remote_ids))
        body={"schema_version":1,"trace":trace.to_dict(),"task":{"task_id":task_id,"attempt":attempt,"description":task_text,"source_fingerprint":task_store.source_fingerprint(task_id),"goal_id":task.goal_id,"plan_version_id":task.plan_version_id,"plan_node_id":task.plan_node_id},"requirements":requirements.to_dict() if requirements else None,"routing":routing.to_dict() if routing else None,"selected_agent":run.agent if run else routing.selected_agent if routing else None,"execution_context":context.to_dict() if context else None,"policy_id":context.policy_id if context else None,"policy_version":context.policy_version if context else None,"policy_fingerprint":context.policy_fingerprint if context else None,"dependency_snapshot_ids":list(context.dependency_snapshots) if context else [],"artifact_handoffs":list(context.artifact_handoffs) if context else [],"workspace":{"workspace_id":workspace.workspace_id,"base_revision":workspace.base_revision,"snapshot_commit":workspace.snapshot_commit,"changed_files_count":len(workspace.changed_files),"insertions":workspace.insertions,"deletions":workspace.deletions} if workspace else None,"validations":[{"validation_id":x.validation_id,"status":x.status.value,"summary":self.redactor.redact_text(x.summary,max_chars=1000),"workspace_fingerprint":x.workspace_fingerprint} for x in validations],"reviewer_routing":[{"selection_id":x.selection_id,"selected_reviewer":x.selected_reviewer,"reason":x.reason,"snapshot_commit":x.snapshot_commit} for x in reviewer],"advisory_reviews":[{"suggestion_id":x.suggestion_id,"reviewer":x.reviewer,"verdict":x.verdict.value,"status":x.status.value,"summary":self.redactor.redact_text(x.summary,max_chars=1000),"source_fingerprint":x.source_fingerprint} for x in advisory],"human_reviews":[{"review_id":x.review_id,"status":x.status.value,"reviewer":x.reviewer,"decision":x.decision,"reason":self.redactor.redact_text(x.reason or "",max_chars=1000),"snapshot_commit":x.snapshot_commit} for x in reviews],"run_result":run_result,"usage":usage.to_dict() if usage else None,"record_references":{"task":project.runtime_reference(task_record.state_path),"task_description":project.runtime_reference(task_record.task_path),"attempt":project.runtime_reference(project.tasks_dir/task_id/"attempts"/f"attempt_{attempt:03d}.json"),"run":project.runtime_reference(project.tasks_dir/task_id/"runs"/f"{run.run_id}.json") if run else None,"context":project.runtime_reference(project.tasks_dir/task_id/"execution-context"/f"{context.context_id}.json") if context else None,"local_publish_ids":sorted(publish_ids),"remote_delivery_ids":list(remote_ids),"pull_request_record_ids":list(pr_ids)},"issues":issues}
        body=cast(Dict[str,Any],self._redact(body));fingerprint=canonical_fingerprint(body)
        return ExecutionReplayBundle(1,body["trace"],body["task"],body["requirements"],body["routing"],body["selected_agent"],body["execution_context"],body["policy_id"],body["policy_version"],body["policy_fingerprint"],tuple(body["dependency_snapshot_ids"]),tuple(body["artifact_handoffs"]),body["workspace"],tuple(body["validations"]),tuple(body["reviewer_routing"]),tuple(body["advisory_reviews"]),tuple(body["human_reviews"]),body["run_result"],body["usage"],body["record_references"],tuple(body["issues"]),fingerprint)

    def _records(self,project,task_id):
        task_store=TaskStore(project);task=task_store.get_task(task_id).state;runs,run_issues=task_store.scan_runs(task_id);requirements,ri=RequirementStore(project).scan(task_id);routing,roi=RoutingStore(project).scan(task_id);workspaces,wi=WorkspaceStore(project).scan(task_id);validations,vi=ValidationStore(project).scan(task_id);reviews,hri=ReviewStore(project).scan(task_id);reviewer,rri=ReviewerRoutingStore(project).scan(task_id);advisory,ari=AdvisoryReviewStore(project).scan(task_id);artifacts,ai=ArtifactStore(project).artifacts(task_id);delegations,di=DelegationStore(project).proposals(task_id);continuations,ci=DelegationStore(project).continuations(task_id);publishes,pi=PublishStore(project).scan(task_id)
        return {"task":task,"runs":[x.state for x in runs],"requirements":requirements,"routing":routing,"workspaces":workspaces,"validations":validations,"reviews":reviews,"reviewer_routing":reviewer,"advisory":advisory,"artifacts":artifacts,"delegations":delegations,"continuations":continuations,"publishes":publishes,"issues":[*run_issues,*ri,*roi,*wi,*vi,*hri,*rri,*ari,*ai,*di,*ci,*pi]}

    def _reviewer_analytics(self,project,tasks):
        rows=defaultdict(lambda:{"reviews":0,"verdicts":Counter(),"human_outcomes":Counter()});overrides=Counter()
        for task in tasks:
            suggestions,_=AdvisoryReviewStore(project).scan(task.state.id);reviews,_=ReviewStore(project).scan(task.state.id)
            for suggestion in suggestions:
                row=rows[suggestion.reviewer];row["reviews"]+=1;row["verdicts"][suggestion.verdict.value]+=1
                human=next((x for x in reviews if x.advisory_suggestion_id==suggestion.suggestion_id),None)
                if human:
                    row["human_outcomes"][human.status.value]+=1
                    if suggestion.verdict.value=="needs_changes" and human.status==ReviewStatus.ACCEPTED:overrides["needs_changes_to_accept"]+=1
                    if suggestion.verdict.value=="looks_good" and human.status==ReviewStatus.REWORK_REQUESTED:overrides["looks_good_to_rework"]+=1
        return [{"reviewer":name,"reviews":value["reviews"],"verdict_distribution":dict(value["verdicts"]),"human_outcomes_afterward":dict(value["human_outcomes"]),"quality_score":None} for name,value in sorted(rows.items())],dict(overrides)

    def _delegation_analytics(self,project,tasks):
        result={"proposed":0,"approved":0,"rejected":0,"materialized":0,"continued":0,"approval_to_specialist_ms":[],"specialist_to_artifact_accept_ms":[],"artifact_accept_to_continuation_ms":[]};store=DelegationStore(project);artifact_store=ArtifactStore(project)
        for task in tasks:
            proposals,_=store.proposals(task.state.id);decisions,_=store.decisions(task.state.id);links,_=store.links(task.state.id);continuations,_=store.continuations(task.state.id);result["proposed"]+=len(proposals);result["approved"]+=sum(x.decision.value=="approved" for x in decisions);result["rejected"]+=sum(x.decision.value=="rejected" for x in decisions);result["materialized"]+=len(links);result["continued"]+=len(continuations)
            decision_by={x.delegation_id:x for x in decisions};continuation_by={x.delegation_id:x for x in continuations}
            for link in links:
                specialist=TaskStore(project).get_task(link.delegated_task_id).state;decision=decision_by.get(link.delegation_id);continuation=continuation_by.get(link.delegation_id)
                first=duration_ms(decision.created_at if decision else None,specialist.completed_at);result["approval_to_specialist_ms"].append(first) if first is not None else None
                artifacts,_=artifact_store.artifacts(specialist.id);artifact_decisions,_=artifact_store.decisions(specialist.id);accepted=[x for x in artifact_decisions if x.decision.value=="accepted"]
                if artifacts and accepted:
                    second=duration_ms(specialist.completed_at,min(x.created_at for x in accepted));result["specialist_to_artifact_accept_ms"].append(second) if second is not None else None
                    if continuation:
                        third=duration_ms(min(x.created_at for x in accepted),continuation.created_at);result["artifact_accept_to_continuation_ms"].append(third) if third is not None else None
        for key in ("approval_to_specialist_ms","specialist_to_artifact_accept_ms","artifact_accept_to_continuation_ms"):
            values=result[key];result[key]={"count":len(values),"average_ms":int(sum(values)/len(values)) if values else None}
        return result

    def _blocker(self,project,state):
        reviews,_=ReviewStore(project).scan(state.id)
        if state.status==TaskStatus.SUCCEEDED and any(x.status in {ReviewStatus.PENDING,ReviewStatus.IN_REVIEW} for x in reviews):return {"code":"review_pending","title":"Human review pending","reason":"A human review decision is required."}
        if state.status!=TaskStatus.BLOCKED:return None
        raw=state.last_error_message or state.error or state.last_failure_type or "blocked"
        mapping={"dependency_blocked":("dependency_rejected","A dependency failed or was rejected."),"plan_superseded":("plan_superseded","The bound plan version was superseded."),"delegation_parent_plan_not_active":("plan_superseded","The parent plan version is not active."),"no_eligible_agent":("no_eligible_agent","No capability-eligible available agent was found."),"artifact_context_too_large":("context_too_large","Accepted handoff context exceeds the configured bound.")}
        if state.dependency_state=="waiting":return {"code":"dependency_pending","title":"Dependency pending","reason":"One or more DAG dependencies are not human accepted."}
        code,reason=mapping.get(raw,(self._normalize_failure(raw,state) or "blocked",str(redact_task_text(raw,redactor=self.redactor))[:500]));return {"code":code,"title":code.replace("_"," ").title(),"reason":reason}

    @staticmethod
    def _normalize_failure(reason,state):
        text=str(reason or "").lower()
        for token,label in (("timeout","timeout"),("unavailable","unavailable"),("validation","validation_failure"),("no_eligible","routing_failure"),("dependency","dependency_block"),("rework","review_rework"),("delegation","delegation_reject")):
            if token in text:return label
        return "blocked" if state.status==TaskStatus.BLOCKED else None

    @staticmethod
    def _goal_task_ids(store,goal_id):
        versions,_=store.versions(goal_id);return tuple(dict.fromkeys(link.task_id for version in versions for link in store.links(goal_id,version.version_id)[0]))

    @staticmethod
    def _latest_run(project,task_id):
        runs,_=TaskStore(project).scan_runs(task_id);return max((x.state for x in runs),key=lambda x:(x.attempt,x.started_at,x.run_id),default=None)

    @staticmethod
    def _trace(task,run):
        value={"goal_id":task.goal_id,"plan_version_id":task.plan_version_id,"task_id":task.id,"attempt":run.attempt if run else task.attempt,"run_id":run.run_id if run else None}
        return TraceContext(trace_id=stable_id("trace_",value),goal_id=value["goal_id"],plan_version_id=value["plan_version_id"],task_id=value["task_id"],attempt=value["attempt"],run_id=value["run_id"])

    def _redact(self,value):
        if isinstance(value,dict):
            output={}
            for key,item in value.items():
                lowered=str(key).lower();usage_count=lowered in {"input_tokens","output_tokens","total_tokens"}
                secret=(not usage_count) and any(t in lowered for t in ("api_key","token","password","secret","credential","private_key"))
                output[str(key)]="[REDACTED]" if secret else self._redact(item)
            return output
        if isinstance(value,list):return [self._redact(x) for x in value]
        if isinstance(value,tuple):return tuple(self._redact(x) for x in value)
        if isinstance(value,str):return self.redactor.redact_text(value,max_chars=32000)
        return value

    @staticmethod
    def _replay_markdown(bundle):
        value=bundle.to_dict();sections=[]
        for key in ("trace","task","requirements","routing","execution_context","workspace","validations","reviewer_routing","advisory_reviews","human_reviews","run_result","usage","record_references","issues"):
            sections.append(f"## {key.replace('_',' ').title()}\n\n```json\n{json.dumps(value.get(key),indent=2,sort_keys=True,ensure_ascii=False)}\n```")
        return f"# Execution Replay Bundle\n\nFingerprint: `{bundle.content_fingerprint}`\n\nReplay is evidence only; it cannot execute.\n\n"+"\n\n".join(sections)+"\n"

    @staticmethod
    def _decimal(value):
        from decimal import Decimal
        return Decimal(value)

    def _project(self,name):return ProjectStore.from_name(self.projects_root,name)

    def _visible_project_names(self, principal):
        if not self.projects_root.is_dir():
            return ()
        return tuple(
            path.name for path in sorted(self.projects_root.iterdir())
            if path.is_dir() and not path.name.startswith(".")
            and self.authorization.authorize(
                principal, Capability.OBSERVABILITY_READ, path.name
            ).allowed
        )

    @staticmethod
    def _now():
        from datetime import datetime,timezone
        return datetime.now(timezone.utc).isoformat()
