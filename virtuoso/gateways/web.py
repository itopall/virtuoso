"""FastAPI gateway backed by the shared CoordinationService."""

import html
import json
import re
from typing import Iterable, Mapping, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.exception_handlers import (
    http_exception_handler, request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import (
    HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse,
)

from virtuoso.bootstrap import create_service
from virtuoso.configuration import Settings
from virtuoso.core.authorization import AuthorizationDenied, Capability, Principal, PrincipalType
from virtuoso.agents.capabilities import AgentTaskCapability, requires_workspace_mutation
from virtuoso.core.models import TaskStatus
from virtuoso.core.read_only_report import (
    PUBLISH_NOT_APPLICABLE_READ_ONLY,
    ReadOnlyReport,
)
from virtuoso.core.redaction import ConservativeContextRedactor
from virtuoso.core.task_redaction import (
    redact_task_fields,
    redact_task_text,
    redact_workspace_fields,
)
from virtuoso.core.plan_service import InvalidPlanTransition
from virtuoso.core.plan_publish import InvalidPlanPublishTransition
from virtuoso.core.artifacts import ArtifactTransitionError
from virtuoso.core.delegation import DelegationLimits, DelegationTransitionError
from virtuoso.core.remote_delivery_service import RemoteDeliveryError
from virtuoso.core.project_policy import PolicyDenied, PolicyValidationError
from virtuoso.core.workspaces import WorkspaceError
from virtuoso.core.task_service import CoordinationService
from pathlib import Path

from virtuoso.installed_release import installed_release_report
from virtuoso.pilot_operations import run_host_preflight, validate_pilot_configuration
from virtuoso.storage.review_store import InvalidReviewTransition
from virtuoso.storage.publish_store import InvalidPublishTransition
from virtuoso.storage.task_store import InvalidTaskTransition, TaskNotFoundError
from virtuoso.gateways.identity import ConfiguredWebPrincipalResolver
from virtuoso.gateways.browser_guard import BrowserOriginGuardMiddleware
from virtuoso.gateways.peer_gate import ControlAPIAuthMiddleware


def create_app(
    *,
    settings: Optional[Settings] = None,
    service: Optional[CoordinationService] = None,
    trusted_hosts: Iterable[str] = (),
) -> FastAPI:
    """Build the Web app.

    ``trusted_hosts`` adds Host names the browser guard accepts besides the
    loopback names and the configured bind host (tests use Starlette's
    ``testserver``); production callers pass nothing.
    """
    selected_settings = settings or Settings.from_environment()
    coordination = service or create_service(selected_settings)
    application = FastAPI(title="Virtuoso Control Center")
    application.state.settings = selected_settings
    application.state.coordination = coordination
    principal = ConfiguredWebPrincipalResolver(
        coordination.authorization, selected_settings.web_principal
    ).resolve()
    application.state.principal = principal
    # The configured principal is only ever applied to requests the middleware
    # admitted: a kernel-proven operator UID, or the explicit legacy TCP mode.
    auth_mode = selected_settings.control_api_auth_mode
    operator_uids = selected_settings.web_allowed_peer_uids if auth_mode == "unix" else ()
    # Inner layer (added first): requests the auth middleware admitted over TCP,
    # the only way a browser reaches the API, must name a trusted Host and must
    # not be cross-site writes. Unix peers pass through.
    application.add_middleware(
        BrowserOriginGuardMiddleware,
        trusted_hosts=(selected_settings.web_host, *trusted_hosts),
    )
    application.add_middleware(
        ControlAPIAuthMiddleware, mode=auth_mode, operator_uids=operator_uids
    )
    application.state.control_api_mode = auth_mode
    application.state.control_api_operator_uids = tuple(operator_uids)

    # Browser requests (an HTML route, or a form that sent response_mode=html)
    # get a readable, escaped error page; every other caller keeps the JSON body.
    @application.exception_handler(StarletteHTTPException)
    async def http_error_handler(request, error):
        if error.status_code < 500 and await _is_browser_request(request):
            return _browser_error_page(
                request, error.status_code, error.detail, headers=error.headers,
            )
        return await http_exception_handler(request, error)

    @application.exception_handler(RequestValidationError)
    async def validation_error_handler(request, error):
        if await _is_browser_request(request):
            return _browser_error_page(request, 422, _validation_summary(error))
        return await request_validation_exception_handler(request, error)

    @application.exception_handler(AuthorizationDenied)
    async def authorization_denied_handler(request, __):
        detail = "Bu işlem için yetkiniz yok."
        if await _is_browser_request(request):
            return _browser_error_page(request, 403, detail)
        return JSONResponse(status_code=403, content={"detail": detail})

    @application.exception_handler(PolicyDenied)
    async def policy_denied_handler(request, error):
        if await _is_browser_request(request):
            return _browser_error_page(request, 409, error.decision.reason)
        return JSONResponse(status_code=409,content={"detail":error.decision.reason,"policy":error.decision.to_dict()})

    @application.get("/", response_class=HTMLResponse)
    def dashboard():
        _require(
            coordination, principal, Capability.TASK_READ,
            resource_type="dashboard", resource_id="dashboard",
        )
        supervisor = (
            coordination.get_supervisor_health()
            if coordination.can(principal, Capability.SUPERVISOR_READ)
            else {"state": "not authorized"}
        )
        outbox = (
            coordination.get_outbox_health()
            if coordination.can(principal, Capability.SUPERVISOR_READ)
            else {"pending_events": 0, "failed_deliveries": 0}
        )
        issues = (
            coordination.list_issues()
            if coordination.can(principal, Capability.ISSUES_READ)
            else []
        )
        workspaces = [
            item for item in coordination.list_workspaces()
            if coordination.can(
                principal, Capability.WORKSPACE_READ, item.project
            )
        ]
        projects = [
            name for name in coordination.list_projects()
            if coordination.can(principal, Capability.TASK_READ, name)
        ]
        options = "".join(
            f'<option value="{html.escape(name)}">{html.escape(name)}</option>'
            for name in projects
        )
        project_items = "".join(
            f"<li>📁 {html.escape(name)}</li>" for name in projects
        ) or "<li>Henüz aktif proje yok</li>"
        agent_options = '<option value="auto">Auto (deterministic routing)</option>' + "".join(
            f'<option value="{html.escape(agent.key)}">'
            f"{html.escape(agent.display_name)}</option>"
            for agent in coordination.agent_definitions()
        )
        agent_rows = "".join(_agent_row(item) for item in coordination.agent_statuses())
        reviewer_rows = []
        for name in projects:
            try:
                reviewer_rows.extend(
                    _reviewer_status_row(name, item)
                    for item in coordination.reviewer_statuses(name)
                )
            except ValueError as error:
                reviewer_rows.append(
                    f'<tr><td>{html.escape(name)}</td><td colspan="8">'
                    f'{html.escape(str(error)[:200])}</td></tr>'
                )
        reviewer_rows_html = "".join(reviewer_rows) or (
            '<tr><td colspan="9">No configured reviewers</td></tr>'
        )
        reviewer_issue_rows = "".join(_issue_row(item) for item in issues if item.get("record_type")=="reviewer_routing_state") or '<tr><td colspan="5">No quarantined reviewer-routing records</td></tr>'
        policy_rows = []
        for name in projects:
            try:
                policy_rows.append(_routing_policy_row(name, coordination.get_project_routing_policy(name)))
            except ValueError as error:
                policy_rows.append(_routing_policy_error_row(name, str(error)))
        policy_rows_html = "".join(policy_rows) or '<tr><td colspan="6">No projects</td></tr>'
        visible_tasks = [
            item for item in coordination.list_tasks()
            if coordination.can(principal, Capability.TASK_READ, item.state.project)
        ]
        task_rows = "".join(
            _task_row(
                _task_payload(item),
                frozenset(
                    capability.value for capability in Capability
                    if coordination.can(principal, capability, item.state.project)
                ),
            )
            for item in visible_tasks
        )
        if not task_rows:
            task_rows = '<tr><td colspan="14">Henüz görev yok</td></tr>'
        suggestion_rows = "".join(
            _suggestion_rows(
                _task_payload(item),
                frozenset(
                    capability.value for capability in Capability
                    if coordination.can(principal, capability, item.state.project)
                ),
                coordination.analyzer_names(),
            )
            for item in visible_tasks
        )
        if not suggestion_rows:
            suggestion_rows = '<tr><td colspan="9">No requirement suggestions</td></tr>'
        advisory_review_rows = "".join(
            _advisory_review_rows(
                _task_payload(item),
                frozenset(
                    capability.value for capability in Capability
                    if coordination.can(principal, capability, item.state.project)
                ),
                coordination.reviewer_names(),
            )
            for item in visible_tasks
            if coordination.can(
                principal, Capability.REVIEW_ADVISORY_READ, item.state.project
            )
        )
        if not advisory_review_rows:
            advisory_review_rows = (
                '<tr><td colspan="9">No visible advisory review suggestions</td></tr>'
            )
        issue_rows = "".join(_issue_row(item) for item in issues[:50])
        if not issue_rows:
            issue_rows = '<tr><td colspan="5">Data issue yok</td></tr>'
        workspace_rows = "".join(
            _workspace_row(redact_workspace_fields(item.to_dict()))
            for item in workspaces[:50]
        )
        if not workspace_rows:
            workspace_rows = '<tr><td colspan="8">Workspace yok</td></tr>'
        cleanup_rows = []
        if coordination.cleanup_service is not None:
            for name in projects:
                if not coordination.can(principal, Capability.CLEANUP_READ, name):
                    continue
                candidates = coordination.discover_cleanup_candidates(
                    name, principal=principal
                )
                plans, _ = coordination.list_cleanup_plans(
                    name, principal=principal
                )
                permissions = frozenset(
                    item.value for item in Capability
                    if coordination.can(principal, item, name)
                )
                cleanup_rows.extend(
                    _cleanup_candidate_row(item.to_dict()) for item in candidates
                )
                cleanup_rows.extend(
                    _cleanup_plan_row(item.to_dict(), permissions) for item in plans
                )
                if _has(permissions, Capability.CLEANUP_PLAN):
                    cleanup_rows.append(
                        f'<tr><td>{html.escape(name)}</td><td>new plan</td>'
                        '<td>eligible candidates only</td><td>-</td><td>-</td>'
                        f'<td><form method="post" action="/cleanup/{html.escape(name)}/plans">'
                        '<button type="submit">Create Cleanup Plan</button></form></td></tr>'
                    )
        cleanup_rows_html = "".join(cleanup_rows) or (
            '<tr><td colspan="6">Cleanup unavailable or no visible records</td></tr>'
        )
        goal_rows = []
        for name in projects:
            if not coordination.can(principal, Capability.PLAN_READ, name):
                continue
            permissions = frozenset(
                item.value for item in Capability
                if coordination.can(principal, item, name)
            )
            for goal in coordination.list_goals(name, principal=principal):
                goal_rows.append(
                    _goal_rows(
                        coordination.get_plan_details(
                            name, goal.goal_id, principal=principal
                        ),
                        permissions,
                        coordination.planner_names(),
                    )
                )
            if _has(permissions, Capability.PLAN_GENERATE):
                goal_rows.append(_new_goal_row(name))
        goal_rows_html = "".join(goal_rows) or (
            '<tr><td colspan="8">No visible goals or plans</td></tr>'
        )
        supervisor_state = html.escape(str(supervisor.get("state", "offline")).upper())
        supervisor_summary = (
            f"<strong>{supervisor_state}</strong> · PID "
            f"{html.escape(str(supervisor.get('pid') or '-'))} · heartbeat "
            f"{html.escape(str(supervisor.get('heartbeat_at') or '-'))} · active task "
            f"{html.escape(str(supervisor.get('active_task_id') or '-'))} · lease expiry "
            f"{html.escape(str(supervisor.get('lease_expires_at') or '-'))} · queued "
            f"{int(supervisor.get('queued_count') or 0)} · last error "
            f"{html.escape(str(supervisor.get('last_error') or '-')[:240])}"
        )
        parallel_summary = (
            f"Active tasks {int(supervisor.get('active_task_count') or 0)} / "
            f"{int(supervisor.get('max_parallel_tasks') or 1)}"
        )
        outbox_summary = (
            f"Pending <strong>{int(outbox['pending_events'])}</strong> · failed "
            f"<strong>{int(outbox['failed_deliveries'])}</strong> · oldest pending "
            f"{html.escape(str(outbox.get('oldest_pending') or '-'))}"
        )
        identity = coordination.authorization_context(principal)
        identity_summary = (
            f"Acting principal: <strong>{html.escape(principal.display_name)}</strong> "
            f"(<code>{html.escape(principal.principal_id)}</code>) · Roles: "
            f"{html.escape(', '.join(identity['roles']) or '-')}"
        )
        submit_form = ""
        if coordination.can(principal, Capability.TASK_SUBMIT):
            submit_form = f"""
<form action="/upload" method="post" enctype="multipart/form-data">{_BROWSER_FORM_FIELD}
<label>Var Olan Proje</label><select name="selected_project"><option value="">Otomatik yeni proje</option>{options}</select>
<label>Görev Açıklaması</label><textarea name="description" required></textarea>
<label>Agent</label><select name="agent">{agent_options}</select>
<details><summary>Advanced routing</summary>
<label>Required capabilities (comma-separated)</label><input name="required_capabilities" placeholder="code.modify">
<label>Preferred capabilities (comma-separated)</label><input name="preferred_capabilities" placeholder="test.write">
<label>Excluded agents (comma-separated)</label><input name="excluded_agents">
</details>
<label>Dosya</label><input type="file" name="file"><button type="submit">Görevi Orkestre Et</button>
</form>"""
        return f"""<!doctype html>
<html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Virtuoso Control Center</title>
<style>
body{{font-family:system-ui;background:#090d16;color:#f1f5f9;max-width:1200px;margin:40px auto;padding:0 20px}}
.grid{{display:grid;grid-template-columns:1fr 2fr;gap:24px}} .card{{background:#161e2e;padding:24px;border-radius:14px}}
textarea,select,input,button{{width:100%;padding:10px;margin:6px 0 16px;box-sizing:border-box}} textarea{{min-height:120px}}
button{{background:#38bdf8;border:0;border-radius:8px;font-weight:700}} li{{margin:8px 0}}
table{{width:100%;border-collapse:collapse;font-size:13px}} th,td{{padding:8px;border-bottom:1px solid #334155;text-align:left}}
.actions form{{display:inline}} .actions button{{width:auto;margin:2px;padding:5px 8px}} code{{word-break:break-all}}
</style></head><body><h1>🎼 Virtuoso Multi-Project Engine</h1><p>{identity_summary}</p>
<p><a href="/operations">Operations: timelines, decision traces, usage, and replay evidence</a></p>
<div class="grid"><section class="card"><h2>Aktif Projeler</h2><ul>{project_items}</ul></section>
<section class="card"><h2>Görev / Proje Tetikleyici</h2>
{submit_form}</section></div>
<section class="card"><h2>Supervisor</h2><p>{supervisor_summary}</p><p>{parallel_summary}</p></section>
<section class="card"><h2>Event Outbox</h2><p>{outbox_summary}</p></section>
<section class="card"><h2>Agents</h2><table><thead><tr>
<th>Agent</th><th>Enabled</th><th>Available</th><th>Version</th><th>Capabilities</th><th>Priority</th>
</tr></thead><tbody>{agent_rows}</tbody></table></section>
<section class="card"><h2>Advisory Reviewers</h2><table><thead><tr>
<th>Project</th><th>Reviewer</th><th>Agent</th><th>Enabled</th><th>Available</th>
<th>review.suggest</th><th>Priority</th><th>Policy</th><th>Diagnostic</th>
</tr></thead><tbody>{reviewer_rows_html}</tbody></table></section>
<section class="card"><h2>Reviewer-routing quarantine</h2><p><a href="/issues/reviewer-routing">Filtered read-only view</a></p><table><thead><tr><th>Project</th><th>Path</th><th>Type</th><th>Error</th><th>Detected</th></tr></thead><tbody>{reviewer_issue_rows}</tbody></table></section>
<section class="card"><h2>Artifact quarantine</h2><p><a href="/issues/artifacts">Acknowledge/export without source mutation</a></p></section>
<section class="card"><h2>Project Routing Policies</h2><table><thead><tr>
<th>Project</th><th>Required</th><th>Preferred capabilities</th><th>Preferred agents</th><th>Excluded</th><th>Policy ID</th>
</tr></thead><tbody>{policy_rows_html}</tbody></table></section>
<section class="card"><h2>Goals / Human-approved Task DAGs</h2>
<p>Planner output is advisory. Tasks are created only after human approval and explicit activation.</p>
<table><thead><tr><th>Project / Goal</th><th>Plan</th><th>Node</th><th>Dependencies</th>
<th>Capabilities</th><th>Task</th><th>State</th><th>Actions</th></tr></thead>
<tbody>{goal_rows_html}</tbody></table></section>
<section class="card"><h2>Task Supervisor</h2><table><thead><tr>
<th>Task</th><th>Project</th><th>Status</th><th>Selected</th><th>Current</th>
<th>Attempts / Retries</th><th>Validation</th><th>Review</th><th>Snapshot</th>
<th>PID</th><th>Heartbeat</th><th>Updated</th><th>Last error</th><th>Actions</th>
</tr></thead><tbody>{task_rows}</tbody></table></section>
<section class="card"><h2>Requirement Suggestions</h2>
<p>Advisory only; confidence never accepts or routes automatically.</p>
<table><thead><tr><th>Task</th><th>Analyzer</th><th>Required</th><th>Preferred</th>
<th>Kind</th><th>Confidence</th><th>Reason</th><th>Status</th><th>Actions</th></tr></thead>
<tbody>{suggestion_rows}</tbody></table></section>
<section class="card"><h2>AI Review Suggestions</h2>
<p>Snapshot-bound advisory evidence only; human review remains authoritative.</p>
<table><thead><tr><th>Task / Suggestion</th><th>Reviewer</th><th>Verdict</th>
<th>Confidence</th><th>Summary</th><th>Findings</th><th>Snapshot</th>
<th>Status</th><th>Action</th></tr></thead>
<tbody>{advisory_review_rows}</tbody></table></section>
<section class="card"><h2>Task Workspaces</h2><table><thead><tr>
<th>Workspace</th><th>Task</th><th>Project</th><th>Status</th><th>Branch</th>
<th>Base</th><th>Path</th><th>Changes</th>
</tr></thead><tbody>{workspace_rows}</tbody></table></section>
<section class="card"><h2>Retention / Cleanup</h2><p>Preserve-first; plans do not delete.</p>
<table><thead><tr><th>Project</th><th>Resource/Plan</th><th>State/Reason</th>
<th>Age</th><th>Estimated</th><th>Action</th></tr></thead>
<tbody>{cleanup_rows_html}</tbody></table></section>
<section class="card"><h2>Data Issues / Quarantine</h2><table><thead><tr>
<th>Project</th><th>Path</th><th>Type</th><th>Error</th><th>Detected</th>
</tr></thead><tbody>{issue_rows}</tbody></table></section></body></html>"""

    @application.post("/upload")
    async def handle_upload(
        selected_project: Optional[str] = Form(None),
        description: str = Form(...),
        agent: str = Form(...),
        required_capabilities: str = Form(""),
        preferred_capabilities: str = Form(""),
        excluded_agents: str = Form(""),
        file: Optional[UploadFile] = File(None),
        response_mode: Optional[str] = Form(None),
        new_project: Optional[str] = Form(None),
    ):
        project = selected_project.strip() if selected_project else None
        # A direct call that omits the field leaves FastAPI's Form() default.
        requested_new = new_project.strip() if isinstance(new_project, str) else None
        if project and requested_new:
            raise HTTPException(
                status_code=400,
                detail="Ya var olan bir projeyi seçin ya da yeni proje adı verin; ikisi birden olmaz.",
            )
        if requested_new:
            # #179: the operator names the new project; the slug derived from
            # the description stays the default when no name is given.
            try:
                project = coordination.validate_new_project_name(requested_new)
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error
        elif project and project not in coordination.list_projects():
            raise HTTPException(status_code=400, detail="Geçersiz proje seçimi")
        asset_content = None
        asset_name = None
        if file and file.filename:
            asset_content = await file.read(selected_settings.max_upload_bytes + 1)
            if len(asset_content) > selected_settings.max_upload_bytes:
                raise HTTPException(status_code=413, detail="Dosya boyutu limiti aşıldı")
            asset_name = file.filename
        try:
            submission = coordination.submit_task(
                description,
                principal=principal,
                agent=agent,
                project_name=project,
                source="Web Gateway",
                asset_name=asset_name,
                asset_content=asset_content,
                required_capabilities=_csv(required_capabilities),
                preferred_capabilities=_csv(preferred_capabilities),
                excluded_agents=_csv(excluded_agents),
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (KeyError, ValueError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return _browser_redirect(response_mode, submission.task_id, {
            "status": "queued",
            "project": submission.project,
            "task_id": submission.task_id,
            "task_file": f"{submission.task_id}/task.md",
        })

    @application.get("/health")
    def health():
        return {
            "status": "ok",
            "service": "virtuoso-daemon",
            "principal": str(principal.principal_id),
        }

    @application.get("/projects")
    def list_projects_endpoint():
        try:
            projects = [
                name for name in coordination.list_projects()
                if coordination.can(principal, Capability.TASK_READ, name)
            ]
            return {"projects": projects}
        except AuthorizationDenied as error:
            raise _forbidden(error) from error

    @application.get("/projects/{project}/dag")
    def project_dag(project: str, goal_id: Optional[str] = None):
        try:
            return coordination.get_project_dag(
                project, principal=principal, goal_id=goal_id
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except Exception as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/tasks")
    def list_tasks(project: Optional[str] = None):
        try:
            items = coordination.list_tasks(project)
            visible = []
            for item in items:
                if not coordination.can(
                    principal, Capability.TASK_READ, item.state.project
                ):
                    continue
                payload = _task_payload(item)
                if not coordination.can(
                    principal, Capability.REVIEW_ADVISORY_READ, item.state.project
                ):
                    payload.pop("advisory_reviews", None)
                    payload.pop("reviewer_routing", None)
                    payload.pop("reviewer_routings", None)
                visible.append(payload)
            if project:
                _require(
                    coordination, principal, Capability.TASK_READ, project,
                    resource_type="project", resource_id=project,
                )
            return {"tasks": visible}
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post("/goals")
    def create_goal(
        project: str = Form(...),
        title: str = Form(...),
        description: str = Form(...),
    ):
        try:
            return coordination.create_goal(
                project, title, description, principal=principal
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/goals/{project}/{goal_id}")
    def goal_detail(project: str, goal_id: str):
        try:
            payload = coordination.get_plan_details(
                project, goal_id, principal=principal
            )
            if coordination.can(principal, Capability.REMOTE_READ, project):
                remote = coordination.get_remote_delivery_records(
                    project, principal=principal
                )
                deliveries = [item for item in remote.get("deliveries") or []
                              if (item.get("source_provenance") or {}).get("goal_id") == goal_id]
                delivery_ids = {item.get("delivery_id") for item in deliveries}
                payload["remote_delivery"] = {
                    "deliveries": deliveries,
                    "pull_requests": [item for item in remote.get("pull_requests") or []
                                      if item.get("delivery_id") in delivery_ids],
                    "status_url": f"/remote/{project}",
                }
            return payload
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @application.get("/projects/{project}/goals.json")
    def project_goals_json(project: str):
        """Bounded goal list for API clients (#88 P1-3)."""
        try:
            goals = coordination.list_goals(project, principal=principal)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        can_generate = coordination.can(principal, Capability.PLAN_GENERATE, project)
        return _goal_list_view(
            goals,
            can_create=can_generate,
            planners=coordination.planner_names() if can_generate else (),
        )

    @application.get("/goals/{project}/{goal_id}/summary.json")
    def goal_summary_json(project: str, goal_id: str):
        """Bounded, redacted plan lifecycle summary for API clients (#88 P1-3)."""
        try:
            details = coordination.get_plan_details(project, goal_id, principal=principal)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (KeyError, ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=404, detail="Goal not found") from error
        can_generate = coordination.can(principal, Capability.PLAN_GENERATE, project)
        return _plan_summary_view(
            details,
            can_generate=can_generate,
            planners=coordination.planner_names() if can_generate else (),
            # PlanService.activate/cancel also require an operator principal.
            can_execute=coordination.can(principal, Capability.PLAN_EXECUTE, project)
            and principal.principal_type == PrincipalType.OPERATOR,
            publish_rights=_plan_publish_rights(coordination, principal, project),
        )

    @application.get("/goals/{project}/{goal_id}/graph")
    def goal_graph(project: str, goal_id: str, version_id: Optional[str] = None):
        try:
            return coordination.get_plan_graph(
                project, goal_id, version_id, principal=principal,
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (KeyError, ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @application.get("/goals/{project}/{goal_id}/visual", response_class=HTMLResponse)
    def goal_visual(project: str, goal_id: str, version_id: Optional[str] = None):
        try:
            details = coordination.get_plan_details(project, goal_id, principal=principal)
            return _plan_evolution_page(details, selected_version_id=version_id)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (KeyError, ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @application.get(
        "/goals/{project}/{goal_id}/observability", response_class=HTMLResponse
    )
    def goal_observability(
        project: str, goal_id: str, cursor: Optional[str] = None, limit: int = 50
    ):
        try:
            details = coordination.get_goal_observability(
                project, goal_id, principal=principal, cursor=cursor, limit=limit
            )
            return _goal_observability_page(project, goal_id, details)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (KeyError, ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @application.get("/goals/{project}/{goal_id}/comparisons/{comparison_id}", response_class=HTMLResponse)
    def plan_comparison(project: str, goal_id: str, comparison_id: str):
        try:
            details = coordination.get_plan_details(project, goal_id, principal=principal)
            return _comparison_page(details, comparison_id)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (KeyError, ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @application.post("/goals/{project}/{goal_id}/plans")
    def generate_plan(
        project: str,
        goal_id: str,
        planner_name: Optional[str] = Form(None),
    ):
        try:
            selected = planner_name.strip() if planner_name else None
            return coordination.generate_plan(
                project,
                goal_id,
                principal=principal,
                planner_name=selected,
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (KeyError, ValueError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post("/goals/{project}/{goal_id}/versions/{version_id}/replans")
    def request_replan(project: str, goal_id: str, version_id: str, reason: str = Form(...)):
        try:
            return coordination.request_plan_replan(project, goal_id, version_id, reason, principal=principal).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidPlanTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post("/goals/{project}/{goal_id}/replans/{request_id}/plans")
    def generate_replan(project: str, goal_id: str, request_id: str, planner_name: Optional[str] = Form(None)):
        try:
            selected = planner_name.strip() if planner_name else None
            return coordination.generate_replan(project, goal_id, request_id, principal=principal, planner_name=selected).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidPlanTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except (KeyError, ValueError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post(
        "/goals/{project}/{goal_id}/plans/{plan_id}/{decision}"
    )
    def decide_plan(
        project: str,
        goal_id: str,
        plan_id: str,
        decision: str,
        reason: str = Form(""),
        modified_output: Optional[str] = Form(None),
        high_impact_acknowledged: bool = Form(False),
    ):
        try:
            record, version = coordination.decide_plan(
                project,
                goal_id,
                plan_id,
                decision,
                principal=principal,
                reason=reason,
                modified_output=modified_output,
                high_impact_acknowledged=high_impact_acknowledged,
            )
            return {
                "decision": record.to_dict(),
                "approved_version": version.to_dict() if version else None,
            }
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidPlanTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post(
        "/goals/{project}/{goal_id}/versions/{version_id}/activate"
    )
    def activate_plan(project: str, goal_id: str, version_id: str):
        try:
            return coordination.activate_plan(
                project, goal_id, version_id, principal=principal
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidPlanTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post(
        "/goals/{project}/{goal_id}/versions/{version_id}/cancel"
    )
    def cancel_plan(project: str, goal_id: str, version_id: str):
        try:
            return coordination.cancel_plan(
                project, goal_id, version_id, principal=principal
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidPlanTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.post(
        "/goals/{project}/{goal_id}/versions/{version_id}/integrations"
    )
    def create_plan_integration(
        project: str,
        goal_id: str,
        version_id: str,
        target_branch: Optional[str] = Form(None),
    ):
        try:
            return coordination.create_plan_integration(
                project, goal_id, version_id,
                target_branch.strip() if target_branch else None,
                principal=principal,
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidPlanPublishTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post(
        "/goals/{project}/{goal_id}/integrations/{integration_id}/validate"
    )
    def validate_plan_integration(project: str, goal_id: str, integration_id: str):
        try:
            return coordination.validate_plan_integration(
                project, goal_id, integration_id, principal=principal
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidPlanPublishTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.post(
        "/goals/{project}/{goal_id}/integrations/{integration_id}/publishes"
    )
    def create_plan_publish(project: str, goal_id: str, integration_id: str):
        try:
            return coordination.create_plan_publish_proposal(
                project, goal_id, integration_id, principal=principal
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidPlanPublishTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.post(
        "/goals/{project}/{goal_id}/plan-publishes/{publish_id}/preflight"
    )
    def preflight_plan_publish(project: str, goal_id: str, publish_id: str):
        try:
            return coordination.preflight_plan_publish(
                project, goal_id, publish_id, principal=principal
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidPlanPublishTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.post(
        "/goals/{project}/{goal_id}/plan-publishes/{publish_id}/publish"
    )
    def publish_plan(project: str, goal_id: str, publish_id: str):
        try:
            return coordination.publish_plan(
                project, goal_id, publish_id, principal=principal
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidPlanPublishTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.get("/supervisor")
    def supervisor_status():
        _require(
            coordination, principal, Capability.SUPERVISOR_READ,
            resource_type="supervisor", resource_id="health",
        )
        return coordination.get_supervisor_health()

    @application.get("/operations/policy")
    def operations_policy():
        # JSON form of the profile rows on /operations/pilot (ADR 0032) for
        # the desktop settings view (#113). Names only: no paths or values.
        _require(
            coordination, principal, Capability.OBSERVABILITY_READ,
            resource_type="pilot_operations", resource_id="policy",
        )
        return {
            "agent_policy_baseline": selected_settings.agent_policy_baseline,
            "deployment_profile": selected_settings.deployment_profile,
            "agent_box": selected_settings.agent_box,
        }

    @application.get("/operations/release")
    def operations_release():
        # Read-only: which commit this daemon was installed from and whether
        # the source checkout is ahead of it (#189). Commit ids and counts
        # only; upgrade and rollback stay in scripts/install_desktop_user.py.
        _require(
            coordination, principal, Capability.OBSERVABILITY_READ,
            resource_type="pilot_operations", resource_id="release",
        )
        return installed_release_report(Path(__file__).resolve().parents[2])

    @application.get("/issues")
    def data_issues():
        _require(
            coordination, principal, Capability.ISSUES_READ,
            resource_type="issues", resource_id="all",
        )
        return {"issues": coordination.list_issues()}

    @application.get("/issues.json")
    def data_issues_json():
        """Bounded, redacted runtime issues and the resolve right for API clients (#88 P2-3)."""
        _require(
            coordination, principal, Capability.ISSUES_READ,
            resource_type="issues", resource_id="all",
        )
        return _runtime_issues_view(
            coordination.list_issues(),
            can_resolve=coordination.can(principal, Capability.QUARANTINE_ACKNOWLEDGE),
        )

    @application.get("/issues/reviewer-routing")
    def reviewer_routing_issues():
        _require(coordination,principal,Capability.ISSUES_READ,resource_type="issues",resource_id="reviewer-routing")
        return {"issues":coordination.list_reviewer_routing_issues(),"filter":"reviewer_routing_state"}

    @application.get("/reviewer-routing/{project}/{task_id}/preview")
    def reviewer_routing_preview(project: str, task_id: str, requested_reviewer: str = "auto"):
        try:return coordination.preview_reviewer_routing(project,task_id,principal=principal,requested_reviewer=requested_reviewer)
        except AuthorizationDenied as error:raise _forbidden(error) from error
        except (InvalidReviewTransition,ValueError) as error:raise HTTPException(status_code=409,detail=str(error)) from error

    @application.get("/outbox")
    def outbox_status(project: Optional[str] = None):
        try:
            _require(
                coordination, principal, Capability.SUPERVISOR_READ, project,
                resource_type="outbox", resource_id=project or "all",
            )
            return {
                "health": coordination.get_outbox_health(project),
                "events": coordination.list_outbox_events(project),
            }
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/workspaces")
    def workspace_status(
        project: Optional[str] = None,
        task_id: Optional[str] = None,
    ):
        try:
            if project:
                _require(
                    coordination, principal, Capability.WORKSPACE_READ, project,
                    resource_type="project", resource_id=project,
                )
            return {
                "workspaces": [
                    redact_workspace_fields(item.to_dict())
                    for item in coordination.list_workspaces(project, task_id=task_id)
                    if coordination.can(
                        principal, Capability.WORKSPACE_READ, item.project
                    )
                ]
            }
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/sessions")
    def list_sessions(
        project: Optional[str] = None,
        task_id: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ):
        try:
            return coordination.list_agent_sessions(
                project,
                principal=principal,
                task_id=task_id,
                limit=limit,
                offset=offset,
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/agents/telemetry")
    def agent_telemetry():
        try:
            return coordination.get_agent_telemetry(principal=principal)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/agents/{agent}/probe")
    def agent_probe(agent: str):
        try:
            return coordination.probe_agent_cli(agent, principal=principal)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/projects/{project}/pull-requests")
    def project_pull_requests(
        project: str,
        task_id: Optional[str] = None,
    ):
        try:
            return coordination.get_project_pr_and_reviews(
                project,
                principal=principal,
                task_id=task_id,
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get(
        "/workspaces/{project}/{workspace_id}/diff", response_class=HTMLResponse
    )
    def workspace_diff(project: str, workspace_id: str):
        try:
            _require(
                coordination, principal, Capability.WORKSPACE_DIFF, project,
                resource_type="workspace", resource_id=workspace_id,
            )
            diff = coordination.inspect_workspace_diff(project, workspace_id)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (ValueError, WorkspaceError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        suffix = "\n\n[DIFF TRUNCATED]" if diff.truncated else ""
        return (
            "<!doctype html><html><head><meta charset='utf-8'><title>Workspace diff</title>"
            "<style>body{background:#090d16;color:#f1f5f9;padding:24px}pre{white-space:pre-wrap}</style>"
            f"</head><body><h1>{html.escape(workspace_id)}</h1>"
            f"<p>{diff.byte_count} bytes</p><pre>{html.escape(diff.patch + suffix)}</pre></body></html>"
        )

    @application.get("/workspaces/{project}/{workspace_id}/diff.json")
    def workspace_diff_json(project: str, workspace_id: str):
        try:
            _require(
                coordination, principal, Capability.WORKSPACE_DIFF, project,
                resource_type="workspace", resource_id=workspace_id,
            )
            diff = coordination.inspect_workspace_diff(project, workspace_id)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (ValueError, WorkspaceError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {
            "workspace_id": diff.workspace_id,
            "patch": diff.patch,
            "changed_files": list(diff.changed_files),
            "truncated": diff.truncated,
            "byte_count": diff.byte_count,
        }

    @application.post("/workspaces/{project}/{workspace_id}/snapshot")
    def snapshot_workspace(
        project: str,
        workspace_id: str,
        response_mode: Optional[str] = Form(None),
    ):
        try:
            result = coordination.snapshot_workspace(
                project, workspace_id, principal=principal
            )
            return _browser_redirect(
                response_mode,
                _workspace_task_id(coordination, project, workspace_id, response_mode),
                {"commit": result.commit, "created": result.created},
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidReviewTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except (ValueError, WorkspaceError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post("/workspaces/{project}/{workspace_id}/revalidate")
    def revalidate_workspace(
        project: str,
        workspace_id: str,
        response_mode: Optional[str] = Form(None),
    ):
        try:
            result = coordination.revalidate_workspace(
                project, workspace_id, principal=principal
            ).to_dict()
            return _browser_redirect(
                response_mode,
                _workspace_task_id(coordination, project, workspace_id, response_mode),
                result,
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidReviewTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except (ValueError, WorkspaceError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/tasks/{project}/{task_id}")
    def task_detail(project: str, task_id: str):
        try:
            _require(
                coordination, principal, Capability.TASK_READ, project,
                resource_type="task", resource_id=task_id,
            )
            details = coordination.get_task(project, task_id)
            payload = _task_payload(details)
            if not coordination.can(principal, Capability.ARTIFACT_READ, project):
                for key in (
                    "artifacts", "incoming_artifact_handoffs",
                    "outgoing_artifact_handoffs", "execution_contexts",
                    "execution_context", "artifact_issues",
                ):
                    payload.pop(key, None)
            if not coordination.can(principal,Capability.DELEGATION_READ,project):
                for key in ("delegations","continuations","delegation_issues"):
                    payload.pop(key,None)
            if not coordination.can(principal, Capability.REVIEW_ADVISORY_READ, project):
                payload.pop("advisory_reviews", None)
                payload.pop("reviewer_routing", None)
                payload.pop("reviewer_routings", None)
            if coordination.can(principal, Capability.REMOTE_READ, project):
                remote = coordination.get_remote_delivery_records(
                    project, principal=principal
                )
                deliveries = [item for item in remote.get("deliveries") or []
                              if (item.get("source_provenance") or {}).get("task_id") == task_id]
                delivery_ids = {item.get("delivery_id") for item in deliveries}
                payload["remote_delivery"] = {
                    "deliveries": deliveries,
                    "pull_requests": [item for item in remote.get("pull_requests") or []
                                      if item.get("delivery_id") in delivery_ids],
                    "status_url": f"/remote/{project}",
                }
            report = coordination.get_read_only_report(details, principal=principal)
            if report is not None:
                payload["read_only_report"] = _read_only_report_view(report)
            publish = payload.get("publish") or {}
            payload["can_cancel_publish"] = bool(
                publish.get("status") in PUBLISH_CANCELLABLE_STATUSES
                and coordination.can(principal, Capability.PUBLISH_CANCEL, project)
            )
            return payload
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except TaskNotFoundError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get(
        "/tasks/{project}/{task_id}/live", response_class=HTMLResponse
    )
    def task_live(project: str, task_id: str):
        """Read-only live view built from canonical task, timeline and log APIs."""
        try:
            _require(
                coordination, principal, Capability.TASK_READ, project,
                resource_type="task", resource_id=task_id,
            )
            details = coordination.get_task(project, task_id)
            task = _task_payload(details)
            report = coordination.get_read_only_report(details, principal=principal)
            logs = coordination.get_task_logs(
                project, task_id, principal=principal, tail=_LIVE_LOG_TAIL
            )
            events = (
                _recent_task_events(coordination, principal, project, task_id)
                if coordination.can(principal, Capability.OBSERVABILITY_READ, project)
                else None
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except TaskNotFoundError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return _task_live_page(
            task, logs, events,
            report=None if report is None else _read_only_report_view(report),
        )

    @application.get("/tasks/{project}/{task_id}/logs")
    def task_logs(project: str, task_id: str, tail: int = 1000):
        try:
            return coordination.get_task_logs(
                project, task_id, principal=principal, tail=tail
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except TaskNotFoundError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get(
        "/tasks/{project}/{task_id}/observability", response_class=HTMLResponse
    )
    def task_observability(
        project: str, task_id: str, cursor: Optional[str] = None, limit: int = 50
    ):
        try:
            details = coordination.get_task_observability(
                project, task_id, principal=principal, cursor=cursor, limit=limit
            )
            return _task_observability_page(
                project, task_id, details,
                coordination.can(
                    principal, Capability.OBSERVABILITY_EXPORT, project
                ),
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except TaskNotFoundError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get(
        "/tasks/{project}/{task_id}/attempts/{attempt}/replay.json"
    )
    def task_replay_json(project: str, task_id: str, attempt: int):
        try:
            payload = coordination.export_execution_replay(
                project, task_id, attempt, principal=principal, format="json"
            )
            return JSONResponse(
                payload,
                headers={"Content-Disposition": f'attachment; filename="{task_id}-attempt-{attempt}-replay.json"'},
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (TaskNotFoundError, ValueError) as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @application.get(
        "/tasks/{project}/{task_id}/attempts/{attempt}/replay.md",
        response_class=PlainTextResponse,
    )
    def task_replay_markdown(project: str, task_id: str, attempt: int):
        try:
            payload = coordination.export_execution_replay(
                project, task_id, attempt, principal=principal, format="markdown"
            )
            return PlainTextResponse(
                payload,
                media_type="text/markdown; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{task_id}-attempt-{attempt}-replay.md"'},
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (TaskNotFoundError, ValueError) as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @application.get("/tasks/{project}/{task_id}/artifacts.json")
    def task_artifacts_json(project: str, task_id: str):
        """Bounded, redacted artifact contents for API clients (#88 P1-2)."""
        try:
            details = coordination.get_task_artifacts(project, task_id, principal=principal)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except TaskNotFoundError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return _artifact_list_view(
            details,
            can_decide=coordination.can(principal, Capability.ARTIFACT_ACCEPT, project),
        )

    @application.get(
        "/tasks/{project}/{task_id}/artifacts", response_class=HTMLResponse
    )
    def task_artifacts(project: str, task_id: str):
        try:
            details = coordination.get_task_artifacts(
                project, task_id, principal=principal
            )
            targets = [
                item.to_dict()
                for item in coordination.list_tasks(project)
                if item.state.id != task_id
                and item.state.status in {TaskStatus.QUEUED, TaskStatus.BLOCKED}
                and item.state.active_run_id is None
            ]
            permissions = frozenset(
                capability.value for capability in Capability
                if coordination.can(principal, capability, project)
            )
            return _artifact_page(project, task_id, details, targets, permissions)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except TaskNotFoundError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get(
        "/tasks/{project}/{task_id}/artifacts/{artifact_id}",
        response_class=HTMLResponse,
    )
    def artifact_detail(project: str, task_id: str, artifact_id: str):
        try:
            details = coordination.get_task_artifacts(
                project, task_id, principal=principal
            )
            artifact = next(
                item for item in details["artifacts"]
                if item["artifact_id"] == artifact_id
            )
            return _artifact_detail_page(artifact)
        except StopIteration as error:
            raise HTTPException(status_code=404, detail="Artifact not found") from error
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post(
        "/tasks/{project}/{task_id}/artifacts/{artifact_id}/handoffs"
    )
    def create_artifact_handoff(
        project: str,
        task_id: str,
        artifact_id: str,
        target_task_id: str = Form(...),
    ):
        try:
            return coordination.handoff_artifact(
                project, task_id, artifact_id, target_task_id,
                principal=principal,
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ArtifactTransitionError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except (TaskNotFoundError, ValueError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post(
        "/tasks/{project}/{task_id}/artifacts/{artifact_id}/{decision}"
    )
    def decide_artifact(
        project: str,
        task_id: str,
        artifact_id: str,
        decision: str,
        reason: str = Form(""),
    ):
        if decision not in {"accepted", "rejected"}:
            raise HTTPException(status_code=404, detail="Unknown artifact decision")
        try:
            return coordination.decide_artifact(
                project, task_id, artifact_id, decision,
                principal=principal, reason=reason,
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ArtifactTransitionError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/tasks/{project}/{task_id}/delegations.json")
    def task_delegations_json(project: str, task_id: str):
        """Bounded, redacted delegation summary for API clients (#88 P1-2)."""
        try:
            details = coordination.get_delegations(project, task_id, principal=principal)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except TaskNotFoundError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return _delegation_summary_view(
            details,
            can_decide=coordination.can(principal, Capability.DELEGATION_DECIDE, project),
            can_continue=coordination.can(principal, Capability.DELEGATION_CONTINUE, project),
        )

    @application.get("/tasks/{project}/{task_id}/delegations",response_class=HTMLResponse)
    def task_delegations(project:str,task_id:str):
        try:return _delegation_page(project,task_id,coordination.get_delegations(project,task_id,principal=principal),frozenset(x.value for x in Capability if coordination.can(principal,x,project)))
        except AuthorizationDenied as error:raise _forbidden(error) from error
        except ValueError as error:raise HTTPException(status_code=400,detail=str(error)) from error

    @application.get("/tasks/{project}/{task_id}/delegations/{delegation_id}",response_class=HTMLResponse)
    def delegation_detail(project:str,task_id:str,delegation_id:str):
        try:
            details=coordination.get_delegations(project,task_id,principal=principal);selected=next(x for x in details["delegations"] if x["delegation_id"]==delegation_id);return _delegation_trace_page(selected,details.get("continuations") or [])
        except StopIteration as error:raise HTTPException(status_code=404,detail="Delegation not found") from error
        except AuthorizationDenied as error:raise _forbidden(error) from error

    @application.post("/tasks/{project}/{task_id}/delegations/{delegation_id}/continuations")
    def continue_parent(project:str,task_id:str,delegation_id:str,artifact_ids:str=Form(...),instruction:Optional[str]=Form(None),carry_source_snapshot:Optional[str]=Form(None)):
        # An absent or empty form field keeps the legacy continuation; whitespace-only
        # or oversize text is rejected by the canonical service.
        carry=carry_source_snapshot in {"1","true","on","yes"}
        if carry_source_snapshot not in {None,"","0","false","off","no","1","true","on","yes"}:raise HTTPException(status_code=400,detail="continuation_carry_flag_invalid")
        try:return coordination.continue_parent_with_delegation(project,task_id,delegation_id,_csv(artifact_ids),principal=principal,instruction=instruction if instruction!="" else None,carry_source_snapshot=carry).to_dict()
        except AuthorizationDenied as error:raise _forbidden(error) from error
        except DelegationTransitionError as error:raise HTTPException(status_code=409,detail=str(error)) from error
        except ValueError as error:raise HTTPException(status_code=400,detail=str(error)) from error

    @application.post("/tasks/{project}/{task_id}/delegations/{delegation_id}/{decision}")
    def decide_delegation(project:str,task_id:str,delegation_id:str,decision:str,reason:str=Form(""),modified_output:str=Form(""),allow_parent_agent:bool=Form(False)):
        if decision not in {"approved","rejected","modified"}:raise HTTPException(status_code=404,detail="Unknown delegation decision")
        try:
            modified=json.loads(modified_output) if decision=="modified" else None
            record,link=coordination.decide_delegation(project,task_id,delegation_id,"approved" if decision=="modified" else decision,principal=principal,reason=reason,modified=modified,allow_parent_agent=allow_parent_agent)
            return {"decision":record.to_dict(),"link":link.to_dict() if link else None}
        except AuthorizationDenied as error:raise _forbidden(error) from error
        except DelegationTransitionError as error:raise HTTPException(status_code=409,detail=str(error)) from error
        except (ValueError,json.JSONDecodeError) as error:raise HTTPException(status_code=400,detail=str(error)) from error

    @application.get("/issues/artifacts",response_class=HTMLResponse)
    def artifact_quarantine():
        try:return _artifact_quarantine_page(coordination.list_artifact_quarantine(principal=principal),coordination.can(principal,Capability.QUARANTINE_ACKNOWLEDGE),coordination.can(principal,Capability.QUARANTINE_EXPORT))
        except AuthorizationDenied as error:raise _forbidden(error) from error

    @application.post("/issues/artifacts/{issue_id}/acknowledge")
    def acknowledge_artifact_issue(issue_id:str,reason:str=Form("")):
        try:return coordination.acknowledge_artifact_quarantine(issue_id,principal=principal,reason=reason)
        except AuthorizationDenied as error:raise _forbidden(error) from error
        except ValueError as error:raise HTTPException(status_code=404,detail=str(error)) from error

    @application.post("/issues/{issue_id}/resolve")
    def resolve_runtime_issue(issue_id: str, reason: str = Form("")):
        # Operator resolve for stale non-artifact runtime issues (ADR 0033).
        try:
            return coordination.resolve_runtime_issue(issue_id, principal=principal, reason=reason)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ValueError as error:
            status = 404 if "not found" in str(error) else 400
            raise HTTPException(status_code=status, detail=str(error)) from error

    @application.get("/issues/artifacts/{issue_id}/export")
    def export_artifact_issue(issue_id:str):
        try:return coordination.export_artifact_quarantine(issue_id,principal=principal)
        except AuthorizationDenied as error:raise _forbidden(error) from error
        except ValueError as error:raise HTTPException(status_code=404,detail=str(error)) from error

    @application.get("/routing/{project}/policy")
    def routing_policy(project: str):
        try:
            _require(
                coordination, principal, Capability.TASK_READ, project,
                resource_type="routing_policy", resource_id=project,
            )
            return coordination.get_project_routing_policy(project)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/routing/{project}/preview")
    def routing_preview(
        project: str,
        agent: str = "auto",
        required_capabilities: str = "",
        preferred_capabilities: str = "",
        excluded_agents: str = "",
    ):
        try:
            return coordination.preview_routing(
                project,
                principal=principal,
                requested_agent=agent,
                required_capabilities=_csv(required_capabilities),
                preferred_capabilities=_csv(preferred_capabilities),
                excluded_agents=_csv(excluded_agents),
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (KeyError, ValueError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post("/tasks/{project}/{task_id}/requirements")
    def amend_requirements(
        project: str,
        task_id: str,
        required_capabilities: str = Form(""),
        preferred_capabilities: str = Form(""),
        excluded_agents: str = Form(""),
        task_description: Optional[str] = Form(None),
    ):
        try:
            return coordination.amend_task_requirements(
                project,
                task_id,
                principal=principal,
                required_capabilities=_csv(required_capabilities),
                preferred_capabilities=_csv(preferred_capabilities),
                excluded_agents=_csv(excluded_agents),
                task_description=(
                    task_description if isinstance(task_description, str) else None
                ),
            ).state.to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidTaskTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post("/tasks/{project}/{task_id}/suggestions/analyze")
    def analyze_requirements(
        project: str,
        task_id: str,
        analyzer_name: Optional[str] = Form(None),
    ):
        try:
            selected = (
                analyzer_name.strip()
                if isinstance(analyzer_name, str) and analyzer_name.strip()
                else None
            )
            return coordination.analyze_task_requirements(
                project,
                task_id,
                principal=principal,
                analyzer_name=selected,
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidTaskTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post(
        "/tasks/{project}/{task_id}/suggestions/{suggestion_id}/{decision}"
    )
    def decide_suggestion(
        project: str,
        task_id: str,
        suggestion_id: str,
        decision: str,
        required_capabilities: list[str] = Form([]),
        preferred_capabilities: list[str] = Form([]),
        reason: str = Form(""),
    ):
        try:
            return coordination.decide_requirement_suggestion(
                project,
                task_id,
                suggestion_id,
                decision,
                principal=principal,
                required_capabilities=(
                    required_capabilities
                    if decision == "modified" and isinstance(required_capabilities, list)
                    else () if decision == "modified" else None
                ),
                preferred_capabilities=(
                    preferred_capabilities
                    if decision == "modified" and isinstance(preferred_capabilities, list)
                    else () if decision == "modified" else None
                ),
                reason=reason if isinstance(reason, str) else "",
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidTaskTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get(
        "/tasks/{project}/{task_id}/suggestions/{suggestion_id}/preview"
    )
    def preview_suggestion(project: str, task_id: str, suggestion_id: str):
        try:
            return coordination.preview_requirement_suggestion(
                project,
                task_id,
                suggestion_id,
                principal=principal,
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidTaskTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post("/tasks/{project}/{task_id}/cancel")
    def cancel_task(
        project: str, task_id: str, response_mode: Optional[str] = Form(None)
    ):
        return _browser_redirect(
            response_mode, task_id,
            _task_operation(coordination, principal, "cancel", project, task_id),
        )

    @application.post("/tasks/{project}/{task_id}/retry")
    def retry_task(
        project: str, task_id: str, response_mode: Optional[str] = Form(None)
    ):
        return _browser_redirect(
            response_mode, task_id,
            _task_operation(coordination, principal, "retry", project, task_id),
        )

    @application.post("/tasks/{project}/{task_id}/resume")
    def resume_task(
        project: str, task_id: str, response_mode: Optional[str] = Form(None)
    ):
        return _browser_redirect(
            response_mode, task_id,
            _task_operation(coordination, principal, "resume", project, task_id),
        )

    @application.post("/tasks/{project}/{task_id}/accept")
    def accept_review(
        project: str,
        task_id: str,
        reason: Optional[str] = Form(None),
        advisory_suggestion_id: Optional[str] = Form(None),
        response_mode: Optional[str] = Form(None),
    ):
        return _browser_redirect(response_mode, task_id, _review_operation(
            coordination, principal, "accepted", project, task_id, reason,
            advisory_suggestion_id,
        ))

    @application.post("/tasks/{project}/{task_id}/rework")
    def rework_review(
        project: str,
        task_id: str,
        reason: str = Form(...),
        advisory_suggestion_id: Optional[str] = Form(None),
        response_mode: Optional[str] = Form(None),
    ):
        return _browser_redirect(response_mode, task_id, _review_operation(
            coordination, principal, "rework_requested", project, task_id, reason,
            advisory_suggestion_id,
        ))

    @application.post("/tasks/{project}/{task_id}/reject")
    def reject_review(
        project: str,
        task_id: str,
        reason: str = Form(...),
        advisory_suggestion_id: Optional[str] = Form(None),
        response_mode: Optional[str] = Form(None),
    ):
        return _browser_redirect(response_mode, task_id, _review_operation(
            coordination, principal, "rejected", project, task_id, reason,
            advisory_suggestion_id,
        ))

    @application.post("/tasks/{project}/{task_id}/advisory-reviews")
    def run_advisory_review(
        project: str,
        task_id: str,
        reviewer_name: Optional[str] = Form(None),
        excluded_reviewers: str = Form(""),
    ):
        try:
            selected = (
                reviewer_name.strip()
                if isinstance(reviewer_name, str) and reviewer_name.strip()
                else None
            )
            return coordination.run_advisory_review(
                project,
                task_id,
                principal=principal,
                reviewer_name=selected,
                excluded_reviewers=_csv(excluded_reviewers),
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidReviewTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except (KeyError, ValueError, WorkspaceError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/tasks/{project}/{task_id}/advisory-reviews.json")
    def task_advisory_reviews_json(project: str, task_id: str):
        """Bounded, redacted advisory review state for API clients (#88)."""
        try:
            _require(
                coordination, principal, Capability.REVIEW_ADVISORY_READ, project,
                resource_type="advisory_review", resource_id=task_id,
            )
            details = coordination.get_task(project, task_id)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except TaskNotFoundError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return _advisory_review_view(
            _task_payload(details),
            can_run=coordination.can(principal, Capability.REVIEW_ADVISORY_RUN, project),
            reviewer_names=coordination.reviewer_names(),
        )

    @application.post("/tasks/{project}/{task_id}/publishes")
    def create_publish_proposal(
        project: str,
        task_id: str,
        target_branch: Optional[str] = Form(None),
        response_mode: Optional[str] = Form(None),
    ):
        try:
            selected = target_branch.strip() if target_branch else None
            record = coordination.create_publish_proposal(
                project, task_id, selected, principal=principal
            ).to_dict()
            return _browser_redirect(
                response_mode, task_id, record, publish_id=record.get("publish_id")
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except InvalidPublishTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post(
        "/publishes/{project}/{task_id}/{publish_id}/preflight"
    )
    def run_publish_preflight(
        project: str, task_id: str, publish_id: str,
        response_mode: Optional[str] = Form(None),
    ):
        # A failed preflight (conflicted / validation_failed / failed) is a
        # recorded outcome, not an HTTP error; the row shows it and offers no
        # publish action.
        return _publish_operation(
            coordination.run_publish_preflight, principal,
            project, task_id, publish_id, response_mode,
        )

    @application.post("/publishes/{project}/{task_id}/{publish_id}/authorize")
    def authorize_publish(
        project: str, task_id: str, publish_id: str,
        response_mode: Optional[str] = Form(None),
    ):
        return _publish_operation(
            coordination.authorize_publish, principal,
            project, task_id, publish_id, response_mode,
        )

    @application.post("/publishes/{project}/{task_id}/{publish_id}/publish")
    def publish(
        project: str, task_id: str, publish_id: str,
        response_mode: Optional[str] = Form(None),
    ):
        return _publish_operation(
            coordination.publish, principal,
            project, task_id, publish_id, response_mode,
        )

    @application.post("/publishes/{project}/{task_id}/{publish_id}/cancel")
    def cancel_publish(
        project: str, task_id: str, publish_id: str,
        response_mode: Optional[str] = Form(None),
    ):
        return _publish_operation(
            coordination.cancel_publish, principal,
            project, task_id, publish_id, response_mode,
        )

    @application.get("/cleanup/{project}")
    def cleanup_status(project: str):
        try:
            candidates = coordination.discover_cleanup_candidates(
                project, principal=principal
            )
            plans, issues = coordination.list_cleanup_plans(
                project, principal=principal
            )
            return {
                "candidates": [item.to_dict() for item in candidates],
                "plans": [item.to_dict() for item in plans],
                "issues": [error for _, error in issues],
            }
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post("/cleanup/{project}/plans")
    def create_cleanup_plan(project: str):
        try:
            return coordination.create_cleanup_plan(
                project, principal=principal
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.get("/cleanup/{project}/state.json")
    def cleanup_state_json(project: str):
        """Bounded, redacted cleanup candidates and plans for API clients (#88 P2-3)."""
        try:
            candidates = coordination.discover_cleanup_candidates(
                project, principal=principal
            )
            plans, issues = coordination.list_cleanup_plans(
                project, principal=principal
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return _cleanup_state_view(
            candidates, plans, [error for _, error in issues],
            can_plan=coordination.can(principal, Capability.CLEANUP_PLAN, project),
            can_execute=coordination.can(principal, Capability.CLEANUP_EXECUTE, project),
        )

    @application.post("/cleanup/{project}/plans/{plan_id}/execute")
    def execute_cleanup_plan(project: str, plan_id: str):
        try:
            return coordination.execute_cleanup_plan(
                project, plan_id, principal=principal
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.get("/operations", response_class=HTMLResponse)
    def operations_dashboard():
        try:
            details = coordination.get_operations_dashboard(principal=principal)
            details["health"] = coordination.get_system_health_report(
                principal=principal
            )
            return _operations_page(
                details,
                coordination.can(principal, Capability.OBSERVABILITY_EXPORT),
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error

    @application.get("/operations/support-bundle.json")
    def operations_support_bundle(limit: int = 50):
        try:
            return coordination.export_support_bundle(
                principal=principal, limit=limit
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/operations/pilot", response_class=HTMLResponse)
    def pilot_operations():
        _require(
            coordination, principal, Capability.OBSERVABILITY_READ,
            resource_type="pilot_operations", resource_id="pilot",
        )
        preflight = run_host_preflight(selected_settings)
        configuration = validate_pilot_configuration(selected_settings)
        report = coordination.get_pilot_readiness_report(
            principal=principal,
            preflight=preflight,
            configuration=configuration,
        )
        maintenance = coordination.get_maintenance_state(principal=principal)
        return _pilot_operations_page(
            report,
            maintenance,
            can_maintain=coordination.can(
                principal, Capability.OPERATIONS_MAINTENANCE
            ),
        )

    @application.post("/operations/pilot/maintenance", response_class=HTMLResponse)
    def pilot_maintenance(
        enabled: bool = Form(...),
        confirm: str = Form(...),
        reason: str = Form(..., min_length=1, max_length=500),
    ):
        expected = "enter_maintenance" if enabled else "exit_maintenance"
        if confirm != expected:
            raise HTTPException(status_code=400, detail="Explicit maintenance confirmation is required")
        coordination.set_maintenance_state(enabled, reason, principal=principal)
        preflight = run_host_preflight(selected_settings)
        configuration = validate_pilot_configuration(selected_settings)
        report = coordination.get_pilot_readiness_report(
            principal=principal, preflight=preflight, configuration=configuration
        )
        return _pilot_operations_page(
            report,
            coordination.get_maintenance_state(principal=principal),
            can_maintain=True,
        )

    @application.get("/operations/{project}/analytics", response_class=HTMLResponse)
    def operations_analytics(project: str):
        try:
            return _analytics_page(
                project,
                coordination.get_observability_analytics(
                    project, principal=principal
                ),
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/operations/{project}/journal", response_class=HTMLResponse)
    def operations_journal(project: str):
        try:
            return _journal_page(
                project,
                coordination.get_operation_journal(project, principal=principal),
                coordination.can(principal, Capability.OBSERVABILITY_RETRY, project),
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post("/operations/{project}/journal/{operation_id}/retry")
    def retry_quarantined_operation(
        project: str, operation_id: str, issue_id: str = Form(...)
    ):
        try:
            return coordination.retry_quarantined_operation(
                project, issue_id, operation_id, principal=principal
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.get("/remote/{project}", response_class=HTMLResponse)
    def remote_delivery_page(project: str):
        try:
            details = coordination.get_remote_delivery_records(
                project, principal=principal
            )
            details["uncertainty"] = coordination.get_remote_uncertainty(project,principal=principal)
            return _remote_delivery_page(
                project, details,
                frozenset(
                    item.value for item in Capability
                    if coordination.can(principal, item, project)
                ),
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/remote/{project}/state.json")
    def remote_delivery_state_json(project: str, publish_id: Optional[str] = None):
        """Bounded, redacted remote delivery and PR records for API clients (#88 P2-1)."""
        try:
            details = coordination.get_remote_delivery_records(project, principal=principal)
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return _remote_delivery_view(
            details,
            frozenset(item for item in Capability if coordination.can(principal, item, project)),
            publish_id=publish_id or None,
        )

    @application.post("/remote/{project}/deliveries")
    def create_remote_delivery(
        project: str,
        subject_type: str = Form(...),
        source_publish_id: str = Form(...),
        remote_name: Optional[str] = Form(None),
        remote_branch: Optional[str] = Form(None),
        target_branch: Optional[str] = Form(None),
    ):
        try:
            return coordination.create_remote_delivery(
                project, subject_type, source_publish_id, principal=principal,
                remote_name=remote_name or None,
                remote_branch=remote_branch or None,
                target_branch=target_branch or None,
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (RemoteDeliveryError, ValueError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.post("/remote/{project}/deliveries/{delivery_id}/preflight")
    def preflight_remote_delivery(project: str, delivery_id: str):
        try:
            return coordination.preflight_remote_delivery(
                project, delivery_id, principal=principal
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (RemoteDeliveryError, ValueError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.post("/remote/{project}/deliveries/{delivery_id}/push")
    def push_remote_delivery(
        project: str, delivery_id: str, confirm: str = Form(...)
    ):
        if confirm != "push_exact_commit":
            raise HTTPException(status_code=400, detail="Push confirmation is required")
        try:
            return coordination.push_remote_delivery(
                project, delivery_id, principal=principal
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (RemoteDeliveryError, ValueError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.post("/remote/{project}/deliveries/{delivery_id}/pull-requests")
    def propose_remote_pull_request(
        project: str, delivery_id: str,
        title: Optional[str] = Form(None), body: Optional[str] = Form(None),
    ):
        try:
            return coordination.propose_remote_pull_request(
                project, delivery_id, principal=principal,
                title=title or None, body=body if body else None,
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (RemoteDeliveryError, ValueError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.post("/remote/{project}/pull-requests/{pr_record_id}/preflight")
    def preflight_remote_pull_request(
        project: str, pr_record_id: str,
        title: Optional[str] = Form(None), body: Optional[str] = Form(None),
    ):
        try:
            return coordination.preflight_remote_pull_request(
                project, pr_record_id, principal=principal,
                title=title or None, body=body if body else None,
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (RemoteDeliveryError, ValueError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.post("/remote/{project}/pull-requests/{pr_record_id}/create")
    def create_remote_pull_request(
        project: str, pr_record_id: str, confirm: str = Form(...)
    ):
        if confirm != "create_pull_request":
            raise HTTPException(status_code=400, detail="PR creation confirmation is required")
        try:
            return coordination.create_remote_pull_request(
                project, pr_record_id, principal=principal
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (RemoteDeliveryError, ValueError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.post("/remote/{project}/pull-requests/{pr_record_id}/refresh")
    def refresh_remote_pull_request(project: str, pr_record_id: str):
        try:
            return coordination.refresh_remote_pull_request(
                project, pr_record_id, principal=principal
            ).to_dict()
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (RemoteDeliveryError, ValueError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.post("/projects/{project}/sync-target/preview")
    def preview_target_sync(project: str, remote_name: Optional[str] = Form(None)):
        """Fetch and compare the checked-out target branch; nothing is merged (#88 P2-1)."""
        try:
            state = coordination.inspect_target_sync(
                project, principal=principal, remote_name=remote_name or None
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (RemoteDeliveryError, ValueError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return _target_sync_view(state)

    @application.post("/projects/{project}/sync-target")
    def sync_target(
        project: str,
        confirm: str = Form(...),
        expected_local_head: str = Form(...),
        expected_remote_head: str = Form(...),
        remote_name: Optional[str] = Form(None),
    ):
        """Fast-forward-only update of the checked-out target branch (#88 P2-1)."""
        if confirm != "fast_forward_target":
            raise HTTPException(status_code=400, detail="Fast-forward confirmation is required")
        try:
            state = coordination.sync_target(
                project, principal=principal,
                expected_local_head=expected_local_head,
                expected_remote_head=expected_remote_head,
                remote_name=remote_name or None,
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (RemoteDeliveryError, ValueError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return _target_sync_view(state)

    @application.post("/remote/{project}/reconcile")
    def reconcile_remote_delivery(project: str, confirm: str = Form(...)):
        if confirm != "reconcile_forward_only":
            raise HTTPException(status_code=400, detail="Reconciliation confirmation is required")
        try:
            return coordination.reconcile_remote_delivery(
                project, principal=principal
            )
        except AuthorizationDenied as error:
            raise _forbidden(error) from error
        except (RemoteDeliveryError, ValueError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @application.post("/remote/{project}/deliveries/{delivery_id}/cancel")
    def cancel_remote_delivery(project:str,delivery_id:str,reason:str=Form(...)):
        try:return coordination.cancel_remote_delivery(project,delivery_id,reason,principal=principal).to_dict()
        except AuthorizationDenied as error:raise _forbidden(error) from error
        except (RemoteDeliveryError,ValueError) as error:raise HTTPException(status_code=409,detail=str(error)) from error

    @application.post("/remote/{project}/pull-requests/{pr_record_id}/cancel")
    def cancel_remote_pr(project:str,pr_record_id:str,reason:str=Form(...)):
        try:return coordination.cancel_remote_pull_request(project,pr_record_id,reason,principal=principal).to_dict()
        except AuthorizationDenied as error:raise _forbidden(error) from error
        except (RemoteDeliveryError,ValueError) as error:raise HTTPException(status_code=409,detail=str(error)) from error

    @application.get("/projects/{project}/policy",response_class=HTMLResponse)
    def project_policy(project:str):
        try:return _project_policy_page(project,coordination.get_project_policy(project,principal=principal),frozenset(item.value for item in Capability if coordination.can(principal,item,project)))
        except AuthorizationDenied as error:raise _forbidden(error) from error
        except (PolicyValidationError,ValueError) as error:raise HTTPException(status_code=409,detail=str(error)) from error

    @application.post("/projects/{project}/policy/drafts")
    def create_policy_draft(project:str,profile:str=Form(...),overrides_json:str=Form("{}")):
        try:
            overrides=json.loads(overrides_json)
            return coordination.create_project_policy_draft(project,profile,overrides,principal=principal).to_dict()
        except AuthorizationDenied as error:raise _forbidden(error) from error
        except (json.JSONDecodeError,PolicyValidationError,ValueError) as error:raise HTTPException(status_code=409,detail=str(error)) from error

    @application.post("/projects/{project}/policy/{policy_id}/activate")
    def activate_policy(project:str,policy_id:str,confirm:str=Form(...)):
        if confirm!="activate_policy_version":raise HTTPException(status_code=400,detail="Policy activation confirmation is required")
        try:return coordination.activate_project_policy(project,policy_id,principal=principal).to_dict()
        except AuthorizationDenied as error:raise _forbidden(error) from error
        except (PolicyValidationError,ValueError) as error:raise HTTPException(status_code=409,detail=str(error)) from error

    @application.get("/projects/{project}/policy/{policy_id}/diff",response_class=HTMLResponse)
    def policy_diff(project:str,policy_id:str):
        try:return _project_policy_diff_page(project,policy_id,coordination.compare_project_policy(project,policy_id,principal=principal))
        except AuthorizationDenied as error:raise _forbidden(error) from error
        except (PolicyValidationError,ValueError) as error:raise HTTPException(status_code=409,detail=str(error)) from error

    @application.get("/goals/{project}/{goal_id}/versions/{version_id}/replay.json")
    def plan_replay(project:str,goal_id:str,version_id:str):
        try:return JSONResponse(coordination.export_plan_replay(project,goal_id,version_id,principal=principal),headers={"Content-Disposition":f'attachment; filename="{goal_id}-{version_id}-replay.json"'})
        except AuthorizationDenied as error:raise _forbidden(error) from error
        except (PolicyValidationError,ValueError) as error:raise HTTPException(status_code=409,detail=str(error)) from error

    return application


app = create_app()


def get_active_projects():
    return app.state.coordination.list_projects()


# Browser forms opt in to Post/Redirect/Get with this hidden field. API clients
# (desktop, scripts) never send it and keep receiving the JSON payload.
_BROWSER_RESPONSE_MODE = "html"
_BROWSER_FORM_FIELD = (
    f'<input type="hidden" name="response_mode" value="{_BROWSER_RESPONSE_MODE}">'
)
_TASK_ANCHOR_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_FORM_CONTENT_TYPES = frozenset({"application/x-www-form-urlencoded", "multipart/form-data"})
_ERROR_DETAIL_LIMIT = 2000
_ERROR_TITLES = {
    400: "Geçersiz istek",
    403: "Yetki yok",
    404: "Bulunamadı",
    405: "Bu işlem bu adreste desteklenmiyor",
    409: "İşlem şu anda yapılamıyor",
    413: "Dosya çok büyük",
    422: "Eksik veya geçersiz form alanı",
}
_ERROR_REDACTOR = ConservativeContextRedactor()


async def _is_browser_request(request) -> bool:
    """True for an HTML page route, or a form that opted in with response_mode=html."""
    route = request.scope.get("route")
    if getattr(route, "response_class", None) is HTMLResponse:
        return True
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type not in _FORM_CONTENT_TYPES:
        return False
    try:
        # The route already parsed the body; Starlette returns the cached form.
        form = await request.form()
    except Exception:  # unreadable body: keep the unchanged JSON contract
        return False
    return form.get("response_mode") == _BROWSER_RESPONSE_MODE


def _validation_summary(error) -> str:
    fields = sorted({
        str(item.get("loc", ())[-1]) for item in error.errors() if item.get("loc")
    })
    return "Kontrol edilecek alanlar: " + (", ".join(fields) or "bilinmiyor")


def _browser_error_page(request, status_code, detail, *, headers=None) -> HTMLResponse:
    """Escaped, redacted error page that leads back to the dashboard."""
    if not isinstance(detail, str):
        detail = json.dumps(detail, ensure_ascii=False, default=str)
    message = _ERROR_REDACTOR.redact_text(detail or "", max_chars=_ERROR_DETAIL_LIMIT)
    title = _ERROR_TITLES.get(status_code, "İstek tamamlanamadı")
    links = ['<a href="/">Kontrol Merkezine dön</a>']
    task_id = request.path_params.get("task_id")
    if isinstance(task_id, str) and _TASK_ANCHOR_ID.fullmatch(task_id):
        links.append(f'<a href="/#task-{task_id}">Görev satırına git</a>')
    page = (
        '<!doctype html><html lang="tr"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width">'
        f"<title>{status_code} · {html.escape(title)}</title>"
        "<style>body{font-family:system-ui;max-width:760px;margin:2rem auto;padding:0 1rem;"
        "background:#0b1020;color:#eef2ff}a{color:#7dd3fc;margin-right:1.2rem}"
        ".detail{border-left:5px solid #f87171;background:#172033;padding:.8rem 1rem;"
        "white-space:pre-wrap;word-break:break-word}</style></head><body>"
        f"<h1>{status_code} · {html.escape(title)}</h1>"
        f'<p class="detail">{html.escape(message)}</p>'
        f'<p>{"".join(links)}</p></body></html>'
    )
    response_headers = dict(headers or {})
    response_headers["Cache-Control"] = "no-store"
    return HTMLResponse(page, status_code=status_code, headers=response_headers)


def _browser_redirect(response_mode, task_id, payload, *, publish_id=None):
    """Return ``payload`` unchanged unless a browser form asked for a redirect.

    The target is always the local dashboard; only a validated publish or task
    id is used as a same-page fragment, so no client-supplied URL is followed.
    """
    if response_mode != _BROWSER_RESPONSE_MODE:
        return payload
    if isinstance(publish_id, str) and _TASK_ANCHOR_ID.fullmatch(publish_id):
        anchor = f"#publish-{publish_id}"
    elif isinstance(task_id, str) and _TASK_ANCHOR_ID.fullmatch(task_id):
        anchor = f"#task-{task_id}"
    else:
        anchor = ""
    return RedirectResponse(f"/{anchor}", status_code=303)


def _publish_operation(
    operation, principal, project, task_id, publish_id, response_mode
):
    try:
        record = operation(
            project, task_id, publish_id, principal=principal
        ).to_dict()
    except AuthorizationDenied as error:
        raise _forbidden(error) from error
    except InvalidPublishTransition as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return _browser_redirect(response_mode, task_id, record, publish_id=publish_id)


_PUBLISH_STAGES = ("Proposal", "Preflight", "Authorization", "Publish")
# A publish the Web and API clients offer to cancel; authorized and published
# ones are refused by the service (PublishService.cancel).
PUBLISH_CANCELLABLE_STATUSES = frozenset(
    {"proposed", "ready", "conflicted", "validation_failed", "failed"}
)
_PUBLISH_REACHED = {"proposed": 0, "checking": 0, "ready": 1, "authorized": 2, "published": 3}


def _publish_stages(publish: dict) -> str:
    """Render the publish lifecycle as done/current/failed/pending stages."""
    status = str(publish.get("status") or "")
    marks = []
    if status in {"conflicted", "validation_failed"} or (
        status == "failed" and not publish.get("authorized_by")
    ):
        failed_at = 1
    elif status == "failed":
        failed_at = 3
    else:
        failed_at = None
    for index, label in enumerate(_PUBLISH_STAGES):
        if status == "cancelled":
            mark = "✓" if index == 0 else "–"
        elif failed_at is not None:
            mark = "✓" if index < failed_at else ("✗" if index == failed_at else "○")
        elif status == "checking" and index == 1:
            mark = "…"
        else:
            reached = _PUBLISH_REACHED.get(status, -1)
            mark = "✓" if index <= reached else ("●" if index == reached + 1 else "○")
        marks.append(f"{mark} {label}")
    # failure_reason is already rendered in the same cell; not repeated here.
    return (
        f'<div id="publish-{html.escape(str(publish.get("publish_id") or ""))}" '
        'class="publish-stages"><strong>Publish stages:</strong> '
        + " → ".join(marks)
        + f" <em>({html.escape(status or 'unknown')})</em></div>"
    )


def _workspace_task_id(coordination, project, workspace_id, response_mode):
    if response_mode != _BROWSER_RESPONSE_MODE:
        return None
    try:
        workspaces = coordination.list_workspaces(project)
    except (ValueError, FileNotFoundError):
        return None
    return next(
        (item.task_id for item in workspaces if item.workspace_id == workspace_id),
        None,
    )


def _task_operation(
    coordination: CoordinationService,
    principal: Principal,
    action: str,
    project: str,
    task_id: str,
):
    operations = {
        "cancel": coordination.cancel_task,
        "retry": coordination.retry_task,
        "resume": coordination.resume_task,
    }
    try:
        record = operations[action](project, task_id, principal=principal)
        return record.state.to_dict()
    except AuthorizationDenied as error:
        raise _forbidden(error) from error
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found") from error
    except InvalidTaskTransition as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


def _review_operation(
    coordination,
    principal,
    decision,
    project,
    task_id,
    reason,
    advisory_suggestion_id=None,
):
    try:
        return coordination.review_task(
            project,
            task_id,
            decision,
            principal=principal,
            reason=reason if isinstance(reason, str) else None,
            advisory_suggestion_id=(
                advisory_suggestion_id.strip()
                if isinstance(advisory_suggestion_id, str)
                and advisory_suggestion_id.strip()
                else None
            ),
        ).to_dict()
    except AuthorizationDenied as error:
        raise _forbidden(error) from error
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found") from error
    except InvalidReviewTransition as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


def _plan_evolution_page(details: dict, selected_version_id: Optional[str] = None) -> str:
    goal=details["goal"]; versions=sorted(details.get("versions") or [],key=lambda item:int(item["version"]))
    proposal=details.get("latest_proposal")
    if versions:
        selected=next((item for item in versions if item["version_id"]==selected_version_id),versions[-1])
        current=versions[-1]["version_id"]
        options="".join(f'<option value="{html.escape(str(item["version_id"]))}" {"selected" if item["version_id"]==selected["version_id"] else ""}>Plan v{int(item["version"])} — {html.escape(str((item.get("execution") or {}).get("status") or "unknown"))}{" (current)" if item["version_id"]==current else " (historical, read-only)"}</option>' for item in versions)
        mode="current" if selected["version_id"]==current else "historical / read-only"
        graph_label=f'Plan v{int(selected["version"])}'
    elif proposal and proposal.get("status")=="generated":
        selected=dict(proposal); selected["version_id"]=proposal["plan_id"]
        incoming={item["node_id"]:[] for item in selected.get("nodes") or []}
        for edge in selected.get("edges") or []:incoming.setdefault(edge["to_node"],[]).append(edge["from_node"])
        selected["nodes"]=[{**item,"depends_on":incoming.get(item["node_id"],[]),"derived_status":"planned","task_id":None,"human_review_status":"not_started"} for item in selected.get("nodes") or []]
        current=proposal["plan_id"]; options=f'<option value="{html.escape(str(current))}" selected>Generated proposal — awaiting human approval</option>'
        mode="proposal / read-only"; graph_label="Generated proposal"
    else: raise ValueError("Goal has no reviewable plan proposal")
    project=html.escape(str(goal["project"])); goal_id=html.escape(str(goal["goal_id"])); node_cards={}
    for node in selected.get("nodes") or []:
        dependencies=", ".join(str(item) for item in node.get("depends_on") or []) or "root"
        provenance=node.get("reuse_provenance") or {}; snapshot=(provenance.get("accepted_snapshot") or {}).get("snapshot_commit") or "-"
        state=str(node.get("derived_status") or "unmaterialized")
        artifact_relation=f'incoming {len(node.get("incoming_artifact_handoffs") or [])} · outgoing {len(node.get("outgoing_artifact_handoffs") or [])}'
        support=node.get("support_delegations") or []
        validation=", ".join(node.get("validation_expectations") or []) or "none"
        mutation="mutation" if requires_workspace_mutation(node.get("required_capabilities") or []) else "read-only"
        task_id=node.get("task_id"); task=(f'<a href="/tasks/{project}/{html.escape(str(task_id))}"><code>{html.escape(str(task_id))}</code></a>' if task_id else "not materialized")
        node_cards[node["node_id"]]=f'<article class="node" data-state="{html.escape(state)}"><h3>{html.escape(str(node["node_key"]))}: {html.escape(str(node["title"]))}</h3><p><strong>Execution status:</strong> {html.escape(state)} · <strong>Authority:</strong> {html.escape(mutation)}</p><p><strong>Review status:</strong> {html.escape(str(node.get("human_review_status") or "not_started"))}</p><p><strong>Dependencies:</strong> {html.escape(dependencies)}</p><p><strong>Agent / implementer:</strong> {html.escape(str(node.get("implementer") or node.get("requested_agent") or "auto"))} · <strong>Reviewer:</strong> {html.escape(str(node.get("reviewer") or "human-authoritative / unassigned"))}</p><p><strong>Priority:</strong> {html.escape(str(node.get("priority",50)))} · <strong>Validation expectations:</strong> {html.escape(validation)}</p><p><strong>Migration:</strong> {html.escape(str(node.get("migration_action") or "original"))} — {html.escape(str(node.get("migration_reason") or "-"))}</p><p><strong>Blocked reason:</strong> {html.escape(str(node.get("blocked_reason") or "-"))}</p><details><summary>Node detail</summary><p>{html.escape(str(node.get("description") or ""))}</p><p><strong>Linked V1 task:</strong> {task}</p><p><strong>Requirements:</strong> required {html.escape(", ".join(node.get("required_capabilities") or []) or "none")}; preferred {html.escape(", ".join(node.get("preferred_capabilities") or []) or "none")}</p><p><strong>Routing/implementer:</strong> requested {html.escape(str(node.get("requested_agent") or "auto"))}</p><p><strong>Accepted snapshot:</strong> <code>{html.escape(snapshot)}</code></p><p><strong>Reuse provenance:</strong> {html.escape(str(provenance.get("reused_from_plan_version") or "not reused"))}</p><p><strong>Artifact relationships (information, not DAG edges):</strong> {html.escape(artifact_relation)}</p><p><strong>Support tasks (not DAG nodes/dependencies):</strong> {len(support)}</p></details></article>'
    epic_sections=[]; assigned=set()
    for epic in sorted(selected.get("epics") or [],key=lambda item:(item.get("display_order",0),str(item.get("epic_key")))):
        members=[item for item in selected.get("nodes") or [] if item.get("epic_id")==epic.get("epic_id")]
        assigned.update(item["node_id"] for item in members)
        epic_sections.append(f'<section class="epic"><h2>Epic: {html.escape(str(epic.get("title") or epic.get("epic_key")))}</h2><p>{html.escape(str(epic.get("description") or ""))}</p><div class="dag">{"".join(node_cards[item["node_id"]] for item in members)}</div></section>')
    unassigned=[value for key,value in node_cards.items() if key not in assigned]
    if unassigned:epic_sections.append(f'<section class="epic"><h2>{"Legacy plan" if int(selected.get("schema_version") or 1)==1 else "Unassigned"}</h2><div class="dag">{"".join(unassigned)}</div></section>')
    comparisons="".join(f'<li><a href="/goals/{project}/{goal_id}/comparisons/{html.escape(str(item["comparison_id"]))}">{html.escape(str(item["comparison_id"]))}</a> — impact {html.escape(str(item.get("impact") or "none"))}</li>' for item in details.get("comparisons") or []) or "<li>No comparisons</li>"
    selected_plan_id=selected.get("source_plan_id") or selected.get("plan_id")
    critic_records=selected.get("critic_results")
    if critic_records is None:
        critic_records=[item for item in details.get("critic_results") or [] if item.get("plan_id")==selected_plan_id]
    critic=selected.get("critic") or (critic_records[-1] if critic_records else details.get("critic")) or {"status":"not_run","findings":[]}
    finding_cards=[]
    for finding in critic.get("findings") or []:
        affected_tasks=", ".join(finding.get("affected_task_keys") or []) or "none"
        affected_epics=", ".join(finding.get("affected_epic_keys") or []) or "none"
        finding_cards.append(
            f'<article class="card"><h3>{html.escape(str(finding.get("title") or "Finding"))}</h3>'
            f'<p><strong>{html.escape(str(finding.get("severity") or "info"))}</strong> · '
            f'{html.escape(str(finding.get("category") or "risk"))}</p>'
            f'<p>{html.escape(str(finding.get("description") or ""))}</p>'
            f'<p><strong>Affected tasks:</strong> {html.escape(affected_tasks)} · '
            f'<strong>Epics:</strong> {html.escape(affected_epics)}</p>'
            f'<p><strong>Recommendation:</strong> {html.escape(str(finding.get("recommendation") or ""))}</p></article>'
        )
    critic_stale=bool(critic.get("stale"))
    finding_html="".join(finding_cards) or '<div class="card">No findings recorded.</div>'
    critic_panel=(
        f'<h2>Plan Review / Critic Findings</h2><p class="readonly">Advisory evidence only. '
        f'Status: {html.escape(str(critic.get("status") or "not_run"))} · '
        f'Provider: {html.escape(str(critic.get("provider_identity") or "not configured"))} / '
        f'{html.escape(str(critic.get("provider_version") or "-"))} · '
        f'Timestamp: {html.escape(str(critic.get("created_at") or "-"))} · '
        f'Risk: {html.escape(str(critic.get("overall_risk") or "unknown"))} · '
        f'Evidence: {"stale / historical" if critic_stale else "current"}.</p>'
        f'<p><strong>Input fingerprint:</strong> <code>{html.escape(str(critic.get("input_fingerprint") or "-"))}</code></p>'
        f'<p>{html.escape(str(critic.get("summary") or "No critic evidence is available."))}</p>'
        f'<section class="dag">{finding_html}</section>'
    )
    historical_records=[
        item for item in details.get("critic_results") or []
        if item.get("stale") and item.get("critic_id")!=critic.get("critic_id")
    ]
    historical_items=[]
    for record in historical_records:
        titles=", ".join(
            str(item.get("title") or "Finding")
            for item in record.get("findings") or []
        ) or "No findings"
        historical_items.append(
            f'<li><strong>{html.escape(str(record.get("provider_identity") or "unknown"))}</strong> / '
            f'{html.escape(str(record.get("provider_version") or "-"))} · '
            f'{html.escape(str(record.get("created_at") or "-"))} · '
            f'{html.escape(str(record.get("status") or "unknown"))} · '
            f'<code>{html.escape(str(record.get("input_fingerprint") or "-"))}</code><br>'
            f'{html.escape(str(record.get("summary") or "No summary"))}<br>'
            f'<strong>Findings:</strong> {html.escape(titles)}</li>'
        )
    historical_panel=(
        f'<details><summary>Historical critic evidence ({len(historical_items)})</summary>'
        f'<ul>{"".join(historical_items)}</ul></details>'
        if historical_items else ""
    )
    warnings=", ".join(selected.get("quality_warnings") or []) or "none"; confidence=selected.get("confidence")
    checkpoint=_plan_checkpoint(details,selected,mode,critic)
    checkpoint_panel=(
        '<section class="card checkpoint"><h2>Current checkpoint</h2>'
        f'<p><strong>State summary:</strong> {html.escape(checkpoint["summary"])}</p>'
        f'<p><strong>Decision required:</strong> {html.escape(checkpoint["decision"])}</p>'
        f'<p><strong>Exact next action:</strong> {html.escape(checkpoint["action"])}</p>'
        f'<p><strong>After that:</strong> {html.escape(checkpoint["after"])}</p></section>'
    )
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Plan evolution</title><style>body{{font-family:system-ui;max-width:1100px;margin:2rem auto;padding:0 1rem;background:#0b1020;color:#eef2ff}}a{{color:#7dd3fc}}select{{padding:.6rem;width:100%;margin:.5rem 0 1rem}}.legend,.dag{{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:1rem}}.node,.card,.epic{{border:1px solid #64748b;border-radius:.7rem;padding:1rem;background:#172033}}.epic{{margin:1rem 0}}.node:before{{content:"DAG NODE • " attr(data-state);font-weight:700}}code{{word-break:break-all}}.readonly{{border-left:5px solid #fbbf24;padding:.7rem}}.checkpoint{{border-left:5px solid #38bdf8;margin:1rem 0}}</style></head><body><h1>{html.escape(str(goal["title"]))}</h1><p><strong>Objective:</strong> {html.escape(str(details.get("objective") or goal.get("description") or ""))}</p><p class="readonly">Versioned plan history. Historical versions are read-only; selecting a version never executes it. Approval and activation are separate human actions.</p><label for="version">Version selector</label><select id="version" onchange="location.href='?version_id='+encodeURIComponent(this.value)">{options}</select>{checkpoint_panel}<section class="legend"><div class="card"><strong>{graph_label}</strong><br>{html.escape(str((selected.get("execution") or {}).get("status") or selected.get("status") or "unknown"))}</div><div class="card"><strong>Project status</strong><br>{html.escape(str(details.get("derived_status") or "draft"))}</div><div class="card"><strong>Graph size</strong><br>{len(selected.get("nodes") or [])} nodes · {len(selected.get("edges") or [])} dependencies</div><div class="card"><strong>Mode</strong><br>{html.escape(mode)}</div><div class="card"><strong>Planner</strong><br>{html.escape(str(selected.get("planner") or "unknown"))} / {html.escape(str(selected.get("planner_version") or "unknown"))}</div><div class="card"><strong>Confidence / warnings</strong><br>{html.escape(str(confidence if confidence is not None else "unknown"))} / {html.escape(warnings)}</div></section>{critic_panel}{historical_panel}<h2>Dependency DAG</h2><p>Each card names its incoming dependency lineage; state is always shown as text and never by color alone.</p>{"".join(epic_sections)}<h2>Version comparisons</h2><ul>{comparisons}</ul></body></html>'''


def _plan_checkpoint(details,selected,mode,critic):
    nodes=selected.get("nodes") or []
    counts={}
    for node in nodes:
        state=str(node.get("derived_status") or "unmaterialized")
        counts[state]=counts.get(state,0)+1
    summary=", ".join(f"{key}={counts[key]}" for key in sorted(counts)) or "no materialized tasks"
    if mode.startswith("historical"):
        return {"summary":summary,"decision":"None; this version is historical and read-only.","action":"Select the current version to act.","after":"No state changes are available from this view."}
    if mode.startswith("proposal"):
        critic_current=critic.get("status")=="succeeded" and not critic.get("stale")
        if not critic_current:
            return {"summary":summary,"decision":"No plan decision yet.","action":"Run the configured read-only critic for this proposal.","after":"A human must approve, revise, or reject the current proposal."}
        return {"summary":summary,"decision":"Human plan decision required: approve, revise, or reject.","action":"Record the decision for the current proposal.","after":"If approved, activate the version separately; activation materializes tasks."}
    execution=str((selected.get("execution") or {}).get("status") or "unknown")
    if execution=="approved":
        return {"summary":summary,"decision":"Human activation decision required.","action":"Activate this approved plan version.","after":"Run scheduler reconciliation; only dependency-ready tasks will execute."}
    pending=[node for node in nodes if node.get("human_review_status") in {"pending","in_review"}]
    if pending:
        identities=", ".join(str(node.get("task_id") or node.get("node_key")) for node in pending)
        return {"summary":summary,"decision":f"Human task review required for {identities}.","action":"Accept, request rework, or reject each current snapshot-bound review.","after":"Run scheduler reconciliation to release only prerequisites with accepted current evidence."}
    ready=[node for node in nodes if node.get("derived_status")=="ready"]
    if ready:
        identities=", ".join(str(node.get("task_id") or node.get("node_key")) for node in ready)
        return {"summary":summary,"decision":"No human decision is currently required.","action":f"Run scheduler reconciliation/execution for ready task(s): {identities}.","after":"Validation and a snapshot-bound human review will be required after execution."}
    if any(node.get("derived_status")=="running" for node in nodes):
        return {"summary":summary,"decision":"No human decision while execution is active.","action":"Monitor the supervisor and wait for the bounded run to settle.","after":"Inspect validation and the current review evidence."}
    if execution=="completed" or nodes and all(node.get("derived_status")=="accepted" for node in nodes):
        return {"summary":summary,"decision":"Explicit integration/publish authorization remains required.","action":"Create and validate an integration workspace from accepted node snapshots.","after":"Run publish preflight, then issue a separate explicit publish decision; deploy is not implied."}
    blocked=[node for node in nodes if node.get("derived_status") in {"waiting","blocked","failed","rejected"}]
    if blocked:
        reasons=", ".join(
            f"{node.get('node_key')}: {node.get('blocked_reason') or ', '.join(node.get('blocking_dependency_task_keys') or []) or node.get('derived_status')}"
            for node in blocked
        )
        return {"summary":summary,"decision":"Resolve the stated evidence or failure blocker; do not bypass it.","action":reasons,"after":"Reconcile only after the blocker has a canonical resolution."}
    return {"summary":summary,"decision":"No explicit human decision is identified.","action":"Inspect canonical task, outbox, and supervisor state.","after":"Use the supported reconciliation path after evidence is consistent."}


def _comparison_page(details: dict, comparison_id: str) -> str:
    comparison=next((item for item in details.get("comparisons") or [] if item["comparison_id"]==comparison_id),None)
    if comparison is None: raise ValueError("Plan comparison not found")
    def node_list(name):
        values=comparison.get(name) or []
        return "".join(f'<li><code>{html.escape(str(item["lineage_node_id"]))}</code> {html.escape(str(item.get("node_key") or ""))} {html.escape(", ".join(item.get("changed_fields") or []))}{" — ACCEPTED WORK PROTECTED" if item.get("accepted_protected") else ""}</li>' for item in values) or "<li>None</li>"
    def edge_list(name):
        return "".join(f'<li><code>{html.escape(str(item["from_node"]))} → {html.escape(str(item["to_node"]))}</code></li>' for item in comparison.get(name) or []) or "<li>None</li>"
    capabilities="".join(f'<li><code>{html.escape(str(item["lineage_node_id"]))}</code>: required +{html.escape(", ".join(item.get("required_added") or []) or "none")} / -{html.escape(", ".join(item.get("required_removed") or []) or "none")}; preferred +{html.escape(", ".join(item.get("preferred_added") or []) or "none")} / -{html.escape(", ".join(item.get("preferred_removed") or []) or "none")}</li>' for item in comparison.get("capability_changes") or []) or "<li>None</li>"
    transition=next((item for item in details.get("transitions") or [] if item.get("comparison_id")==comparison_id),None); actions=transition.get("node_actions") if transition else []
    action_cards="".join(f'<div class="card"><strong>{html.escape(str(item["action"]).upper())}</strong><br><code>{html.escape(str(item["lineage_node_id"]))}</code><br>{html.escape(str(item["reason"]))}</div>' for item in actions) or '<div class="card">Migration decisions are finalized at human approval.</div>'
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Plan comparison</title><style>body{{font-family:system-ui;max-width:1100px;margin:2rem auto;padding:0 1rem}}.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:.8rem}}.card{{border:1px solid #64748b;border-radius:.6rem;padding:1rem}}code{{word-break:break-all}}.high{{border:3px solid #991b1b;padding:1rem}}</style></head><body><h1>Plan comparison</h1><p>From <code>{html.escape(str(comparison["from_version"]))}</code> to proposal <code>{html.escape(str(comparison["to_proposal_id"]))}</code>.</p><p class="{ "high" if comparison.get("impact")=="high" else ""}"><strong>Deterministic impact:</strong> {html.escape(str(comparison.get("impact") or "none"))}. This is advisory display only.</p><section class="cards"><div class="card">+ Added<br>{len(comparison.get("added_nodes") or [])}</div><div class="card">− Removed<br>{len(comparison.get("removed_nodes") or [])}</div><div class="card">~ Modified<br>{len(comparison.get("modified_nodes") or [])}</div><div class="card">= Unchanged/Reused candidates<br>{len(comparison.get("unchanged_nodes") or [])}</div><div class="card">↻ Rerun<br>{sum(1 for item in actions if item.get("action")=="rerun")}</div></section><h2>Added nodes</h2><ul>{node_list("added_nodes")}</ul><h2>Removed nodes</h2><ul>{node_list("removed_nodes")}</ul><h2>Modified nodes</h2><ul>{node_list("modified_nodes")}</ul><h2>Unchanged nodes</h2><ul>{node_list("unchanged_nodes")}</ul><h2>Added dependencies</h2><ul>{edge_list("added_edges")}</ul><h2>Removed dependencies</h2><ul>{edge_list("removed_edges")}</ul><h2>Capability changes</h2><ul>{capabilities}</ul><h2>Reuse / rerun decisions</h2><section class="cards">{action_cards}</section></body></html>'''


def _new_goal_row(project: str) -> str:
    escaped = html.escape(project)
    return (
        f'<tr><td>{escaped}<form method="post" action="/goals">'
        f'<input type="hidden" name="project" value="{escaped}">'
        '<input name="title" maxlength="300" placeholder="Goal title" required>'
        '<textarea name="description" maxlength="32000" '
        'placeholder="Goal description" required></textarea>'
        '<button type="submit">Create Goal</button></form></td>'
        '<td>advisory only</td><td>-</td><td>-</td><td>-</td><td>-</td>'
        '<td>not planned</td><td>-</td></tr>'
    )


def _proposal_edit_json(proposal: dict) -> str:
    keys = {
        str(item["node_id"]): str(item["node_key"])
        for item in proposal.get("nodes") or []
    }
    schema_version = int(proposal.get("schema_version") or 1)
    payload = {
        "schema_version": schema_version,
        "summary": proposal.get("summary") or "Plan",
        "confidence": float(proposal.get("confidence") or 0.0),
        "nodes": [
            {
                "node_key": item["node_key"],
                "title": item["title"],
                "description": item["description"],
                "required_capabilities": item.get("required_capabilities") or [],
                "preferred_capabilities": item.get("preferred_capabilities") or [],
                "requested_agent": item.get("requested_agent") or "auto",
            }
            for item in proposal.get("nodes") or []
        ],
        "edges": [
            {
                "from": keys.get(str(item.get("from_node")), ""),
                "to": keys.get(str(item.get("to_node")), ""),
            }
            for item in proposal.get("edges") or []
        ],
    }
    if schema_version == 2:
        epic_keys = {
            str(item["epic_id"]): str(item["epic_key"])
            for item in proposal.get("epics") or []
        }
        payload["epics"] = [
            {
                "epic_key": item["epic_key"], "title": item["title"],
                "description": item["description"],
                "display_order": item.get("display_order", 0),
                "metadata": item.get("metadata") or {},
            }
            for item in proposal.get("epics") or []
        ]
        for raw, item in zip(payload["nodes"], proposal.get("nodes") or []):
            raw.update({
                "epic_key": epic_keys.get(str(item.get("epic_id")), ""),
                "execution_kind": item.get("execution_kind") or "task",
                "validation_expectations": item.get("validation_expectations") or [],
                "priority": item.get("priority", 50),
                "metadata": item.get("metadata") or {},
            })
    return json.dumps(payload, indent=2, sort_keys=True)


def _goal_rows(details: dict, permissions, planner_names) -> str:
    goal = details["goal"]
    project = html.escape(str(goal["project"]))
    goal_id = html.escape(str(goal["goal_id"]))
    header = (
        f'<strong>{html.escape(str(goal["title"]))}</strong><br>'
        f'<code>{goal_id}</code><br>Project status: {html.escape(str(details.get("derived_status") or goal["status"]))}<br>'
        f'Objective: {html.escape(str(details.get("objective") or goal.get("description") or ""))}<br>'
        f'<a href="/goals/{project}/{goal_id}/visual">Version selector / DAG</a>'
        + (f' · <a href="/goals/{project}/{goal_id}/observability">Timeline</a>'
           if _has(permissions, Capability.OBSERVABILITY_READ) else "")
        + (f' · <a href="/remote/{project}">Remote delivery</a>'
           if _has(permissions, Capability.REMOTE_READ) else "")
    )
    rows = []
    planners = "".join(
        f'<option value="{html.escape(name)}">{html.escape(name)}</option>'
        for name in planner_names
    )
    if _has(permissions, Capability.PLAN_GENERATE):
        generate = (
            f'<form method="post" action="/goals/{project}/{goal_id}/plans">'
            f'<select name="planner_name">{planners}</select>'
            '<button type="submit">Generate Plan</button></form>'
            if planners else "No enabled planner"
        )
    else:
        generate = "read only"
    rows.append(
        f'<tr><td>{project}<br>{header}</td><td>proposal</td><td>-</td>'
        f'<td>-</td><td>-</td><td>-</td><td>advisory</td><td>{generate}</td></tr>'
    )
    decided = {item.get("plan_id") for item in details.get("decisions") or []}
    for proposal in details.get("proposals") or []:
        plan_id = html.escape(str(proposal["plan_id"]))
        actions = ""
        if (
            proposal.get("status") == "generated"
            and proposal.get("plan_id") not in decided
            and _has(permissions, Capability.PLAN_DECIDE)
        ):
            base = f"/goals/{project}/{goal_id}/plans/{plan_id}"
            editable = html.escape(_proposal_edit_json(proposal))
            actions = (
                f'<form method="post" action="{base}/approved">'
                '<input name="reason" placeholder="Decision reason">'
                '<label><input type="checkbox" name="high_impact_acknowledged" value="true"> Acknowledge highlighted accepted-node changes</label>'
                '<button type="submit" onclick="return confirm(\'Approve this plan? No task is created until activation.\')">Approve</button></form>'
                f'<form method="post" action="{base}/modified">'
                f'<textarea name="modified_output" required>{editable}</textarea>'
                '<input name="reason" placeholder="Modification reason">'
                '<label><input type="checkbox" name="high_impact_acknowledged" value="true"> Acknowledge highlighted accepted-node changes</label>'
                '<button type="submit" onclick="return confirm(\'Approve the edited DAG?\')">Modify &amp; Approve</button></form>'
                f'<form method="post" action="{base}/rejected">'
                '<input name="reason" placeholder="Rejection reason">'
                '<button type="submit">Reject</button></form>'
            )
        warnings = ", ".join(proposal.get("quality_warnings") or []) or "none"
        epic_groups = []
        for epic in sorted(proposal.get("epics") or [], key=lambda item:(item.get("display_order",0),str(item.get("epic_key")))):
            tasks = []
            for node in proposal.get("nodes") or []:
                if node.get("epic_id") != epic.get("epic_id"): continue
                required = ", ".join(node.get("required_capabilities") or []) or "none"
                preferred = ", ".join(node.get("preferred_capabilities") or []) or "none"
                validation = ", ".join(node.get("validation_expectations") or []) or "none"
                mutation = "mutation" if requires_workspace_mutation(node.get("required_capabilities") or []) else "read-only"
                dependencies = [
                    next((candidate.get("node_key") for candidate in proposal.get("nodes") or [] if candidate.get("node_id")==edge.get("from_node")),edge.get("from_node"))
                    for edge in proposal.get("edges") or [] if edge.get("to_node")==node.get("node_id")
                ]
                tasks.append(
                    f'<li><strong>{html.escape(str(node.get("title") or node.get("node_key")))}</strong> '
                    f'[{html.escape(mutation)}] · depends on: {html.escape(", ".join(str(value) for value in dependencies) or "none")} · '
                    f'required: {html.escape(required)} · preferred: {html.escape(preferred)} · '
                    f'validation: {html.escape(validation)} · agent: {html.escape(str(node.get("requested_agent") or "auto"))} · '
                    f'priority: {html.escape(str(node.get("priority",50)))}</li>'
                )
            epic_groups.append(f'<li><strong>Epic: {html.escape(str(epic.get("title") or epic.get("epic_key")))}</strong><ul>{"".join(tasks) or "<li>No tasks</li>"}</ul></li>')
        proposal_detail = (
            f'<details open><summary>{html.escape(str(proposal.get("summary") or "Plan proposal"))}</summary>'
            f'<p>Schema v{int(proposal.get("schema_version") or 1)} · warnings: {html.escape(warnings)}</p>'
            f'<ul>{"".join(epic_groups)}</ul></details>'
        )
        regenerate = ""
        if _has(permissions, Capability.PLAN_GENERATE):
            regenerate = (
                f'<form method="post" action="/goals/{project}/{goal_id}/plans">'
                f'<input type="hidden" name="planner_name" value="{html.escape(str(proposal.get("planner") or ""))}">'
                '<button type="submit">Regenerate</button></form>'
            )
        rows.append(
            f'<tr><td>{project}<br>{header}</td><td><code>{plan_id}</code><br>'
            f'{html.escape(str(proposal.get("planner") or "-"))} · '
            f'{float(proposal.get("confidence") or 0.0) * 100:.0f}%</td>'
            f'<td>{len(proposal.get("nodes") or [])} nodes<br>{proposal_detail}</td>'
            f'<td>{len(proposal.get("edges") or [])} edges</td><td>-</td><td>-</td>'
            f'<td>{html.escape(str(proposal.get("status") or "-"))}</td>'
            f'<td class="actions">{actions}{regenerate or "" or "-"}</td></tr>'
        )
    for version in details.get("versions") or []:
        execution = version.get("execution") or {}
        activate = ""
        if (
            execution.get("status") == "approved"
            and _has(permissions, Capability.PLAN_EXECUTE)
        ):
            activate = (
                f'<form method="post" action="/goals/{project}/{goal_id}/versions/'
                f'{html.escape(str(version["version_id"]))}/activate">'
                '<button type="submit" onclick="return confirm(\'Activate this approved DAG and materialize its tasks?\')">Activate</button></form>'
            )
        cancel = ""
        if (
            execution.get("status") in {"approved", "active", "blocked"}
            and _has(permissions, Capability.PLAN_EXECUTE)
        ):
            cancel = (
                f'<form method="post" action="/goals/{project}/{goal_id}/versions/'
                f'{html.escape(str(version["version_id"]))}/cancel">'
                '<button type="submit" onclick="return confirm(\'Cancel this plan? Running nodes must settle first.\')">Cancel Plan</button></form>'
            )
        integrate = ""
        if (
            execution.get("status") == "completed"
            and _has(permissions, Capability.PLAN_PUBLISH_PROPOSE)
        ):
            integrate = (
                f'<form method="post" action="/goals/{project}/{goal_id}/versions/'
                f'{html.escape(str(version["version_id"]))}/integrations">'
                '<input name="target_branch" placeholder="Target branch (optional)">'
                '<button type="submit">Create Plan Integration</button></form>'
            )
        replan = ""
        if (
            execution.get("status") in {"approved", "active", "blocked", "completed", "cancelled"}
            and _has(permissions, Capability.PLAN_DECIDE)
        ):
            replan = (
                f'<form method="post" action="/goals/{project}/{goal_id}/versions/'
                f'{html.escape(str(version["version_id"]))}/replans">'
                '<input name="reason" maxlength="2000" placeholder="Why is a new plan version needed?" required>'
                '<button type="submit">Re-plan</button></form>'
            )
        for node in version.get("nodes") or []:
            dependencies = ", ".join(
                str(item) for item in node.get("depends_on") or []
            ) or "root"
            capabilities = ", ".join(
                node.get("required_capabilities") or []
            ) or "code.modify (default)"
            task_id = node.get("task_id")
            task_link = (
                f'<a href="/tasks/{project}/{html.escape(str(task_id))}"><code>{html.escape(str(task_id))}</code></a>'
                if task_id else "-"
            )
            validation = ", ".join(node.get("validation_expectations") or []) or "none"
            mutation = "mutation" if requires_workspace_mutation(node.get("required_capabilities") or []) else "read-only"
            rows.append(
                f'<tr><td>{project}<br>{header}</td><td>v{int(version["version"])} '
                f'<code>{html.escape(str(version["version_id"]))}</code></td>'
                f'<td>{html.escape(str(node["node_key"]))}<br>'
                f'{html.escape(str(node["title"]))}</td>'
                f'<td>{html.escape(dependencies)}</td><td>{html.escape(capabilities)}<br>'
                f'validation: {html.escape(validation)} · {html.escape(mutation)} · '
                f'agent: {html.escape(str(node.get("requested_agent") or "auto"))} · priority: {html.escape(str(node.get("priority",50)))}</td>'
                f'<td>{task_link}</td>'
                f'<td>{html.escape(str(node.get("derived_status") or "-"))}</td>'
                f'<td>{activate}{cancel}{integrate}{replan}</td></tr>'
            )
            activate = ""; cancel = ""; integrate = ""; replan = ""
    for request in details.get("replan_requests") or []:
        request_id=html.escape(str(request["request_id"])); actions=""
        if _has(permissions,Capability.PLAN_GENERATE):
            actions=(f'<form method="post" action="/goals/{project}/{goal_id}/replans/{request_id}/plans">'
                     f'<select name="planner_name">{planners}</select><button type="submit">Generate advisory re-plan</button></form>')
        rows.append(f'<tr><td>{project}<br>{header}</td><td>Re-plan request<br><code>{request_id}</code></td><td>-</td><td>source {html.escape(str(request["source_plan_version"]))}</td><td>-</td><td>-</td><td>operator requested<br>{html.escape(str(request["reason"]))}</td><td>{actions or "read only"}</td></tr>')
    for comparison in details.get("comparisons") or []:
        cid=html.escape(str(comparison["comparison_id"])); summary=(f'+{len(comparison.get("added_nodes") or [])} -{len(comparison.get("removed_nodes") or [])} ~{len(comparison.get("modified_nodes") or [])} ={len(comparison.get("unchanged_nodes") or [])}')
        rows.append(f'<tr><td>{project}<br>{header}</td><td>Plan comparison<br><code>{cid}</code></td><td>{html.escape(summary)}</td><td>+{len(comparison.get("added_edges") or [])} / -{len(comparison.get("removed_edges") or [])} edges</td><td>{len(comparison.get("capability_changes") or [])} capability changes</td><td>-</td><td>impact: {html.escape(str(comparison.get("impact") or "none"))}</td><td><a href="/goals/{project}/{goal_id}/comparisons/{cid}">Compare v1 ↔ proposal/v2</a></td></tr>')
    for integration in details.get("integrations") or []:
        integration_id = html.escape(str(integration["integration_id"]))
        summary = integration.get("diff_summary") or {}
        contributions = "; ".join(
            f"{item.get('node_id')}: {len(item.get('changed_files') or [])} files"
            for item in integration.get("node_snapshots") or []
        )
        actions = ""
        if (
            integration.get("status") in {"composed", "validation_failed", "ready"}
            and _has(permissions, Capability.PLAN_PUBLISH_PREFLIGHT)
        ):
            actions += (
                f'<form method="post" action="/goals/{project}/{goal_id}/integrations/'
                f'{integration_id}/validate"><button type="submit">Run/Re-run Plan Validation</button></form>'
            )
        if (
            integration.get("status") == "ready"
            and _has(permissions, Capability.PLAN_PUBLISH_PROPOSE)
        ):
            actions += (
                f'<form method="post" action="/goals/{project}/{goal_id}/integrations/'
                f'{integration_id}/publishes"><button type="submit">Create Plan Publish Proposal</button></form>'
            )
        conflicts = ", ".join(
            (integration.get("integration_workspace") or {}).get("conflicts") or []
        )
        rows.append(
            f'<tr><td>{project}<br>{header}</td><td>Plan Integration<br><code>{integration_id}</code></td>'
            f'<td>{html.escape(str(integration.get("integration_commit") or "-"))}</td>'
            f'<td>{html.escape(contributions or "-")}</td>'
            f'<td>{len(summary.get("changed_files") or [])} files · +{int(summary.get("insertions") or 0)} -{int(summary.get("deletions") or 0)}</td>'
            f'<td>{html.escape(str(integration.get("validation_id") or "-"))}</td>'
            f'<td>{html.escape(str(integration.get("status") or "-"))}<br>{html.escape(conflicts)}</td>'
            f'<td>{actions or "-"}</td></tr>'
        )
    for publish in details.get("plan_publishes") or []:
        publish_id = html.escape(str(publish["publish_id"]))
        actions = ""
        if (
            publish.get("status") in {"proposed", "ready", "conflicted", "failed"}
            and _has(permissions, Capability.PLAN_PUBLISH_PREFLIGHT)
        ):
            actions += (
                f'<form method="post" action="/goals/{project}/{goal_id}/plan-publishes/'
                f'{publish_id}/preflight"><button type="submit">Preflight</button></form>'
            )
        if (
            publish.get("status") == "ready"
            and _has(permissions, Capability.PLAN_PUBLISH_EXECUTE)
        ):
            actions += (
                f'<form method="post" action="/goals/{project}/{goal_id}/plan-publishes/'
                f'{publish_id}/publish"><button type="submit" '
                'onclick="return confirm(\'Publish this validated DAG to the target branch?\')">Publish Plan</button></form>'
            )
        rows.append(
            f'<tr><td>{project}<br>{header}</td><td>Plan Publish<br><code>{publish_id}</code></td>'
            f'<td>{html.escape(str(publish.get("source_commit") or "-"))}</td>'
            f'<td>target {html.escape(str(publish.get("target_branch") or "-"))}</td>'
            f'<td>expected {html.escape(str(publish.get("expected_target_head") or "-"))}</td>'
            f'<td>merge {html.escape(str(publish.get("merge_commit") or "-"))}</td>'
            f'<td>{html.escape(str(publish.get("status") or "-"))}<br>{html.escape(str(publish.get("failure_reason") or ""))}</td>'
            f'<td>{actions or "-"}</td></tr>'
        )
    if details.get("issues"):
        rows.append(
            f'<tr><td>{project}<br>{header}</td><td>Corrupt plan issue</td><td colspan="5">'
            f'{html.escape("; ".join(str(item)[:300] for item in details["issues"]))}</td><td>Preserved; no automatic repair</td></tr>'
        )
    return "".join(rows)


def _task_row(task, permissions=None):
    project = html.escape(task["project"])
    task_id = html.escape(task["id"])
    status = html.escape(task["status"])
    validation = task.get("validation") or {}
    review = task.get("review") or {}
    workspace = task.get("workspace") or {}
    publish = task.get("publish") or {}
    routing = task.get("routing") or {}
    resolution = task.get("requirement_resolution") or {}
    validation_checks = ", ".join(
        f"{item.get('name', '?')}={item.get('status', '?')}"
        for item in validation.get("checks") or []
    ) or "no checks ran"
    product_files = workspace.get("changed_files") or []
    product_summary = (
        f"{len(product_files)} product files · "
        f"+{int(workspace.get('insertions') or 0)} "
        f"-{int(workspace.get('deletions') or 0)}"
    )
    advisory_reviews = task.get("advisory_reviews") or []
    fresh_advisory = next(
        (
            item for item in reversed(advisory_reviews)
            if item.get("fresh") and item.get("status") == "generated"
        ),
        None,
    )
    advisory_link = (
        '<input type="hidden" name="advisory_suggestion_id" value="'
        + html.escape(str(fresh_advisory.get("suggestion_id")))
        + '">' if fresh_advisory else ""
    )
    preflight = publish.get("preflight_result") or {}
    conflicts = preflight.get("conflicted_files") or []
    publish_summary = (
        f"{len(preflight.get('changed_files') or [])} files · "
        f"+{int(preflight.get('insertions') or 0)} "
        f"-{int(preflight.get('deletions') or 0)}"
    )
    actions = []
    if (
        task["status"] == TaskStatus.RUNNING.value
        and _has(permissions, Capability.TASK_CANCEL)
    ):
        actions.append("cancel")
    elif (
        task["status"] == TaskStatus.FAILED.value
        and _has(permissions, Capability.TASK_RETRY)
    ):
        actions.append("retry")
    elif task["status"] == TaskStatus.BLOCKED.value:
        if _has(permissions, Capability.TASK_RETRY):
            actions.append("retry")
        if _has(permissions, Capability.TASK_RESUME):
            actions.append("resume")
    elif (
        task["status"] == TaskStatus.CANCELLED.value
        and _has(permissions, Capability.TASK_RESUME)
    ):
        actions.append("resume")
    buttons = "".join(
        f'<form method="post" action="/tasks/{project}/{task_id}/{action}">'
        f'{_BROWSER_FORM_FIELD}'
        f'<button type="submit">{html.escape(action.title())}</button></form>'
        for action in actions
    )
    if _has(permissions, Capability.ARTIFACT_READ):
        buttons += (
            f'<a href="/tasks/{project}/{task_id}/artifacts">Artifacts '
            f'({int(task.get("artifact_count") or 0)} / incoming '
            f'{int(task.get("incoming_artifact_count") or 0)})</a>'
        )
    if _has(permissions, Capability.DELEGATION_READ):
        buttons += (
            f' <a href="/tasks/{project}/{task_id}/delegations">Delegations '
            f'({int(task.get("delegation_proposal_count") or 0)} / active '
            f'{int(task.get("active_specialist_count") or 0)})</a>'
        )
    if _has(permissions, Capability.OBSERVABILITY_READ):
        buttons += (
            f' <a href="/tasks/{project}/{task_id}/observability">'
            'Timeline / Decision Trace / Usage</a>'
        )
    if review.get("status") == "pending":
        if (
            not workspace.get("snapshot_commit")
            and _has(permissions, Capability.VALIDATION_RUN)
        ):
            buttons += (
                f'<form method="post" action="/workspaces/{project}/'
                f'{html.escape(str(workspace.get("workspace_id") or ""))}/revalidate">'
                f'{_BROWSER_FORM_FIELD}'
                '<button type="submit">Revalidate</button></form>'
            )
        if (
            validation.get("status") in {"passed", "not_required"}
            and not workspace.get("snapshot_commit")
            and _has(permissions, Capability.WORKSPACE_SNAPSHOT)
        ):
            buttons += (
                f'<form method="post" action="/workspaces/{project}/'
                f'{html.escape(str(workspace.get("workspace_id") or ""))}/snapshot">'
                f'{_BROWSER_FORM_FIELD}'
                '<button type="submit">Snapshot</button></form>'
            )
        if (
            validation.get("status") in {"passed", "not_required"}
            and workspace.get("snapshot_commit")
            and _has(permissions, Capability.REVIEW_DECIDE)
        ):
            buttons += (
                f'<form method="post" action="/tasks/{project}/{task_id}/accept">'
                f'{_BROWSER_FORM_FIELD}{advisory_link}'
                # Optional: no `required`, never prefilled from the advisory summary.
                '<input name="reason" maxlength="2000" placeholder="Reason (optional)">'
                '<button type="submit">Accept</button></form>'
            )
        decisions = (
            ("rework", Capability.REVIEW_REWORK),
            ("reject", Capability.REVIEW_REJECT),
        )
        for action, capability in decisions:
            if not _has(permissions, capability):
                continue
            buttons += (
                f'<form method="post" action="/tasks/{project}/{task_id}/{action}">'
                f'{_BROWSER_FORM_FIELD}{advisory_link}'
                '<input name="reason" maxlength="2000" required placeholder="Reason" '
                f'value="{html.escape(str((fresh_advisory or {}).get("summary") or ""))}">'
                f'<button type="submit">{action.title()}</button></form>'
            )
    publish_na = (
        not publish
        and task.get("publish_status") == PUBLISH_NOT_APPLICABLE_READ_ONLY
    )
    if (
        review.get("status") == "accepted"
        # A cancelled proposal is terminal; the service accepts a new one.
        and (not publish or publish.get("status") == "cancelled")
        and not publish_na
        and _has(permissions, Capability.PUBLISH_PROPOSE)
    ):
        buttons += (
            f'<form method="post" action="/tasks/{project}/{task_id}/publishes">'
            f'{_BROWSER_FORM_FIELD}'
            '<input name="target_branch" maxlength="200" '
            'placeholder="Default target branch">'
            '<button type="submit">Create Publish Proposal</button></form>'
        )
    publish_status = publish.get("status")
    publish_id = html.escape(str(publish.get("publish_id") or ""))
    if publish_status in {
        "proposed", "conflicted", "validation_failed", "failed"
    } and _has(permissions, Capability.PUBLISH_PREFLIGHT):
        buttons += (
            f'<form method="post" action="/publishes/{project}/{task_id}/'
            f'{publish_id}/preflight">{_BROWSER_FORM_FIELD}'
            '<button type="submit">Run/Re-run Preflight</button></form>'
        )
    if (
        publish_status == "ready"
        and _has(permissions, Capability.PUBLISH_EXECUTE)
    ):
        buttons += (
            f'<form method="post" action="/publishes/{project}/{task_id}/'
            f'{publish_id}/authorize" '
            'onsubmit="return confirm(\'Authorize publishing this exact snapshot?\')">'
            f'{_BROWSER_FORM_FIELD}'
            '<button type="submit">Authorize</button></form>'
        )
    if (
        publish_status in {"ready", "authorized"}
        and _has(permissions, Capability.PUBLISH_EXECUTE)
    ):
        buttons += (
            f'<form method="post" action="/publishes/{project}/{task_id}/'
            f'{publish_id}/publish" '
            'onsubmit="return confirm(\'Publish this exact snapshot to the target branch?\')">'
            f'{_BROWSER_FORM_FIELD}'
            '<button type="submit">Publish</button></form>'
        )
    if publish_status in PUBLISH_CANCELLABLE_STATUSES and _has(
        permissions, Capability.PUBLISH_CANCEL
    ):
        buttons += (
            f'<form method="post" action="/publishes/{project}/{task_id}/'
            f'{publish_id}/cancel" '
            'onsubmit="return confirm(\'Cancel this publish proposal?\')">'
            f'{_BROWSER_FORM_FIELD}'
            '<button type="submit">Cancel Publish</button></form>'
        )
    if publish_na:
        publish_cell = (
            f"<td>{html.escape(str(review.get('status') or 'not reviewed'))} · "
            "publish not applicable (read-only task, nothing to publish)</td>"
        )
    else:
        publish_cell = (
            f"<td>{html.escape(str(review.get('status') or 'not reviewed'))} · publish "
            f"{html.escape(str(publish.get('status') or 'not proposed'))}"
            f"<br><code>{html.escape(str(publish.get('target_branch') or '-'))}</code> "
            f"expected <code>{html.escape(str(publish.get('expected_target_head') or '-')[:12])}</code> "
            f"merge <code>{html.escape(str(publish.get('merge_commit') or '-')[:12])}</code>"
            f"<br>integration validation "
            f"<code>{html.escape(str(publish.get('integration_validation_id') or '-'))}</code>"
            f"<br>{html.escape(publish_summary)}"
            f"<br>{html.escape(', '.join(str(item) for item in conflicts)[:500])} "
            f"{html.escape(str(publish.get('failure_reason') or ''))}"
            f"{_publish_stages(publish) if publish else ''}</td>"
        )
    return (
        f'<tr id="task-{task_id}"><td><a href="/tasks/{project}/{task_id}"><code>{task_id}</code></a>'
        f'<br><a href="/tasks/{project}/{task_id}/live">Live view</a></td>'
        f"<td>{project}</td><td>{status}</td>"
        f"<td>{html.escape(str(task.get('selected_agent') or '-'))}<br>"
        f"<small>{html.escape(str(routing.get('mode') or task.get('routing_mode') or '-'))}: "
        f"{html.escape(str(routing.get('reason') or '-'))}<br>"
        f"req {html.escape(str(resolution.get('resolution_id') or '-'))}: "
        f"{html.escape(', '.join(resolution.get('required_capabilities') or []))}</small></td>"
        f"<td>{html.escape(str(task.get('current_agent') or '-'))}</td>"
        f"<td>{int(task.get('attempt_count') or 0)} / {int(task.get('retry_count') or 0)}</td>"
        f"<td>{html.escape(str(validation.get('status') or '-'))}<br>"
        f"<small>{html.escape(str(validation.get('summary') or '-'))}<br>"
        f"{html.escape(validation_checks)}</small></td>"
        f"{publish_cell}"
        f"<td><code>{html.escape(str(workspace.get('snapshot_commit') or '-')[:12])}</code>"
        f"<br><small>{html.escape(product_summary)}<br>"
        f"{html.escape(', '.join(str(item) for item in product_files) or '-')}<br>"
        "generated runtime artifacts excluded</small></td>"
        f"<td>{html.escape(str(task.get('active_pid') or '-'))}</td>"
        f"<td>{html.escape(str(task.get('last_heartbeat') or '-'))}</td>"
        f"<td>{html.escape(str(task.get('updated_at') or '-'))}</td>"
        f"<td>{html.escape(str(task.get('last_error') or '-')[:160])}</td>"
        f'<td class="actions">{buttons}</td></tr>'
    )


_LIVE_LOG_TAIL = 200
_LIVE_EVENT_LIMIT = 20
_LIVE_REFRESH_SECONDS = 5
# Non-terminal task states: the page reloads itself while the run can change.
_LIVE_ACTIVE_STATUSES = frozenset({
    TaskStatus.QUEUED.value, TaskStatus.RUNNING.value,
    TaskStatus.CANCEL_REQUESTED.value, TaskStatus.RETRY_WAIT.value,
})


def _recent_task_events(coordination, principal, project, task_id):
    """Return the newest timeline page and trace via the canonical observability API."""
    first = coordination.get_task_observability(
        project, task_id, principal=principal, limit=1
    )
    total = int((first.get("timeline") or {}).get("total") or 0)
    offset = max(0, total - _LIVE_EVENT_LIMIT)
    details = coordination.get_task_observability(
        project, task_id, principal=principal,
        cursor=f"offset:{offset}" if offset else None,
        limit=_LIVE_EVENT_LIMIT,
    )
    return details


def _task_payload(details) -> dict:
    """Task dict for display: result/error text redacted in full (#70, #75).

    The stored task and workspace records stay raw; display bounds are applied afterwards.
    """
    payload = redact_task_fields(details.to_dict())
    workspace = payload.get("workspace")
    if isinstance(workspace, Mapping):
        payload["workspace"] = redact_workspace_fields(workspace)
    workspaces = payload.get("workspaces")
    if isinstance(workspaces, list):
        payload["workspaces"] = [
            redact_workspace_fields(item) if isinstance(item, Mapping) else item
            for item in workspaces
        ]
    return payload


def _live_value(value, limit=200):
    return html.escape(str(value if value not in (None, "") else "-")[:limit])


# Read-only task report (#68): bounded in Python str length after redaction.
READ_ONLY_REPORT_WEB_LIMIT = 20_000


def _read_only_report_view(report: ReadOnlyReport) -> dict:
    text = report.text[:READ_ONLY_REPORT_WEB_LIMIT]
    return {
        "attempt": report.attempt,
        "text": text,
        "truncated": len(text) < len(report.text),
        "shown_chars": len(text),
        "total_chars": len(report.text),
    }


def _read_only_report_section(view: Optional[dict]) -> str:
    if view is None:
        return ""
    text = view["text"]
    if view["truncated"]:
        text += f"\n… [truncated: {view['shown_chars']}/{view['total_chars']} chars shown]"
    return (
        '<section id="live-report"><h2>Read-only report</h2>'
        f"<p>Redacted; attempt {int(view['attempt'])}; {int(view['shown_chars'])} "
        f"of {int(view['total_chars'])} chars.</p>"
        f"<pre>{html.escape(text)}</pre></section>"
    )


def _task_live_page(
    task: dict, logs: dict, events, *, report: Optional[dict] = None
) -> str:
    project = html.escape(str(task.get("project") or ""))
    task_id = html.escape(str(task.get("id") or ""))
    status = str(task.get("status") or "")
    active = status in _LIVE_ACTIVE_STATUSES
    validation = task.get("validation") or {}
    review = task.get("review") or {}
    workspace = task.get("workspace") or {}
    publish = task.get("publish") or {}
    trace = (events or {}).get("trace") or {}
    run_rows = "".join(
        f"<tr><th>{label}</th><td>{value}</td></tr>"
        for label, value in (
            ("Status", f"<strong>{_live_value(status)}</strong>"),
            ("Selected agent", _live_value(task.get("selected_agent"))),
            ("Active agent", _live_value(task.get("current_agent"))),
            ("Attempt / retries", f"{int(task.get('attempt_count') or 0)} / {int(task.get('retry_count') or 0)}"),
            ("Run", f"<code>{_live_value(trace.get('run_id'))}</code>"),
            ("PID", _live_value(task.get("active_pid"))),
            ("Heartbeat", _live_value(task.get("last_heartbeat"))),
            ("Updated", _live_value(task.get("updated_at"))),
            ("Last error", _live_value(task.get("last_error"), 300)),
        )
    )
    checks = ", ".join(
        f"{item.get('name', '?')}={item.get('status', '?')}"
        for item in validation.get("checks") or []
    ) or "no checks ran"
    changed = workspace.get("changed_files") or []
    outcome_rows = "".join(
        f"<tr><th>{label}</th><td>{value}</td></tr>"
        for label, value in (
            ("Validation", f"{_live_value(validation.get('status'))}<br><small>{_live_value(validation.get('summary'), 300)} · {html.escape(checks[:500])}</small>"),
            ("Review", f"{_live_value(review.get('status') or 'not reviewed')}<br><small>{_live_value(review.get('reason'), 300)}</small>"),
            ("Snapshot", f"<code>{_live_value(workspace.get('snapshot_commit'))}</code><br><small>{len(changed)} files · +{int(workspace.get('insertions') or 0)} -{int(workspace.get('deletions') or 0)} · {html.escape(', '.join(str(item) for item in changed)[:500] or '-')}</small>"),
            (
                "Publish",
                _publish_stages(publish)
                if publish
                else (
                    "not applicable (read-only task, nothing to publish)"
                    if task.get("publish_status") == PUBLISH_NOT_APPLICABLE_READ_ONLY
                    else "not proposed"
                ),
            ),
        )
    )
    if events is None:
        events_html = "<p>Not authorized to read execution events.</p>"
    else:
        events_html = _timeline_table(events.get("timeline") or {})
    log_text = str(logs.get("content") or "")
    refresh = (
        f'<meta http-equiv="refresh" content="{_LIVE_REFRESH_SECONDS}">' if active else ""
    )
    refresh_note = (
        f"Auto-refreshing every {_LIVE_REFRESH_SECONDS}s while the task is {html.escape(status)}."
        if active else "Task is not active; auto-refresh is off."
    )
    links = (
        f'<a href="/#task-{task_id}">Dashboard row</a> · '
        f'<a href="/tasks/{project}/{task_id}/observability">Timeline / Decision Trace / Usage</a> · '
        f'<a href="/tasks/{project}/{task_id}">JSON</a>'
    )
    if workspace.get("workspace_id"):
        links += (
            f' · <a href="/workspaces/{project}/'
            f'{html.escape(str(workspace["workspace_id"]))}/diff">Diff</a>'
        )
    body = (
        f'<p id="live-status" data-status="{html.escape(status)}" data-active="{str(active).lower()}">'
        f"{refresh_note}</p><p>{links}</p>"
        f'<section id="live-run"><h2>Run</h2><table>{run_rows}</table></section>'
        f'<section id="live-outcome"><h2>Validation / Review / Snapshot</h2><table>{outcome_rows}</table></section>'
        f'<section id="live-events"><h2>Recent execution events</h2>{events_html}</section>'
        f"{_read_only_report_section(report)}"
        f'<section id="live-logs"><h2>Logs</h2><p>Redacted; last {int(logs.get("returned_lines") or 0)} '
        f'of {int(logs.get("total_lines") or 0)} lines across {int(logs.get("attempts_count") or 0)} attempts.</p>'
        f"<pre>{html.escape(log_text)}</pre></section>"
    )
    page = _observability_shell(f"Live task {task.get('id') or ''}", body)
    return page.replace("<head>", f"<head>{refresh}", 1)


def _observability_shell(title: str, body: str) -> str:
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>{html.escape(title)}</title><style>body{{font-family:system-ui;max-width:1300px;margin:2rem auto;padding:0 1rem}}.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:1rem}}.card,section{{border:1px solid #94a3b8;border-radius:.6rem;padding:1rem;margin:1rem 0}}table{{width:100%;border-collapse:collapse}}th,td{{border-bottom:1px solid #cbd5e1;padding:.55rem;text-align:left;vertical-align:top}}code,pre{{word-break:break-all}}pre{{white-space:pre-wrap;max-height:32rem;overflow:auto;background:#f8fafc;padding:1rem}}.unknown{{font-style:italic}}form{{margin:.2rem}}</style></head><body><p><a href="/">Control Center</a> · <a href="/operations">Operations</a></p><h1>{html.escape(title)}</h1>{body}</body></html>'''


def _timeline_table(page: dict) -> str:
    rows = "".join(
        f'<tr><td>{html.escape(str(item.get("timestamp") or "unknown"))}</td>'
        f'<td>{html.escape(str(item.get("kind") or "unknown"))}</td>'
        f'<td>{html.escape(str(item.get("title") or ""))}<br><code>{html.escape(str(item.get("subject") or ""))}</code></td>'
        f'<td>{html.escape(str(item.get("actor") or "system/unknown"))}</td>'
        f'<td>{html.escape(str(item.get("status") or "unknown"))}</td>'
        f'<td>{html.escape(str(item.get("reason") or "-"))}</td>'
        f'<td><code>{html.escape(str(item.get("record_reference") or "unresolved"))}</code></td></tr>'
        for item in page.get("items") or []
    ) or '<tr><td colspan="7">No timeline records</td></tr>'
    next_link = ""
    if page.get("next_cursor"):
        next_link = f'<p>More records available; cursor <code>{html.escape(str(page["next_cursor"]))}</code>.</p>'
    return f'<table><thead><tr><th>Timestamp</th><th>Kind</th><th>Event / subject</th><th>Actor</th><th>Status</th><th>Reason</th><th>Durable reference</th></tr></thead><tbody>{rows}</tbody></table>{next_link}<p>Showing up to {int(page.get("limit") or 0)} of {int(page.get("total") or 0)} records.</p>'


def _usage_summary_html(summary: dict) -> str:
    def known(name):
        value = summary.get(name)
        return '<span class="unknown">unknown</span>' if value is None else html.escape(str(value))
    return (
        f'<p>Operations: {int(summary.get("count") or 0)} · success {int(summary.get("success") or 0)} · '
        f'failure {int(summary.get("failure") or 0)} · duration {known("duration_ms")} ms · '
        f'input tokens {known("known_input_tokens")} · output tokens {known("known_output_tokens")} · '
        f'estimated cost {known("known_estimated_cost")} {html.escape(str(summary.get("currency") or ""))}</p>'
    )


def _task_observability_page(project, task_id, details, can_export):
    trace = details.get("trace") or {}
    decision = details.get("decision_trace") or {}
    blocker = details.get("blocker")
    blocker_html = '<p>No normalized blocker.</p>' if not blocker else (
        f'<p><strong>{html.escape(str(blocker.get("title")))}</strong>: '
        f'{html.escape(str(blocker.get("reason")))}</p>'
    )
    attempts = int((decision.get("task") or {}).get("attempt") or trace.get("attempt") or 0)
    exports = ""
    if can_export and attempts:
        exports = "".join(
            f'<li>Attempt {attempt}: <a href="/tasks/{html.escape(project)}/{html.escape(task_id)}/attempts/{attempt}/replay.json">Export Replay JSON</a> · <a href="/tasks/{html.escape(project)}/{html.escape(task_id)}/attempts/{attempt}/replay.md">Export Replay Markdown</a></li>'
            for attempt in range(1, attempts + 1)
        )
    body = (
        '<p>Observability is a read-only projection. Replay exports evidence and never launches a process.</p>'
        f'<section><h2>Trace correlation</h2><pre>{html.escape(json.dumps(trace, indent=2, sort_keys=True))}</pre></section>'
        f'<section><h2>Why is this task blocked?</h2>{blocker_html}</section>'
        f'<section><h2>Timeline</h2>{_timeline_table(details.get("timeline") or {})}</section>'
        f'<section><h2>Usage</h2>{_usage_summary_html(details.get("usage_summary") or {})}<pre>{html.escape(json.dumps(details.get("usage_records") or [], indent=2, sort_keys=True))}</pre></section>'
        f'<section><h2>Decision Trace</h2><p>Why-agent and why-reviewer explanations are copied from durable routing decisions.</p><pre>{html.escape(json.dumps(decision, indent=2, sort_keys=True, ensure_ascii=False))}</pre></section>'
        f'<section><h2>Replay bundles</h2><ul>{exports or "<li>Export not authorized or no execution attempt exists.</li>"}</ul></section>'
    )
    return _observability_shell(f"Task observability: {task_id}", body)


def _goal_observability_page(project, goal_id, details):
    changes = details.get("plan_change_explanation") or {}
    body = (
        '<p>Goal timeline combines durable plan, re-plan, task, integration, and publish records.</p>'
        f'<section><h2>Timeline</h2>{_timeline_table(details.get("timeline") or {})}</section>'
        f'<section><h2>Usage</h2>{_usage_summary_html(details.get("usage_summary") or {})}</section>'
        f'<section><h2>Why did this plan change?</h2><pre>{html.escape(json.dumps(changes, indent=2, sort_keys=True, ensure_ascii=False))}</pre></section>'
    )
    return _observability_shell(f"Goal observability: {goal_id}", body)


def _operations_page(details, can_export=False):
    labels = {
        "active_tasks": "Active tasks", "queued": "Queued", "blocked": "Blocked",
        "review_pending": "Review pending", "plan_blocked": "Plan blocked",
        "pending_publish": "Pending publish", "quarantine_issues": "Quarantine issues",
    }
    cards = "".join(
        f'<div class="card"><strong>{html.escape(labels[key])}</strong><p>{int((details.get("cards") or {}).get(key) or 0)}</p></div>'
        for key in labels
    )
    projects = "".join(
        f'<tr><td>{html.escape(str(item["project"]))}</td><td>{html.escape(str(item.get("workflow_profile") or "legacy"))} / v{html.escape(str(item.get("policy_version") if item.get("policy_version") is not None else "legacy"))}</td><td>{int(item.get("policy_stale_plans") or 0)} stale plan(s)</td><td>{int(item["tasks"])}</td><td>{int(item["goals"])}</td><td><a href="/projects/{html.escape(str(item["project"]))}/policy">Policy</a> · <a href="/operations/{html.escape(str(item["project"]))}/analytics">Analytics</a> · <a href="/operations/{html.escape(str(item["project"]))}/journal">Operation journal</a> · <a href="/remote/{html.escape(str(item["project"]))}">Remote delivery</a></td></tr>'
        for item in details.get("projects") or []
    ) or '<tr><td colspan="6">No visible projects</td></tr>'
    health = details.get("health") or {}
    health_rows = "".join(
        f'<tr><td>{html.escape(str(item.get("name") or "unknown"))}</td>'
        f'<td>{html.escape(str(item.get("status") or "unknown"))}</td>'
        f'<td>{html.escape(str(item.get("summary") or ""))}</td></tr>'
        for item in health.get("checks") or []
    ) or '<tr><td colspan="3">Health unavailable</td></tr>'
    export = (
        '<p><a href="/operations/support-bundle.json">Export bounded sanitized support bundle</a></p>'
        if can_export else ""
    )
    return _observability_shell(
        "Operations",
        f'<p>Local, derived, read-oriented operational state. <a href="/operations/pilot">Pilot Operations</a></p>'
        f'<div class="cards">{cards}</div><section><h2>System health: '
        f'{html.escape(str(health.get("status") or "unknown"))}</h2>'
        f'<p>Warnings: {int(health.get("warning_count") or 0)} · Operator attention: '
        f'{int(health.get("attention_count") or 0)}</p>{export}'
        f'<table><thead><tr><th>Check</th><th>Status</th><th>Summary</th></tr></thead>'
        f'<tbody>{health_rows}</tbody></table></section>'
        f'<section><h2>Projects</h2><table><thead><tr><th>Project</th>'
        f'<th>Workflow policy</th><th>Policy warnings</th><th>Tasks</th><th>Goals</th>'
        f'<th>Views</th></tr></thead><tbody>{projects}</tbody></table></section>'
    )


def _pilot_operations_page(report, maintenance, can_maintain=False):
    maintenance = maintenance or {"enabled": False, "changed_at": "not initialized", "changed_by": "-", "reason": "-"}
    health = report.get("health") or {}
    checks = "".join(
        f'<tr><td>{html.escape(str(item.get("name") or "unknown"))}</td>'
        f'<td>{html.escape(str(item.get("status") or "unknown"))}</td>'
        f'<td>{html.escape(str(item.get("summary") or ""))}</td></tr>'
        for item in health.get("checks") or []
    ) or '<tr><td colspan="3">No health evidence</td></tr>'
    warnings = "".join(f'<li>{html.escape(str(item))}</li>' for item in report.get("warnings") or []) or "<li>None</li>"
    maintenance_form = ""
    if can_maintain:
        target = not bool(maintenance.get("enabled"))
        confirmation = "enter_maintenance" if target else "exit_maintenance"
        label = "Enter maintenance" if target else "Exit maintenance"
        maintenance_form = (
            '<form method="post" action="/operations/pilot/maintenance">'
            f'<input type="hidden" name="enabled" value="{str(target).lower()}">'
            f'<input type="hidden" name="confirm" value="{confirmation}">'
            '<label>Operator reason <input required maxlength="500" name="reason"></label>'
            f'<button type="submit">Confirm: {label}</button></form>'
        )
    backup = report.get("backup_verification")
    backup_html = (
        f'<pre>{html.escape(json.dumps(backup, indent=2, sort_keys=True))}</pre>'
        if backup else "<p>No verified backup evidence recorded.</p>"
    )
    body = (
        f'<p><strong>Readiness:</strong> {html.escape(str(report.get("status")))} · '
        f'<strong>Liveness:</strong> {html.escape(str(report.get("liveness")).lower())} · '
        f'<strong>Accept work:</strong> {html.escape(str(report.get("readiness")).lower())}</p>'
        f'<section><h2>Maintenance: {html.escape(str(maintenance.get("enabled")).lower())}</h2>'
        f'<p>{html.escape(str(maintenance.get("reason") or "-"))} — '
        f'{html.escape(str(maintenance.get("changed_by") or "-"))}</p>{maintenance_form}</section>'
        f'<section><h2>Warnings</h2><ul>{warnings}</ul></section>'
        f'<section><h2>Backup / restore evidence</h2>{backup_html}'
        '<p>Backup creation and all restore drills remain explicit CLI operations. No destructive restore action exists here.</p></section>'
        f'<section><h2>Health checks</h2><table><thead><tr><th>Check</th><th>Status</th><th>Summary</th></tr></thead><tbody>{checks}</tbody></table></section>'
        '<section><h2>Remote enablement</h2><p>Initial pilot policy is disabled-first. Configuration alone is not authority; use the documented checklist after local evidence is stable.</p></section>'
    )
    return _observability_shell("Pilot Operations", body)


def _remote_delivery_page(project, details, capabilities):
    delivery_rows = []
    for item in details.get("deliveries") or []:
        delivery_id = html.escape(str(item["delivery_id"]))
        status = str(item.get("status") or "unknown")
        actions = []
        if Capability.REMOTE_DELIVERY_PREFLIGHT.value in capabilities and status not in {"pushed", "cancelled"}:
            actions.append(f'<form method="post" action="/remote/{html.escape(project)}/deliveries/{delivery_id}/preflight"><button type="submit">Run remote preflight</button></form>')
        if Capability.REMOTE_DELIVERY_PUSH.value in capabilities and status == "ready":
            actions.append(f'<form method="post" action="/remote/{html.escape(project)}/deliveries/{delivery_id}/push"><input type="hidden" name="confirm" value="push_exact_commit"><button type="submit">Confirm: push exact commit</button></form>')
        if Capability.REMOTE_PR_PROPOSE.value in capabilities and status == "pushed":
            actions.append(f'<form method="post" action="/remote/{html.escape(project)}/deliveries/{delivery_id}/pull-requests"><button type="submit">Create PR proposal</button></form>')
        if Capability.REMOTE_DELIVERY_PROPOSE.value in capabilities and status in {"proposed","ready"}:
            actions.append(f'<form method="post" action="/remote/{html.escape(project)}/deliveries/{delivery_id}/cancel"><input required name="reason" placeholder="Cancellation reason"><button type="submit">Cancel local proposal</button></form>')
        preflight = item.get("preflight_result") or {}
        delivery_rows.append(
            f'<tr><td><code>{delivery_id}</code><br>{html.escape(str(item.get("subject_type")))}</td>'
            f'<td>{html.escape(str(item.get("remote_name")))}<br><small>{html.escape(str(item.get("remote_url") or "unavailable"))}</small></td>'
            f'<td><code>{html.escape(str(item.get("remote_branch")))}</code><br>→ <code>{html.escape(str(item.get("target_branch")))}</code></td>'
            f'<td><code>{html.escape(str(item.get("source_commit")))}</code></td>'
            f'<td>{html.escape(status)}<br>{html.escape(str(item.get("failure_reason") or "-"))}</td>'
            f'<td>branch: <code>{html.escape(str(item.get("expected_remote_branch_head") or "missing"))}</code><br>target: <code>{html.escape(str(item.get("expected_remote_target_head") or "unknown"))}</code><br>divergence: {html.escape(str(preflight.get("divergence") or "unknown"))}</td>'
            f'<td>{html.escape(str(item.get("authorized_by") or "-"))}<br>{html.escape(str(item.get("pushed_at") or "-"))}</td>'
            f'<td>{"".join(actions) or "Read-only"}</td></tr>'
        )
    pr_rows = []
    for item in details.get("pull_requests") or []:
        pr_id = html.escape(str(item["pr_record_id"]))
        status = str(item.get("status") or "unknown")
        actions = []
        if Capability.REMOTE_PR_PROPOSE.value in capabilities and status not in {"created", "cancelled"}:
            actions.append(f'<form method="post" action="/remote/{html.escape(project)}/pull-requests/{pr_id}/preflight"><label>Title <input name="title" value="{html.escape(str(item.get("title") or ""))}"></label><label>Body <textarea name="body">{html.escape(str(item.get("body_summary") or ""))}</textarea></label><button type="submit">Remote PR preflight</button></form>')
        if Capability.REMOTE_PR_CREATE.value in capabilities and status == "ready":
            actions.append(f'<form method="post" action="/remote/{html.escape(project)}/pull-requests/{pr_id}/create"><input type="hidden" name="confirm" value="create_pull_request"><button type="submit">Confirm: create PR</button></form>')
        if Capability.REMOTE_PR_READ.value in capabilities and status == "created":
            actions.append(f'<form method="post" action="/remote/{html.escape(project)}/pull-requests/{pr_id}/refresh"><button type="submit">Refresh remote status</button></form>')
        if Capability.REMOTE_PR_PROPOSE.value in capabilities and status in {"proposed","ready"}:
            actions.append(f'<form method="post" action="/remote/{html.escape(project)}/pull-requests/{pr_id}/cancel"><input required name="reason" placeholder="Cancellation reason"><button type="submit">Cancel local proposal</button></form>')
        url = item.get("remote_pr_url")
        link = f'<a rel="noopener noreferrer" href="{html.escape(str(url))}">PR #{int(item["remote_pr_number"])}</a>' if url and item.get("remote_pr_number") is not None else "-"
        pr_rows.append(
            f'<tr><td><code>{pr_id}</code><br>{html.escape(str(item.get("provider")))}</td>'
            f'<td>{html.escape(str(item.get("title")))}</td>'
            f'<td><code>{html.escape(str(item.get("source_branch")))}</code> → <code>{html.escape(str(item.get("target_branch")))}</code></td>'
            f'<td>{html.escape(status)} / remote {html.escape(str(item.get("remote_state") or "unknown"))}<br>checks {html.escape(str(item.get("checks_state") or "unknown"))}</td>'
            f'<td>{link}</td><td>{"".join(actions) or "Read-only"}</td></tr>'
        )
    proposal = ""
    if Capability.REMOTE_DELIVERY_PROPOSE.value in capabilities:
        proposal = f'''<section><h2>Create Remote Delivery Proposal</h2><p>Only an already-published task or plan is eligible. This form does not push.</p><form method="post" action="/remote/{html.escape(project)}/deliveries"><label>Subject type <select name="subject_type"><option value="task_publish">task_publish</option><option value="plan_publish">plan_publish</option></select></label><label>Source publish ID <input required name="source_publish_id"></label><label>Allowlisted remote <input name="remote_name" placeholder="configured default"></label><label>Dedicated branch override <input name="remote_branch" placeholder="virtuoso/task/..."></label><label>PR target override <input name="target_branch"></label><button type="submit">Create proposal only</button></form></section>'''
    reconcile = ""
    if Capability.REMOTE_DELIVERY_PREFLIGHT.value in capabilities:
        reconcile = f'<section><h2>Crash reconciliation</h2><p>Forward-only: inspect exact remote branch/PR identity; never push, create, merge, or edit a remote object.</p><form method="post" action="/remote/{html.escape(project)}/reconcile"><input type="hidden" name="confirm" value="reconcile_forward_only"><button type="submit">Confirm: reconcile exact remote state</button></form></section>'
    uncertainty_rows="".join(f'<tr><td><code>{html.escape(str(item.get("issue",{}).get("issue_id") or "unknown"))}</code></td><td>{html.escape(str(item.get("issue",{}).get("record_type") or "unknown"))}</td><td><pre>{html.escape(json.dumps(item.get("journal_intent"),sort_keys=True))}</pre></td><td><pre>{html.escape(json.dumps(item.get("last_normalized_provider_response"),sort_keys=True))}</pre></td></tr>' for item in details.get("uncertainty") or []) or '<tr><td colspan="4">No remote uncertainty records</td></tr>'
    cancellations="".join(f'<tr><td>{html.escape(str(item.get("subject_type")))}</td><td><code>{html.escape(str(item.get("subject_id")))}</code></td><td>{html.escape(str(item.get("principal")))}</td><td>{html.escape(str(item.get("reason")))}</td><td>{html.escape(str(item.get("created_at")))}</td></tr>' for item in details.get("cancellations") or []) or '<tr><td colspan="5">No local cancellation records</td></tr>'
    body = (
        f'<p><strong>Remote mutation feature:</strong> {"enabled" if details.get("enabled") else "disabled"}. <strong>GitHub PR feature:</strong> {"enabled" if details.get("github_pr_enabled") else "disabled"}. Local publish never triggers either.</p>'
        + proposal + reconcile
        + '<section><h2>Remote Deliveries</h2><table><thead><tr><th>Delivery/source</th><th>Remote</th><th>Branch/target</th><th>Exact commit</th><th>Status</th><th>Preflight/freshness</th><th>Authorization</th><th>Explicit actions</th></tr></thead><tbody>'
        + ("".join(delivery_rows) or '<tr><td colspan="8">No remote delivery proposals</td></tr>')
        + '</tbody></table></section><section><h2>Pull Requests</h2><p>Virtuoso can propose, create, and observe. It has no merge, approval, auto-merge, branch deletion, or CI mutation action.</p><table><thead><tr><th>Record</th><th>Title</th><th>Refs</th><th>State</th><th>Safe external link</th><th>Explicit actions</th></tr></thead><tbody>'
        + ("".join(pr_rows) or '<tr><td colspan="6">No PR records</td></tr>')
        + f'</tbody></table></section><section><h2>Remote uncertainty</h2><p>Read-only correlation of issue, exact journal intent, local record, and normalized provider evidence.</p><table><thead><tr><th>Issue</th><th>Type</th><th>Journal</th><th>Provider evidence</th></tr></thead><tbody>{uncertainty_rows}</tbody></table></section><section><h2>Local cancellations</h2><p>Cancellation never deletes or closes a remote branch or PR.</p><table><thead><tr><th>Kind</th><th>Subject</th><th>Principal</th><th>Reason</th><th>Time</th></tr></thead><tbody>{cancellations}</tbody></table></section>'
    )
    return _observability_shell(f"Remote Delivery — {project}", body)


def _project_policy_page(project,details,capabilities):
    effective=details["effective"];rules=effective["rules"];sources=effective.get("sources") or {};classifications=details.get("field_classification") or {}
    rows=[]
    for category in sorted(rules):
        for name,value in sorted(rules[category].items()):
            path=f"{category}.{name}";rows.append(f'<tr><td><code>{html.escape(path)}</code></td><td>{html.escape(json.dumps(value,sort_keys=True))}</td><td>{html.escape(str(sources.get(path,"unknown")))}</td><td>{html.escape(str(classifications.get(path,"unknown")))}</td></tr>')
    history=[]
    for item in details.get("history") or []:
        actions=f'<a href="/projects/{html.escape(project)}/policy/{html.escape(str(item["policy_id"]))}/diff">Diff</a>'
        if item.get("status")=="draft" and Capability.POLICY_ACTIVATE.value in capabilities:
            actions+=f'<form method="post" action="/projects/{html.escape(project)}/policy/{html.escape(str(item["policy_id"]))}/activate"><input type="hidden" name="confirm" value="activate_policy_version"><button type="submit">Confirm activation</button></form>'
        history.append(f'<tr><td>v{int(item["version"])}</td><td>{html.escape(str(item["profile"]))}</td><td>{html.escape(str(item["status"]))}</td><td><code>{html.escape(str(item["fingerprint"]))}</code></td><td>{actions}</td></tr>')
    form=""
    if Capability.POLICY_PROPOSE.value in capabilities:
        form=f'''<section><h2>Create immutable draft</h2><p>A draft has no runtime effect. Unknown or hard-invariant overrides fail closed.</p><form method="post" action="/projects/{html.escape(project)}/policy/drafts"><label>Profile <select name="profile"><option>prototype</option><option selected>standard</option><option>strict</option></select></label><label>Typed overrides JSON <textarea name="overrides_json">{{}}</textarea></label><button type="submit">Create draft only</button></form></section>'''
    comparison=html.escape(json.dumps(details.get("profile_comparison") or {},sort_keys=True,indent=2))
    history_html="".join(history) or '<tr><td colspan="5">No explicit policy versions; legacy-safe behavior is effective.</td></tr>'
    issues="".join(f'<li><code>{html.escape(str(item.get("record_type")))}</code>: {html.escape(str(item.get("error")))}</li>' for item in details.get("issues") or []) or '<li>None</li>'
    body=f'<p><strong>Workflow profile:</strong> {html.escape(str(effective["profile"]))} · <strong>Version:</strong> {html.escape(str(effective["version"]))} · <strong>Legacy-compatible:</strong> {html.escape(str(effective.get("legacy",False)).lower())}</p><p><code>{html.escape(str(effective["fingerprint"]))}</code></p>{form}<section><h2>Effective policy and source</h2><table><thead><tr><th>Rule</th><th>Effective value</th><th>Source</th><th>Classification</th></tr></thead><tbody>{"".join(rows)}</tbody></table></section><section><h2>Policy history</h2><table><thead><tr><th>Version</th><th>Profile</th><th>Status</th><th>Fingerprint</th><th>Action</th></tr></thead><tbody>{history_html}</tbody></table></section><section><h2>Policy record issues</h2><ul>{issues}</ul></section><section><h2>Profile comparison</h2><p>Exact built-in values; profiles do not grant authorization.</p><pre>{comparison}</pre></section>'
    return _observability_shell(f"Project Policy — {project}",body)


def _project_policy_diff_page(project,policy_id,items):
    rows="".join(
        f'<tr><td><code>{html.escape(str(item.rule))}</code></td><td><pre>{html.escape(json.dumps(item.old,sort_keys=True))}</pre></td><td><pre>{html.escape(json.dumps(item.new,sort_keys=True))}</pre></td><td>{html.escape(str(item.source))}</td><td>{html.escape(item.impact.value)}</td></tr>'
        for item in items
    ) or '<tr><td colspan="5">No effective rule changes</td></tr>'
    body=f'<p>Deterministic preview only. Viewing a diff does not activate policy.</p><p><a href="/projects/{html.escape(project)}/policy">Back to project policy</a></p><table><thead><tr><th>Rule</th><th>Old</th><th>New</th><th>Source</th><th>Impact</th></tr></thead><tbody>{rows}</tbody></table>'
    return _observability_shell(f"Policy Diff — {project} / {policy_id}",body)


def _analytics_page(project, details):
    agents = "".join(
        f'<tr><td>{html.escape(str(item.get("agent")))}</td><td>{int(item.get("count") or 0)}</td><td>{int(item.get("success") or 0)}</td><td>{int(item.get("failure") or 0)}</td><td>{html.escape(str(item.get("avg_duration_ms") if item.get("avg_duration_ms") is not None else "unknown"))}</td><td>{html.escape(str(item.get("known_input_tokens") if item.get("known_input_tokens") is not None else "unknown"))} / {html.escape(str(item.get("known_output_tokens") if item.get("known_output_tokens") is not None else "unknown"))}</td><td>{html.escape(str(item.get("known_estimated_cost") if item.get("known_estimated_cost") is not None else "unknown"))}</td></tr>'
        for item in details.get("agents") or []
    ) or '<tr><td colspan="7">No execution usage</td></tr>'
    reviewers = "".join(
        f'<tr><td>{html.escape(str(item.get("reviewer")))}</td><td>{int(item.get("reviews") or 0)}</td><td>{html.escape(json.dumps(item.get("verdict_distribution") or {}, sort_keys=True))}</td><td>{html.escape(json.dumps(item.get("human_outcomes_afterward") or {}, sort_keys=True))}</td></tr>'
        for item in details.get("reviewers") or []
    ) or '<tr><td colspan="4">No advisory review records</td></tr>'
    body = f'<p>{html.escape(str(details.get("accuracy_note") or ""))}</p><section><h2>Agent usage (not a leaderboard)</h2><table><thead><tr><th>Agent</th><th>Executions</th><th>Success</th><th>Fail</th><th>Avg ms</th><th>Known input/output tokens</th><th>Known estimated cost</th></tr></thead><tbody>{agents}</tbody></table></section><section><h2>Reviewer outcome correlation (not a quality score)</h2><table><thead><tr><th>Reviewer</th><th>Reviews</th><th>Verdicts</th><th>Human outcomes afterward</th></tr></thead><tbody>{reviewers}</tbody></table><pre>{html.escape(json.dumps(details.get("human_override_correlations") or {}, indent=2, sort_keys=True))}</pre></section><section><h2>Delegation analytics</h2><pre>{html.escape(json.dumps(details.get("delegations") or {}, indent=2, sort_keys=True))}</pre></section><section><h2>Failure counts</h2><pre>{html.escape(json.dumps(details.get("failures") or {}, indent=2, sort_keys=True))}</pre></section>'
    return _observability_shell(f"Operational analytics: {project}", body)


def _journal_page(project, details, can_retry):
    rows = []
    for item in details.get("operations") or []:
        issue_id = item.get("quarantine_issue_id")
        action = "read only"
        if can_retry and issue_id:
            action = f'<form method="post" action="/operations/{html.escape(project)}/journal/{html.escape(str(item["operation_id"]))}/retry"><input type="hidden" name="issue_id" value="{html.escape(str(issue_id))}"><button type="submit">Retry exact forward reconciliation</button></form>'
        rows.append(f'<tr><td><code>{html.escape(str(item["operation_id"]))}</code></td><td>{html.escape(str(item["operation_type"]))}</td><td><code>{html.escape(str(item["subject_id"]))}</code></td><td>{html.escape(str(item.get("derived_status") or item.get("status")))}</td><td>{html.escape(str(item.get("started_at") or "unknown"))}</td><td>{html.escape(str(item.get("committed_at") or "unknown"))}</td><td>{action}</td></tr>')
    body = "".join(rows) or '<tr><td colspan="7">No journal operations</td></tr>'
    return _observability_shell(f"Filesystem operation journal: {project}", f'<p>Retry is authorized, forward-only, and available only for an exact quarantined operation after external repair. Source records are never edited here.</p><table><thead><tr><th>Operation</th><th>Type</th><th>Subject</th><th>Status</th><th>Started</th><th>Committed</th><th>Action</th></tr></thead><tbody>{body}</tbody></table>')


def _artifact_page(project, task_id, details, targets, permissions):
    escaped_project = html.escape(str(project))
    escaped_task = html.escape(str(task_id))
    target_options = "".join(
        f'<option value="{html.escape(str(item["id"]))}">'
        f'{html.escape(str(item["id"]))} — {html.escape(str(item["status"]))}</option>'
        for item in targets
    )
    rows = []
    for artifact in details.get("artifacts") or []:
        artifact_id = html.escape(str(artifact["artifact_id"]))
        actions = "read only"
        if not artifact.get("decision") and _has(permissions, Capability.ARTIFACT_ACCEPT):
            base = f"/tasks/{escaped_project}/{escaped_task}/artifacts/{artifact_id}"
            actions = (
                f'<form method="post" action="{base}/accepted">'
                '<input name="reason" maxlength="2000" placeholder="Acceptance reason">'
                '<button type="submit">Accept</button></form>'
                f'<form method="post" action="{base}/rejected">'
                '<input name="reason" maxlength="2000" placeholder="Rejection reason">'
                '<button type="submit">Reject</button></form>'
            )
        if (
            (artifact.get("decision") or {}).get("decision") == "accepted"
            and artifact.get("fresh")
            and target_options
            and _has(permissions, Capability.ARTIFACT_HANDOFF)
        ):
            actions += (
                f'<form method="post" action="/tasks/{escaped_project}/{escaped_task}/artifacts/{artifact_id}/handoffs">'
                f'<select name="target_task_id" required>{target_options}</select>'
                '<button type="submit">Attach to Task…</button></form>'
            )
        rows.append(
            f'<tr><td><a href="/tasks/{escaped_project}/{escaped_task}/artifacts/{artifact_id}"><code>{artifact_id}</code></a></td>'
            f'<td>{html.escape(str(artifact["artifact_type"]))}</td>'
            f'<td>{html.escape(str(artifact["title"]))}<br>{html.escape(str(artifact["summary"]))}</td>'
            f'<td><code>{html.escape(str(artifact["source_task_id"]))}</code><br>{html.escape(str(artifact["source_agent"]))}</td>'
            f'<td>{html.escape(str(artifact.get("derived_status") or "draft"))}<br>{"fresh" if artifact.get("fresh") else "STALE"}</td>'
            f'<td><code>{html.escape(str(artifact["content_fingerprint"]))}</code></td><td>{actions}</td></tr>'
        )
    incoming = "".join(
        f'<li><code>{html.escape(str(item["handoff_id"]))}</code>: artifact '
        f'<code>{html.escape(str(item["artifact_id"]))}</code> from '
        f'<code>{html.escape(str(item["source_task_id"]))}</code>, target version '
        f'<code>{html.escape(str(item.get("target_plan_version") or "standalone"))}</code> · '
        f'{html.escape(str(item.get("derived_status") or "active"))}</li>'
        for item in details.get("incoming_handoffs") or []
    ) or "<li>None</li>"
    outgoing = "".join(
        f'<li><code>{html.escape(str(item["handoff_id"]))}</code>: artifact '
        f'<code>{html.escape(str(item["artifact_id"]))}</code> to task '
        f'<code>{html.escape(str(item["target_task_id"]))}</code> · '
        f'{html.escape(str(item.get("derived_status") or "active"))}</li>'
        for item in details.get("outgoing_handoffs") or []
    ) or "<li>None</li>"
    contexts = "".join(
        f'<li>Attempt {int(item["attempt"])} · <code>{html.escape(str(item["context_id"]))}</code> · '
        f'fingerprint <code>{html.escape(str(item["content_fingerprint"]))}</code> · '
        f'{len(item.get("dependency_snapshots") or [])} dependencies · '
        f'{len(item.get("artifact_handoffs") or [])} artifacts</li>'
        for item in details.get("execution_contexts") or []
    ) or "<li>None</li>"
    body = "".join(rows) or '<tr><td colspan="7">No artifacts</td></tr>'
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Task artifacts</title><style>body{{font-family:system-ui;max-width:1200px;margin:2rem auto;padding:0 1rem}}table{{width:100%;border-collapse:collapse}}th,td{{border-bottom:1px solid #94a3b8;padding:.6rem;text-align:left;vertical-align:top}}code{{word-break:break-all}}form{{margin:.3rem 0}}</style></head><body><h1>Typed artifacts</h1><p>Task <code>{escaped_task}</code>. Artifact data is immutable reference input; it grants no execution, review, routing, task-creation, or publish authority.</p><table><thead><tr><th>ID</th><th>Type</th><th>Title / summary</th><th>Source provenance</th><th>Status</th><th>Fingerprint</th><th>Operator controls</th></tr></thead><tbody>{body}</tbody></table><h2>Incoming artifacts</h2><ul>{incoming}</ul><h2>Outgoing artifact handoffs</h2><ul>{outgoing}</ul><h2>Execution Context</h2><p>Each attempt freezes its exact dependency and artifact inputs before process launch.</p><ul>{contexts}</ul></body></html>'''


def _artifact_detail_page(artifact):
    payload = html.escape(json.dumps(artifact.get("payload") or {}, indent=2, sort_keys=True, ensure_ascii=False))
    provenance = html.escape(json.dumps(artifact.get("provenance") or {}, indent=2, sort_keys=True, ensure_ascii=False))
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Artifact detail</title><style>body{{font-family:system-ui;max-width:900px;margin:2rem auto;padding:0 1rem}}pre{{white-space:pre-wrap;border:1px solid #94a3b8;padding:1rem}}code{{word-break:break-all}}</style></head><body><h1>{html.escape(str(artifact["title"]))}</h1><p><strong>Type:</strong> {html.escape(str(artifact["artifact_type"]))} · <strong>Status:</strong> {html.escape(str(artifact.get("derived_status") or "draft"))} · <strong>Freshness:</strong> {"fresh" if artifact.get("fresh") else "stale"}</p><p><strong>Source:</strong> task <code>{html.escape(str(artifact["source_task_id"]))}</code>, workspace <code>{html.escape(str(artifact.get("source_workspace_id") or "none"))}</code>, finalized snapshot <code>{html.escape(str(artifact.get("finalized_source_snapshot_commit") or artifact.get("source_snapshot_commit") or "none"))}</code>, agent {html.escape(str(artifact["source_agent"]))}</p><p><strong>Fingerprint:</strong> <code>{html.escape(str(artifact["content_fingerprint"]))}</code></p><h2>Summary</h2><p>{html.escape(str(artifact["summary"]))}</p><h2>Structured payload (read-only)</h2><pre>{payload}</pre><h2>Provenance</h2><pre>{provenance}</pre></body></html>'''


# Delegation JSON summary (#88 P1-2): agent-written text is redacted, then bounded.
DELEGATION_TEXT_LIMIT = 500
DELEGATION_LIST_LIMIT = 50


def _delegation_text(value) -> str:
    text = redact_task_text(str(value or "")) or ""
    return text[:DELEGATION_TEXT_LIMIT]


def _delegation_names(values) -> list:
    return [str(item)[:128] for item in list(values or [])[:DELEGATION_LIST_LIMIT]]


# Editable proposal text keeps the daemon's own delegation limits, so nothing is cut
# that the operator could send back.
_DELEGATION_LIMITS = DelegationLimits()
DELEGATION_EDITABLE_TEXT_LIMITS = (
    ("title", _DELEGATION_LIMITS.max_title_chars),
    ("description", _DELEGATION_LIMITS.max_description_chars),
    ("reason", _DELEGATION_LIMITS.max_reason_chars),
)
DELEGATION_EDITABLE_LISTS = (
    "required_capabilities", "preferred_capabilities", "preferred_roles", "expected_artifact_types",
)


def _delegation_editable_view(item) -> dict:
    """Fields the Web "Modify & Approve" form edits, redacted and bounded (#88).

    ``altered_fields`` names the text fields whose shown value differs from the
    stored proposal (redaction or the limit changed it); sending such a field
    back replaces the original with what the operator sees.
    """
    view: dict = {}
    altered = []
    for name, limit in DELEGATION_EDITABLE_TEXT_LIMITS:
        raw = str(item.get(name) or "")
        shown = (redact_task_text(raw) or "")[:limit]
        if shown != raw:
            altered.append(name)
        view[name] = shown
    for name in DELEGATION_EDITABLE_LISTS:
        view[name] = _delegation_names(item.get(name))
    view["altered_fields"] = altered
    return view


def _delegation_summary_view(details, *, can_decide: bool, can_continue: bool) -> dict:
    """Selected, bounded fields of ``get_delegations``; raw task state stays out."""
    continuations = details.get("continuations") or []
    items = []
    for item in (details.get("delegations") or [])[:DELEGATION_LIST_LIMIT]:
        specialist = item.get("specialist_task") or None
        decision = item.get("decision") or None
        artifacts = [
            {
                "artifact_id": str(artifact.get("artifact_id") or ""),
                "artifact_type": str(artifact.get("artifact_type") or ""),
                "title": _delegation_text(artifact.get("title")),
                "derived_status": str(artifact.get("derived_status") or ""),
                "fresh": bool(artifact.get("fresh")),
            }
            for artifact in ((specialist or {}).get("artifacts") or [])[:DELEGATION_LIST_LIMIT]
        ]
        items.append({
            "delegation_id": str(item.get("delegation_id") or ""),
            "derived_status": str(item.get("derived_status") or ""),
            "title": _delegation_text(item.get("title")),
            "reason": _delegation_text(item.get("reason")),
            "proposed_by_agent": str(item.get("proposed_by_agent") or ""),
            "depth": int(item.get("depth") or 0),
            "required_capabilities": _delegation_names(item.get("required_capabilities")),
            "expected_artifact_types": _delegation_names(item.get("expected_artifact_types")),
            "decision": None if not decision else {
                "decision": str(decision.get("decision") or ""),
                "principal": str(decision.get("principal") or ""),
                "reason": _delegation_text(decision.get("reason")),
                "created_at": decision.get("created_at"),
            },
            "specialist_task": None if not specialist else {
                "id": str(specialist.get("id") or ""),
                "status": str(specialist.get("status") or ""),
                "agent": str(
                    specialist.get("completed_by")
                    or specialist.get("selected_agent")
                    or specialist.get("agent")
                    or ""
                ),
                "human_review_accepted": bool(specialist.get("human_review_accepted")),
            },
            "artifacts": artifacts,
            "continuation_count": sum(
                1 for entry in continuations if entry.get("delegation_id") == item.get("delegation_id")
            ),
        })
        # Only an operator who may decide sees the full proposal text to modify it.
        if can_decide and item.get("derived_status") == "proposed":
            items[-1]["editable"] = _delegation_editable_view(item)
    return {
        "delegations": items,
        "issue_count": len(details.get("issues") or []),
        "can_decide": can_decide,
        "can_continue": can_continue,
    }


# Artifact JSON view (#88 P1-2): agent-written text is redacted, then bounded.
ARTIFACT_SUMMARY_LIMIT = 2000
ARTIFACT_ITEM_LIMIT = 1000
ARTIFACT_LIST_LIMIT = 20


def _artifact_text(value, limit: int) -> str:
    text = redact_task_text(str(value or "")) or ""
    return text[:limit]


def _artifact_payload_view(payload) -> dict:
    view = {}
    for key, value in list((payload or {}).items())[:DELEGATION_LIST_LIMIT]:
        name = str(key)[:128]
        if isinstance(value, list):
            view[name] = [_artifact_text(item, ARTIFACT_ITEM_LIMIT) for item in value[:DELEGATION_LIST_LIMIT]]
        else:
            view[name] = _artifact_text(value, ARTIFACT_ITEM_LIMIT)
    return view


REMOTE_VIEW_LIMIT = 50


def _remote_delivery_view(details, capabilities, *, publish_id=None) -> dict:
    """Selected fields of remote delivery records; preflight internals stay out.

    ``can`` says which step the daemon would accept from this principal, so a
    client offers only those. ``publish_id`` keeps one publish's records.
    """
    deliveries = [
        item for item in (details.get("deliveries") or [])
        if publish_id is None or item.get("source_publish_id") == publish_id
    ][-REMOTE_VIEW_LIMIT:]
    delivery_ids = {item.get("delivery_id") for item in deliveries}
    pull_requests = [
        item for item in (details.get("pull_requests") or [])
        if publish_id is None or item.get("delivery_id") in delivery_ids
    ][-REMOTE_VIEW_LIMIT:]
    return {
        "enabled": bool(details.get("enabled")),
        "github_pr_enabled": bool(details.get("github_pr_enabled")),
        "can": {
            "propose": Capability.REMOTE_DELIVERY_PROPOSE in capabilities,
            "preflight": Capability.REMOTE_DELIVERY_PREFLIGHT in capabilities,
            "deliver": Capability.REMOTE_DELIVERY_PUSH in capabilities,
            "pr_propose": Capability.REMOTE_PR_PROPOSE in capabilities,
            "pr_create": Capability.REMOTE_PR_CREATE in capabilities,
        },
        "deliveries": [{
            "delivery_id": str(item.get("delivery_id") or ""),
            "source_publish_id": str(item.get("source_publish_id") or ""),
            "task_id": str((item.get("source_provenance") or {}).get("task_id") or ""),
            "status": str(item.get("status") or ""),
            "remote_name": str(item.get("remote_name") or ""),
            "remote_url": _artifact_text(item.get("remote_url"), 300),
            "remote_branch": str(item.get("remote_branch") or ""),
            "target_branch": str(item.get("target_branch") or ""),
            "source_commit": str(item.get("source_commit") or ""),
            "divergence": str((item.get("preflight_result") or {}).get("divergence") or ""),
            "failure_reason": _artifact_text(item.get("failure_reason"), 300) or None,
            "created_at": str(item.get("created_at") or ""),
        } for item in deliveries],
        "pull_requests": [{
            "pr_record_id": str(item.get("pr_record_id") or ""),
            "delivery_id": str(item.get("delivery_id") or ""),
            "status": str(item.get("status") or ""),
            "title": _artifact_text(item.get("title"), DELEGATION_TEXT_LIMIT),
            "source_branch": str(item.get("source_branch") or ""),
            "target_branch": str(item.get("target_branch") or ""),
            "remote_pr_number": item.get("remote_pr_number"),
            "remote_pr_url": item.get("remote_pr_url"),
            "failure_reason": _artifact_text(item.get("failure_reason"), 300) or None,
            "created_at": str(item.get("created_at") or ""),
        } for item in pull_requests],
    }


def _target_sync_view(state) -> dict:
    """Selected fields of a ``TargetSyncState``; no paths, URLs or git output."""
    return {
        "branch": str(state.branch),
        "remote_name": str(state.remote_name),
        "local_head": state.local_head,
        "remote_head": state.remote_head,
        "relation": str(state.relation),
        "clean": bool(state.clean),
        "changed": bool(state.changed),
        "can_fast_forward": bool(state.can_fast_forward),
    }


CLEANUP_CANDIDATE_LIMIT = 200
CLEANUP_PLAN_LIMIT = 20
CLEANUP_ACTION_LIMIT = 200
CLEANUP_WARNING_LIMIT = 20
CLEANUP_TEXT_LIMIT = 300
# A plan in these states is the one ``execute_cleanup_plan`` would run.
CLEANUP_EXECUTABLE_STATUSES = frozenset({"ready", "authorized"})


def _cleanup_texts(values, limit: int) -> list:
    return [_artifact_text(item, CLEANUP_TEXT_LIMIT) for item in list(values or [])[:limit]]


def _cleanup_state_view(candidates, plans, issues, *, can_plan: bool, can_execute: bool) -> dict:
    """Selected cleanup fields; ``expected`` git state and hashes stay out.

    ``can`` says what the daemon would accept from this principal, and a plan's
    ``can_execute`` adds its own state; the daemon re-checks both on execute.
    Paths and free text are redacted and bounded.
    """
    ordered = sorted(plans, key=lambda item: str(item.created_at or ""), reverse=True)
    plan_views = []
    for plan in ordered[:CLEANUP_PLAN_LIMIT]:
        status = plan.status.value
        plan_views.append({
            "plan_id": str(plan.plan_id),
            "status": status,
            "created_at": str(plan.created_at or ""),
            "created_by": str(plan.created_by or ""),
            "authorized_by": plan.authorized_by,
            "executed_at": plan.executed_at,
            "action_count": len(plan.actions),
            "actions": [{
                "action_id": str(action.action_id),
                "action_type": action.action_type.value,
                "resource_id": str(action.resource_id),
                "task_id": str(action.task_id),
                "category": str(action.category),
                "path": _artifact_text(action.path, CLEANUP_TEXT_LIMIT),
                "branch": action.branch,
                "status": action.status.value,
                "result_reason": _artifact_text(action.result_reason, CLEANUP_TEXT_LIMIT) or None,
                "estimated_reclaim_bytes": int(action.estimated_reclaim_bytes or 0),
            } for action in plan.actions[:CLEANUP_ACTION_LIMIT]],
            "warnings": _cleanup_texts(plan.warnings, CLEANUP_WARNING_LIMIT),
            "estimated_reclaim_bytes": int(plan.estimated_reclaim_bytes or 0),
            "actual_reclaim_bytes": int(plan.actual_reclaim_bytes or 0),
            "failure_reason": _artifact_text(plan.failure_reason, CLEANUP_TEXT_LIMIT) or None,
            "can_execute": bool(can_execute) and status in CLEANUP_EXECUTABLE_STATUSES and bool(plan.actions),
        })
    return {
        "can": {"plan": bool(can_plan), "execute": bool(can_execute)},
        "candidates": [{
            "candidate_id": str(item.candidate_id),
            "action_type": item.action_type.value,
            "resource_id": str(item.resource_id),
            "task_id": str(item.task_id),
            "category": str(item.category),
            "path": _artifact_text(item.path, CLEANUP_TEXT_LIMIT),
            "branch": item.branch,
            "age_seconds": int(item.age_seconds or 0),
            "eligible": bool(item.eligible),
            "reason": _artifact_text(item.reason, CLEANUP_TEXT_LIMIT),
            "estimated_reclaim_bytes": int(item.estimated_reclaim_bytes or 0),
            "warnings": _cleanup_texts(item.warnings, CLEANUP_WARNING_LIMIT),
        } for item in list(candidates)[:CLEANUP_CANDIDATE_LIMIT]],
        "candidate_count": len(candidates),
        "plans": plan_views,
        "plan_count": len(plans),
        "issues": _cleanup_texts(issues, CLEANUP_WARNING_LIMIT),
        "issue_count": len(issues),
    }


RUNTIME_ISSUE_LIMIT = 200
RUNTIME_ISSUE_TEXT_LIMIT = 500
RUNTIME_ISSUE_PATH_LIMIT = 300


def _runtime_issue_resolvable(item: dict) -> bool:
    """Only stored runtime issues resolve here (ADR 0033): artifact quarantine
    has its own acknowledge flow and outbox rows are derived, not stored."""
    issue_id = str(item.get("issue_id") or "")
    record_type = str(item.get("record_type") or "")
    return bool(issue_id) and not issue_id.startswith("outbox:") and not record_type.startswith("artifact_")


def _runtime_issues_view(issues, *, can_resolve: bool) -> dict:
    """Selected runtime issue fields, newest first; paths and errors redacted and bounded."""
    items = [item for item in (issues or []) if isinstance(item, dict)]
    views = []
    for item in items[:RUNTIME_ISSUE_LIMIT]:
        resolved = bool(item.get("resolved_at"))
        views.append({
            "issue_id": str(item.get("issue_id") or ""),
            "project": str(item.get("project") or ""),
            "record_type": str(item.get("record_type") or ""),
            "path": _artifact_text(item.get("path"), RUNTIME_ISSUE_PATH_LIMIT),
            "error": _artifact_text(item.get("error"), RUNTIME_ISSUE_TEXT_LIMIT),
            "first_seen_at": str(item.get("first_seen_at") or ""),
            "last_seen_at": str(item.get("last_seen_at") or ""),
            "resolved": resolved,
            "resolved_at": item.get("resolved_at") or None,
            "resolved_by": item.get("resolved_by") or None,
            "resolution_reason": _artifact_text(item.get("resolution_reason"), RUNTIME_ISSUE_PATH_LIMIT) or None,
            "can_resolve": bool(can_resolve) and not resolved and _runtime_issue_resolvable(item),
        })
    return {
        "issues": views,
        "count": len(items),
        "open_count": sum(1 for item in items if not item.get("resolved_at")),
        "can_resolve": bool(can_resolve),
    }


def _artifact_list_view(details, *, can_decide: bool) -> dict:
    """Selected, bounded fields of ``get_task_artifacts``; contexts and handoffs stay out."""
    items = []
    for artifact in (details.get("artifacts") or [])[:ARTIFACT_LIST_LIMIT]:
        decision = artifact.get("decision") or None
        items.append({
            "artifact_id": str(artifact.get("artifact_id") or ""),
            "artifact_type": str(artifact.get("artifact_type") or ""),
            "title": _artifact_text(artifact.get("title"), DELEGATION_TEXT_LIMIT),
            "summary": _artifact_text(artifact.get("summary"), ARTIFACT_SUMMARY_LIMIT),
            "payload": _artifact_payload_view(
                artifact.get("payload") if isinstance(artifact.get("payload"), dict) else {}
            ),
            "derived_status": str(artifact.get("derived_status") or ""),
            "fresh": bool(artifact.get("fresh")),
            "source_agent": str(artifact.get("source_agent") or ""),
            "decision": None if not decision else {
                "decision": str(decision.get("decision") or ""),
                "principal": str(decision.get("principal") or ""),
                "reason": _artifact_text(decision.get("reason"), DELEGATION_TEXT_LIMIT),
            },
        })
    return {"artifacts": items, "can_decide": can_decide}


# Goal / plan JSON views (#88 P1-3): agent-written text is redacted, then bounded.
PLAN_OBJECTIVE_LIMIT = 2000
PLAN_GOAL_LIST_LIMIT = 100
PLAN_LIST_LIMIT = 20
PLAN_NODE_LIMIT = 100


def _plan_text(value, limit: int = DELEGATION_TEXT_LIMIT) -> str:
    text = redact_task_text(str(value or "")) or ""
    return text[:limit]


def _goal_list_view(goals, *, can_create: bool = False, planners=()) -> dict:
    """Newest goals first; the objective text stays in the per-goal summary."""
    values = [goal.to_dict() for goal in goals]
    values.sort(
        key=lambda item: (str(item.get("updated_at") or item.get("created_at") or ""), str(item.get("goal_id") or "")),
        reverse=True,
    )
    return {
        "goals": [
            {
                "goal_id": str(item.get("goal_id") or ""),
                "title": _plan_text(item.get("title")),
                "status": str(item.get("status") or ""),
                "created_at": item.get("created_at"),
                "updated_at": item.get("updated_at") or item.get("created_at"),
            }
            for item in values[:PLAN_GOAL_LIST_LIMIT]
        ],
        "truncated": len(values) > PLAN_GOAL_LIST_LIMIT,
        "can_create": can_create,
        "planners": [str(name)[:128] for name in list(planners)[:PLAN_LIST_LIMIT]],
    }


def _plan_node_view(node, key_by_id) -> dict:
    return {
        "node_key": str(node.get("node_key") or "")[:128],
        "title": _plan_text(node.get("title") or node.get("node_key")),
        "derived_status": str(node.get("derived_status") or ""),
        "task_id": str(node.get("task_id") or "") or None,
        "depends_on": [
            str(key_by_id.get(item, item))[:128]
            for item in (node.get("depends_on") or [])[:PLAN_NODE_LIMIT]
        ],
        "requested_agent": str(node.get("requested_agent") or "auto")[:128],
    }


# Linked tasks in these states make PlanService.cancel refuse (plan_has_active_nodes).
PLAN_ACTIVE_NODE_STATES = frozenset({"running", "cancel_requested", "retry_wait"})
PLAN_CANCELLABLE_STATES = frozenset({"approved", "active", "blocked"})


PLAN_PUBLISH_POLICY_RULE = "publish.plan_publish_enabled"
# States PlanPublishService accepts for each step (it still decides).
PLAN_INTEGRATION_VALIDATABLE = frozenset({"composed", "validation_failed", "ready"})
PLAN_PUBLISH_PREFLIGHTABLE = frozenset({"proposed", "ready", "conflicted", "failed"})
PLAN_PUBLISH_PUBLISHABLE = frozenset({"ready", "authorized"})


def _plan_publish_rights(coordination, principal, project) -> dict:
    """What the plan publish steps would let this principal do in ``project``."""
    if getattr(coordination, "plan_publish_service", None) is None:
        return {}
    policy = getattr(coordination, "policy_service", None)
    return {
        "propose": coordination.can(principal, Capability.PLAN_PUBLISH_PROPOSE, project),
        "preflight": coordination.can(principal, Capability.PLAN_PUBLISH_PREFLIGHT, project),
        "execute": coordination.can(principal, Capability.PLAN_PUBLISH_EXECUTE, project),
        "policy_allows": policy is None or bool(policy.explain(project, PLAN_PUBLISH_POLICY_RULE).allowed),
    }


def _short_commit(value) -> Optional[str]:
    return str(value)[:12] if value else None


def _plan_publish_view(details, rights: dict, latest_version_id: str) -> dict:
    """Integrations and plan publishes with the step each one is ready for."""
    available = bool(rights)
    policy_allows = bool(rights.get("policy_allows"))
    publishes = details.get("plan_publishes") or []
    open_publish_for = {
        str(item.get("integration_id")) for item in publishes if item.get("status") != "cancelled"
    }
    integrations = []
    for item in (details.get("integrations") or [])[-PLAN_LIST_LIMIT:]:
        status = str(item.get("status") or "")
        current = str(item.get("plan_version_id") or "") == latest_version_id
        integration_id = str(item.get("integration_id") or "")
        integrations.append({
            "integration_id": integration_id,
            "plan_version_id": str(item.get("plan_version_id") or ""),
            "status": status,
            "target_branch": str(item.get("base_target_branch") or "")[:128],
            "target_head": _short_commit(item.get("base_target_head")),
            "integration_commit": _short_commit(item.get("integration_commit")),
            "node_count": len(item.get("node_snapshots") or []),
            "created_at": item.get("created_at"),
            "failure_reason": _plan_text(item.get("failure_reason")) or None,
            "can_validate": bool(rights.get("preflight")) and current and status in PLAN_INTEGRATION_VALIDATABLE,
            "can_propose_publish": bool(rights.get("propose")) and policy_allows and current
            and status == "ready" and bool(item.get("integration_commit"))
            and integration_id not in open_publish_for,
        })
    publish_views = []
    for item in publishes[-PLAN_LIST_LIMIT:]:
        status = str(item.get("status") or "")
        current = str(item.get("plan_version_id") or "") == latest_version_id
        publish_views.append({
            "publish_id": str(item.get("publish_id") or ""),
            "integration_id": str(item.get("integration_id") or ""),
            "status": status,
            "target_branch": str(item.get("target_branch") or "")[:128],
            "source_commit": _short_commit(item.get("source_commit")),
            "merge_commit": _short_commit(item.get("merge_commit")),
            "authorized_by": str(item.get("authorized_by") or "")[:128] or None,
            "published_at": item.get("published_at"),
            "failure_reason": _plan_text(item.get("failure_reason")) or None,
            "can_preflight": bool(rights.get("preflight")) and current and status in PLAN_PUBLISH_PREFLIGHTABLE,
            "can_publish": bool(rights.get("execute")) and policy_allows and current
            and status in PLAN_PUBLISH_PUBLISHABLE and bool(item.get("preflight_fingerprint")),
        })
    return {
        "available": available,
        "policy_allows": policy_allows,
        "can_propose": bool(rights.get("propose")),
        "integrations": integrations,
        "publishes": publish_views,
    }


def _plan_summary_view(
    details, *, can_generate: bool = False, planners=(), can_execute: bool = False,
    publish_rights: Optional[dict] = None,
) -> dict:
    """Selected, bounded fields of ``get_plan_details``; raw plans and task state stay out."""
    goal = details.get("goal") or {}
    decisions = {
        str(item.get("plan_id")): str(item.get("status") or "")
        for item in details.get("decisions") or []
    }
    proposals = []
    for item in (details.get("proposals") or [])[-PLAN_LIST_LIMIT:]:
        plan_id = str(item.get("plan_id") or "")
        proposals.append({
            "plan_id": plan_id,
            "planner": str(item.get("planner") or "")[:128],
            "status": str(item.get("status") or ""),
            "decision": decisions.get(plan_id),
            "summary": _plan_text(item.get("summary")),
            "confidence": float(item.get("confidence") or 0.0),
            "created_at": item.get("created_at"),
            "node_count": len(item.get("nodes") or []),
            "edge_count": len(item.get("edges") or []),
            "warnings": [str(value)[:128] for value in (item.get("quality_warnings") or [])[:PLAN_LIST_LIMIT]],
            "failure_reason": _plan_text(item.get("failure_reason")) or None,
            "replan_request_id": item.get("replan_request_id"),
        })
    versions = []
    for item in (details.get("versions") or [])[-PLAN_LIST_LIMIT:]:
        execution = item.get("execution") or {}
        nodes = item.get("nodes") or []
        key_by_id = {node.get("node_id"): node.get("node_key") for node in nodes}
        execution_status = str(execution.get("status") or "")
        active_nodes = sum(1 for node in nodes if node.get("derived_status") in PLAN_ACTIVE_NODE_STATES)
        versions.append({
            "version_id": str(item.get("version_id") or ""),
            "version": int(item.get("version") or 0),
            "source_plan_id": str(item.get("source_plan_id") or ""),
            "decision": str(item.get("decision") or ""),
            "decided_by": str(item.get("decided_by") or "")[:128],
            "approved_at": item.get("approved_at"),
            "summary": _plan_text(item.get("summary")),
            "execution_status": execution_status,
            "failure_reason": _plan_text(execution.get("failure_reason")) or None,
            "active_node_count": active_nodes,
            "can_activate": can_execute and execution_status == "approved",
            "can_cancel": can_execute and execution_status in PLAN_CANCELLABLE_STATES and not active_nodes,
            "can_integrate": bool((publish_rights or {}).get("propose")) and execution_status == "completed",
            "policy_stale": bool(item.get("policy_stale")),
            "node_count": len(nodes),
            "nodes": [_plan_node_view(node, key_by_id) for node in nodes[:PLAN_NODE_LIMIT]],
        })
    comparisons = [
        {
            "comparison_id": str(item.get("comparison_id") or ""),
            "from_version": str(item.get("from_version") or ""),
            "to_proposal_id": str(item.get("to_proposal_id") or ""),
            "impact": str(item.get("impact") or "none"),
            "added_nodes": len(item.get("added_nodes") or []),
            "removed_nodes": len(item.get("removed_nodes") or []),
            "modified_nodes": len(item.get("modified_nodes") or []),
            "added_edges": len(item.get("added_edges") or []),
            "removed_edges": len(item.get("removed_edges") or []),
            "capability_changes": len(item.get("capability_changes") or []),
            "accepted_node_changes": len(item.get("accepted_node_changes") or []),
        }
        for item in (details.get("comparisons") or [])[-PLAN_LIST_LIMIT:]
    ]
    proposals_by_request: dict = {}
    for item in details.get("proposals") or []:
        if item.get("replan_request_id") and item.get("status") == "generated":
            proposals_by_request.setdefault(str(item["replan_request_id"]), []).append(str(item.get("plan_id") or ""))
    latest_version = max(
        (item for item in details.get("versions") or []),
        key=lambda item: int(item.get("version") or 0),
        default=None,
    )
    latest_version_id = str((latest_version or {}).get("version_id") or "")
    for version in versions:
        # PlanPublishService only integrates the newest version (plan_version_superseded).
        version["can_integrate"] = version["can_integrate"] and version["version_id"] == latest_version_id
    replans = [
        {
            "request_id": str(item.get("request_id") or ""),
            "source_is_current": bool(latest_version_id) and str(item.get("source_plan_version") or "") == latest_version_id,
            "generated_plan_ids": proposals_by_request.get(str(item.get("request_id") or ""), [])[-PLAN_LIST_LIMIT:],
            "source_plan_version": str(item.get("source_plan_version") or ""),
            "requested_by": str(item.get("requested_by") or "")[:128],
            "reason": _plan_text(item.get("reason")),
            "created_at": item.get("created_at"),
        }
        for item in (details.get("replan_requests") or [])[-PLAN_LIST_LIMIT:]
    ]
    return {
        "goal_id": str(goal.get("goal_id") or details.get("goal_id") or ""),
        "project": str(goal.get("project") or details.get("project") or ""),
        "title": _plan_text(goal.get("title") or details.get("title")),
        "objective": _plan_text(details.get("objective") or goal.get("description"), PLAN_OBJECTIVE_LIMIT),
        "status": str(details.get("derived_status") or goal.get("status") or ""),
        "revision": int(details.get("revision") or goal.get("revision") or 1),
        "proposals": proposals,
        "versions": versions,
        "comparisons": comparisons,
        "replan_requests": replans,
        "issue_count": len(details.get("issues") or []),
        "can_generate": can_generate,
        "can_execute": can_execute,
        "planners": [str(name)[:128] for name in list(planners)[:PLAN_LIST_LIMIT]],
        "plan_publish": _plan_publish_view(details, publish_rights or {}, latest_version_id),
    }


def _delegation_page(project,task_id,details,permissions):
    project=html.escape(project);task_id=html.escape(task_id);rows=[]
    for item in details.get("delegations") or []:
        did=html.escape(item["delegation_id"]);actions="read only";base=f"/tasks/{project}/{task_id}/delegations/{did}"
        if item["derived_status"]=="proposed" and _has(permissions,Capability.DELEGATION_DECIDE):
            editable=html.escape(json.dumps({k:item[k] for k in ("title","description","reason","required_capabilities","preferred_capabilities","preferred_roles","expected_artifact_types")},indent=2,sort_keys=True))
            actions=f'<form method="post" action="{base}/approved"><input name="reason" placeholder="Approval reason"><label><input type="checkbox" name="allow_parent_agent" value="true"> Explicitly allow parent agent</label><button type="submit">Approve</button></form><form method="post" action="{base}/modified"><textarea name="modified_output" required>{editable}</textarea><input name="reason" placeholder="Modification reason"><label><input type="checkbox" name="allow_parent_agent" value="true"> Explicitly allow parent agent</label><button type="submit">Modify &amp; Approve</button></form><form method="post" action="{base}/rejected"><input name="reason" required><button type="submit">Reject</button></form>'
        specialist=item.get("specialist_task") or {};accepted=[a for a in specialist.get("artifacts",[]) if (a.get("decision") or {}).get("decision")=="accepted" and a.get("fresh")]
        if specialist.get("human_review_accepted") and accepted and _has(permissions,Capability.DELEGATION_CONTINUE):
            actions+=f'<form method="post" action="{base}/continuations"><label>Accepted artifact IDs</label><input name="artifact_ids" value="{html.escape(",".join(a["artifact_id"] for a in accepted))}" required><label>Continuation instruction (optional)</label><textarea name="instruction" maxlength="4000"></textarea><label><input type="checkbox" name="carry_source_snapshot" value="1"> Carry the parent source-attempt snapshot</label><button type="submit">Continue Parent With Result</button></form>'
        rows.append(f'<tr><td><a href="{base}"><code>{did}</code></a></td><td>{html.escape(item["title"])}</td><td>{html.escape(item["reason"])}</td><td>{html.escape(item["proposed_by_agent"])}</td><td>{html.escape(", ".join(item["required_capabilities"]))}</td><td>{html.escape(", ".join(item["preferred_roles"]) or "none")}</td><td>{html.escape(", ".join(item["expected_artifact_types"]) or "none")}</td><td>{int(item["depth"])} · {html.escape(item["derived_status"])}</td><td>{html.escape(str(specialist.get("id") or "-"))}<br>{html.escape(str(specialist.get("selected_agent") or specialist.get("agent") or "-"))}<br>{html.escape(str(specialist.get("status") or "-"))}</td><td>{actions}</td></tr>')
    body="".join(rows) or '<tr><td colspan="10">No delegation proposals</td></tr>'
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Controlled delegations</title><style>body{{font-family:system-ui;max-width:1400px;margin:2rem auto}}table{{width:100%;border-collapse:collapse}}td,th{{border-bottom:1px solid #94a3b8;padding:.5rem;vertical-align:top}}textarea{{width:100%;min-height:9rem}}code{{word-break:break-all}}</style></head><body><h1>Delegation Proposals</h1><p>Agent requests are proposals only. Approval creates a support task; routing and execution remain separate.</p><table><thead><tr><th>ID</th><th>Title</th><th>Reason</th><th>Agent</th><th>Required</th><th>Roles</th><th>Expected artifacts</th><th>Depth / status</th><th>Specialist</th><th>Operator actions</th></tr></thead><tbody>{body}</tbody></table></body></html>'''


def _delegation_trace_page(item,continuations):
    specialist=item.get("specialist_task") or {};artifacts=specialist.get("artifacts") or [];trace={"goal_id":item.get("goal_id"),"plan_version_id":item.get("plan_version_id"),"plan_node_id":item.get("plan_node_id"),"parent_task_id":item["parent_task_id"],"parent_attempt":item["parent_attempt"],"source_context_id":item["source_context_id"],"source_context_fingerprint":item["source_fingerprint"],"proposal":item["delegation_id"],"decision":item.get("decision"),"approved_spec":item.get("approved_spec"),"delegated_task":item.get("link"),"specialist_agent":specialist.get("completed_by") or specialist.get("selected_agent"),"specialist_routing":specialist.get("routing_decisions") or [],"specialist_execution":specialist.get("execution_runs") or [],"specialist_review":specialist.get("human_reviews") or [],"specialist_artifacts":artifacts,"specialist_contexts":specialist.get("execution_contexts") or [],"continuations":[x for x in continuations if x["delegation_id"]==item["delegation_id"]]}
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Delegation trace</title><style>body{{font-family:system-ui;max-width:1000px;margin:2rem auto}}pre{{white-space:pre-wrap;border:1px solid #94a3b8;padding:1rem}}</style></head><body><h1>Delegation provenance chain</h1><p>Support relationships are informational and never DAG dependency edges.</p><pre>{html.escape(json.dumps(trace,indent=2,sort_keys=True,ensure_ascii=False))}</pre></body></html>'''


def _artifact_quarantine_page(issues,can_ack,can_export):
    rows=[]
    for issue in issues:
        iid=html.escape(str(issue["issue_id"]));actions=""
        if can_ack and not issue.get("acknowledged"):actions+=f'<form method="post" action="/issues/artifacts/{iid}/acknowledge"><input name="reason" placeholder="Acknowledgement note"><button type="submit">Acknowledge</button></form>'
        if can_export:actions+=f'<a href="/issues/artifacts/{iid}/export">Export</a>'
        rows.append(f'<tr><td><code>{iid}</code></td><td>{html.escape(str(issue.get("project")))}</td><td>{html.escape(str(issue.get("record_type")))}</td><td><code>{html.escape(str(issue.get("path")))}</code></td><td>{html.escape(str(issue.get("error")))}</td><td>{"acknowledged" if issue.get("acknowledged") else "open"}</td><td>{actions}</td></tr>')
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Artifact quarantine</title></head><body><h1>Artifact quarantine remediation</h1><p>Acknowledgement and export never edit the quarantined source record.</p><table><thead><tr><th>ID</th><th>Project</th><th>Type</th><th>Path</th><th>Error</th><th>Status</th><th>Actions</th></tr></thead><tbody>{"".join(rows) or '<tr><td colspan="7">No artifact quarantine issues</td></tr>'}</tbody></table></body></html>'''


def _issue_row(issue):
    return (
        f"<tr><td>{html.escape(str(issue.get('project') or '-'))}</td>"
        f"<td><code>{html.escape(str(issue.get('path') or '-'))}</code></td>"
        f"<td>{html.escape(str(issue.get('record_type') or '-'))}</td>"
        f"<td>{html.escape(str(issue.get('error') or '-')[:240])}</td>"
        f"<td>{html.escape(str(issue.get('first_seen_at') or '-'))}</td></tr>"
    )


def _workspace_row(workspace):
    changed = workspace.get("changed_files") or []
    change_summary = (
        f"{len(changed)} files · +{int(workspace.get('insertions') or 0)} "
        f"-{int(workspace.get('deletions') or 0)}"
    )
    return (
        f"<tr><td><code>{html.escape(str(workspace['workspace_id']))}</code></td>"
        f"<td><code>{html.escape(str(workspace['task_id']))}</code></td>"
        f"<td>{html.escape(str(workspace['project']))}</td>"
        f"<td>{html.escape(str(workspace['status']))} / "
        f"{html.escape(str(workspace.get('cleanup_status') or 'preserved'))}</td>"
        f"<td><code>{html.escape(str(workspace['branch']))}</code></td>"
        f"<td><code>{html.escape(str(workspace['base_revision'])[:12])}</code></td>"
        f"<td><code>{html.escape(str(workspace['path']))}</code></td>"
        f'<td>{html.escape(change_summary)} · <a href="/workspaces/'
        f'{html.escape(str(workspace["project"]))}/{html.escape(str(workspace["workspace_id"]))}/diff">diff</a></td></tr>'
    )


def _cleanup_candidate_row(candidate):
    return (
        f"<tr><td>{html.escape(str(candidate['project']))}</td>"
        f"<td><code>{html.escape(str(candidate['resource_id']))}</code><br>"
        f"{html.escape(str(candidate['action_type']))}</td>"
        f"<td>{'eligible' if candidate.get('eligible') else 'preserved'} · "
        f"{html.escape(str(candidate.get('reason') or '-'))}<br>"
        f"<code>{html.escape(str(candidate.get('branch') or '-'))}</code></td>"
        f"<td>{int(candidate.get('age_seconds') or 0)}s</td>"
        f"<td>{int(candidate.get('estimated_reclaim_bytes') or 0)} bytes</td>"
        "<td>dry-run candidate</td></tr>"
    )


def _cleanup_plan_row(plan, permissions):
    action = ""
    if (
        plan.get("status") == "ready"
        and plan.get("actions")
        and _has(permissions, Capability.CLEANUP_EXECUTE)
    ):
        summary = (
            f"Execute {len(plan['actions'])} cleanup actions reclaiming up to "
            f"{int(plan.get('estimated_reclaim_bytes') or 0)} bytes?"
        )
        action = (
            f'<form method="post" action="/cleanup/{html.escape(str(plan["project"]))}'
            f'/plans/{html.escape(str(plan["plan_id"]))}/execute" '
            f'onsubmit="return confirm(\'{html.escape(summary)}\')">'
            '<button type="submit">Execute Cleanup Plan</button></form>'
        )
    return (
        f"<tr><td>{html.escape(str(plan['project']))}</td>"
        f"<td><code>{html.escape(str(plan['plan_id']))}</code></td>"
        f"<td>{html.escape(str(plan['status']))} · {len(plan.get('actions') or [])} actions</td>"
        "<td>-</td>"
        f"<td>{int(plan.get('estimated_reclaim_bytes') or 0)} bytes</td>"
        f"<td>{action or 'preserved / no action'}</td></tr>"
    )


def _agent_row(agent):
    return (
        f"<tr><td>{html.escape(str(agent['display_name']))}<br>"
        f"<code>{html.escape(str(agent['key']))}</code></td>"
        f"<td>{'yes' if agent.get('enabled') else 'no'}</td>"
        f"<td>{'yes' if agent.get('available') else 'no'}"
        f"<br><small>{html.escape(str(agent.get('reason') or '-'))}</small></td>"
        f"<td>{html.escape(str(agent.get('version') or '-'))}</td>"
        f"<td>{html.escape(', '.join(agent.get('capabilities') or []))}</td>"
        f"<td>{int(agent.get('priority') or 0)}</td></tr>"
    )


def _reviewer_status_row(project, reviewer):
    policy = []
    if reviewer.get("preferred"):
        policy.append("preferred")
    if reviewer.get("excluded"):
        policy.append("excluded")
    return (
        f"<tr><td>{html.escape(str(project))}</td>"
        f"<td>{html.escape(str(reviewer.get('reviewer') or '-'))}</td>"
        f"<td>{html.escape(str(reviewer.get('agent_key') or '-'))}</td>"
        f"<td>{'yes' if reviewer.get('enabled') else 'no'}</td>"
        f"<td>{'yes' if reviewer.get('available') else 'no'}</td>"
        f"<td>{'yes' if reviewer.get('review_suggest') else 'no'}</td>"
        f"<td>{int(reviewer.get('priority') or 0)}</td>"
        f"<td>{html.escape(', '.join(policy) or 'neutral')}<br><code>"
        f"{html.escape(str(reviewer.get('policy_fingerprint') or 'none'))}</code></td>"
        f"<td>{html.escape(str(reviewer.get('diagnostic') or '-')[:160])}</td></tr>"
    )


def _routing_policy_row(project, policy):
    return (
        f"<tr><td>{html.escape(project)}</td>"
        f"<td>{html.escape(', '.join(policy.get('required_capabilities') or []) or '-')}</td>"
        f"<td>{html.escape(', '.join(policy.get('preferred_capabilities') or []) or '-')}</td>"
        f"<td>{html.escape(', '.join(policy.get('preferred_agents') or []) or '-')}</td>"
        f"<td>{html.escape(', '.join(policy.get('excluded_agents') or []) or '-')}</td>"
        f"<td><code>{html.escape(str(policy.get('fingerprint') or 'none'))}</code> "
        f'<a href="/routing/{html.escape(project)}/preview">preview</a></td></tr>'
    )


def _routing_policy_error_row(project, error):
    return (
        f"<tr><td>{html.escape(project)}</td><td colspan=\"4\">invalid policy: "
        f"{html.escape(error[:240])}</td><td>blocked</td></tr>"
    )


def _suggestion_rows(task, permissions, analyzer_names):
    project = html.escape(str(task["project"]))
    task_id = html.escape(str(task["id"]))
    rows = []
    suggestions = task.get("requirement_suggestions") or []
    if (
        task.get("status") == TaskStatus.QUEUED.value
        and not task.get("started_at")
        and _has(permissions, Capability.REQUIREMENTS_ANALYZE)
        and analyzer_names
    ):
        options = '<option value="auto">Auto (deterministic)</option>' + "".join(
            f'<option value="{html.escape(name)}">{html.escape(name)}</option>'
            for name in analyzer_names
        )
        rows.append(
            f"<tr><td><code>{task_id}</code></td><td colspan=\"7\">"
            "Generate a new immutable advisory suggestion</td>"
            f'<td><form method="post" action="/tasks/{project}/{task_id}/suggestions/analyze">'
            f'<select name="analyzer_name">{options}</select>'
            '<button type="submit">Analyze Requirements</button></form></td></tr>'
        )
    capability_options = "".join(
        f'<option value="{html.escape(item.value)}">{html.escape(item.value)}</option>'
        for item in AgentTaskCapability
    )
    for suggestion in suggestions:
        suggestion_id = html.escape(str(suggestion["suggestion_id"]))
        status = str(suggestion.get("status") or "generated")
        actions = ""
        if (
            status == "generated"
            and suggestion.get("fresh")
            and task.get("status") == TaskStatus.QUEUED.value
            and not task.get("started_at")
            and _has(permissions, Capability.REQUIREMENTS_DECIDE)
        ):
            base = f"/tasks/{project}/{task_id}/suggestions/{suggestion_id}"
            actions += (
                f'<a href="{base}/preview">If accepted: preview routing</a>'
                f'<form method="post" action="{base}/accepted">'
                '<button type="submit">Accept Exact</button></form>'
                f'<form method="post" action="{base}/modified">'
                '<label>Required</label><select multiple name="required_capabilities">'
                f"{capability_options}</select>"
                '<label>Preferred</label><select multiple name="preferred_capabilities">'
                f"{capability_options}</select>"
                '<input name="reason" maxlength="2000" placeholder="Modification reason">'
                '<button type="submit">Modify &amp; Accept</button></form>'
                f'<form method="post" action="{base}/rejected">'
                '<input name="reason" maxlength="2000" placeholder="Rejection reason">'
                '<button type="submit">Reject</button></form>'
            )
        decision = suggestion.get("decision") or {}
        rows.append(
            f"<tr><td><code>{task_id}</code><br><code>{suggestion_id}</code></td>"
            f"<td>{html.escape(str(suggestion.get('analyzer') or '-'))}<br>"
            f"{html.escape(str(suggestion.get('analyzer_version') or '-'))}</td>"
            f"<td>{html.escape(', '.join(suggestion.get('suggested_required_capabilities') or []) or '-')}</td>"
            f"<td>{html.escape(', '.join(suggestion.get('suggested_preferred_capabilities') or []) or '-')}</td>"
            f"<td>{html.escape(str(suggestion.get('suggested_task_kind') or '-'))}</td>"
            f"<td>{float(suggestion.get('confidence') or 0.0) * 100:.0f}%</td>"
            f"<td>{html.escape(str(suggestion.get('reason') or '-')[:2000])}"
            f"<br>{html.escape(str(suggestion.get('failure_reason') or '')[:500])}</td>"
            f"<td>{html.escape(status)} · fresh={bool(suggestion.get('fresh'))}"
            f"<br>by {html.escape(str(decision.get('decided_by') or '-'))}</td>"
            f'<td class="actions">{actions or "No action"}</td></tr>'
        )
    return "".join(rows)


def _advisory_review_rows(task, permissions, reviewer_names):
    project = html.escape(str(task["project"]))
    task_id = html.escape(str(task["id"]))
    rows = []
    review = task.get("review") or {}
    workspace = task.get("workspace") or {}
    if (
        review.get("status") == "pending"
        and workspace.get("snapshot_commit")
        and reviewer_names
        and _has(permissions, Capability.REVIEW_ADVISORY_RUN)
    ):
        options = "".join(
            f'<option value="{html.escape(name)}">{html.escape(name)}</option>'
            for name in reviewer_names
        )
        rows.append(
            f"<tr><td><code>{task_id}</code></td><td colspan=\"7\">"
            "Generate immutable advisory evidence for the exact snapshot</td>"
            f'<td><form method="post" action="/tasks/{project}/{task_id}/advisory-reviews">'
            f'<select name="reviewer_name">{options}</select>'
            '<input name="excluded_reviewers" placeholder="Optional exclusions, comma-separated">'
            '<button type="submit">Run Advisory Review</button></form></td></tr>'
        )
    for suggestion in task.get("advisory_reviews") or []:
        findings = suggestion.get("findings") or []
        finding_html = "".join(
            "<li>"
            f"<strong>{html.escape(str(item.get('severity') or '-'))} / "
            f"{html.escape(str(item.get('category') or '-'))}</strong> "
            f"<code>{html.escape(str(item.get('file') or '-'))}"
            f":{html.escape(str(item.get('line_start') or '-'))}</code><br>"
            f"{html.escape(str(item.get('title') or '-'))}: "
            f"{html.escape(str(item.get('message') or '-')[:2000])}<br>"
            f"Action: {html.escape(str(item.get('suggested_action') or '-')[:2000])}"
            "</li>"
            for item in findings
        ) or "No findings"
        rows.append(
            f"<tr><td><code>{task_id}</code><br><code>"
            f"{html.escape(str(suggestion.get('suggestion_id') or '-'))}</code></td>"
            f"<td>{html.escape(str(suggestion.get('reviewer') or '-'))}<br>"
            f"{html.escape(str(suggestion.get('reviewer_version') or '-'))}<br>"
            f"mode={html.escape(str(suggestion.get('reviewer_selection_mode') or '-'))}<br>"
            f"{html.escape(str(suggestion.get('reviewer_selection_reason') or '-')[:240])}</td>"
            f"<td>{html.escape(str(suggestion.get('verdict') or '-'))}</td>"
            f"<td>{float(suggestion.get('confidence') or 0.0) * 100:.0f}%</td>"
            f"<td>{html.escape(str(suggestion.get('summary') or '-')[:2000])}<br>"
            f"{html.escape(str(suggestion.get('failure_reason') or '')[:500])}</td>"
            f"<td><ul>{finding_html}</ul></td>"
            f"<td><code>{html.escape(str(suggestion.get('snapshot_commit') or '-')[:12])}</code></td>"
            f"<td>{html.escape(str(suggestion.get('effective_status') or '-'))}<br>"
            f"fresh={bool(suggestion.get('fresh'))}</td>"
            "<td>Human Accept / Rework / Reject remains separate</td></tr>"
        )
    return "".join(rows)


# Advisory review JSON (#88): bounds applied after redaction, newest records kept.
ADVISORY_VIEW_MAX_SUGGESTIONS = 20
ADVISORY_VIEW_MAX_FINDINGS = 20
ADVISORY_VIEW_SUMMARY_CHARS = 2000
ADVISORY_VIEW_FINDING_CHARS = 1000
ADVISORY_VIEW_NAME_CHARS = 120


def _advisory_text(value, limit: int) -> str:
    return (redact_task_text(str(value or "")) or "")[:limit]


def _advisory_review_view(task, *, can_run: bool, reviewer_names) -> dict:
    """Advisory evidence plus the run gate the Web form uses (`_advisory_review_rows`).

    The daemon still decides at run time (project policy, worktree mode,
    second-opinion rule); `blocked_reason` only explains a closed gate.
    """
    review = task.get("review") or {}
    workspace = task.get("workspace") or {}
    reviewers = [str(name)[:ADVISORY_VIEW_NAME_CHARS] for name in reviewer_names]
    if not can_run:
        blocked = "permission_denied"
    elif review.get("status") != "pending":
        blocked = "review_not_pending"
    elif not workspace.get("snapshot_commit"):
        blocked = "snapshot_required"
    elif not reviewers:
        blocked = "no_reviewers"
    else:
        blocked = None
    records = list(task.get("advisory_reviews") or [])
    suggestions = []
    for item in records[-ADVISORY_VIEW_MAX_SUGGESTIONS:]:
        findings = list(item.get("findings") or [])
        suggestions.append({
            "suggestion_id": _advisory_text(item.get("suggestion_id"), ADVISORY_VIEW_NAME_CHARS),
            "reviewer": _advisory_text(item.get("reviewer"), ADVISORY_VIEW_NAME_CHARS),
            "verdict": _advisory_text(item.get("verdict"), ADVISORY_VIEW_NAME_CHARS),
            "confidence": float(item.get("confidence") or 0.0),
            "effective_status": _advisory_text(
                item.get("effective_status"), ADVISORY_VIEW_NAME_CHARS
            ),
            "fresh": bool(item.get("fresh")),
            "snapshot_commit": str(item.get("snapshot_commit") or "")[:12],
            "summary": _advisory_text(item.get("summary"), ADVISORY_VIEW_SUMMARY_CHARS),
            "failure_reason": _advisory_text(
                item.get("failure_reason"), ADVISORY_VIEW_SUMMARY_CHARS
            ),
            "finding_count": len(findings),
            "findings": [
                {
                    "severity": _advisory_text(finding.get("severity"), ADVISORY_VIEW_NAME_CHARS),
                    "file": _advisory_text(finding.get("file"), ADVISORY_VIEW_FINDING_CHARS),
                    "line_start": (
                        finding.get("line_start")
                        if isinstance(finding.get("line_start"), int) else None
                    ),
                    "title": _advisory_text(finding.get("title"), ADVISORY_VIEW_FINDING_CHARS),
                    "message": _advisory_text(finding.get("message"), ADVISORY_VIEW_FINDING_CHARS),
                }
                for finding in findings[:ADVISORY_VIEW_MAX_FINDINGS]
                if isinstance(finding, Mapping)
            ],
        })
    return {
        "can_run": blocked is None,
        "blocked_reason": blocked,
        "reviewers": reviewers if can_run else [],
        "suggestion_count": len(records),
        "suggestions": suggestions,
    }


def _csv(value):
    if not isinstance(value, str):
        return ()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _has(permissions, capability: Capability) -> bool:
    return permissions is None or capability.value in permissions


def _forbidden(_: AuthorizationDenied) -> HTTPException:
    return HTTPException(status_code=403, detail="Bu işlem için yetkiniz yok.")


def _require(
    coordination: CoordinationService,
    principal: Principal,
    capability: Capability,
    project: Optional[str] = None,
    *,
    resource_type: str,
    resource_id: str,
) -> None:
    coordination.require_capability(
        principal,
        capability,
        project,
        resource_type=resource_type,
        resource_id=resource_id,
    )
