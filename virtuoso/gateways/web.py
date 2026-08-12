"""FastAPI gateway backed by the shared CoordinationService."""

import html
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse

from virtuoso.bootstrap import create_service
from virtuoso.configuration import Settings
from virtuoso.core.models import TaskStatus
from virtuoso.core.workspaces import WorkspaceError
from virtuoso.core.task_service import CoordinationService, generate_project_slug
from virtuoso.storage.review_store import InvalidReviewTransition
from virtuoso.storage.publish_store import InvalidPublishTransition
from virtuoso.storage.task_store import InvalidTaskTransition, TaskNotFoundError


def create_app(
    *,
    settings: Optional[Settings] = None,
    service: Optional[CoordinationService] = None,
) -> FastAPI:
    selected_settings = settings or Settings.from_environment()
    coordination = service or create_service(selected_settings)
    application = FastAPI(title="Virtuoso Control Center")
    application.state.settings = selected_settings
    application.state.coordination = coordination

    @application.get("/", response_class=HTMLResponse)
    def dashboard():
        supervisor = coordination.get_supervisor_health()
        outbox = coordination.get_outbox_health()
        issues = coordination.list_issues()
        workspaces = coordination.list_workspaces()
        projects = coordination.list_projects()
        options = "".join(
            f'<option value="{html.escape(name)}">{html.escape(name)}</option>'
            for name in projects
        )
        project_items = "".join(
            f"<li>📁 {html.escape(name)}</li>" for name in projects
        ) or "<li>Henüz aktif proje yok</li>"
        agent_options = "".join(
            f'<option value="{html.escape(agent.key)}">'
            f"{html.escape(agent.display_name)}</option>"
            for agent in coordination.agent_definitions()
        )
        task_rows = "".join(_task_row(item.to_dict()) for item in coordination.list_tasks())
        if not task_rows:
            task_rows = '<tr><td colspan="14">Henüz görev yok</td></tr>'
        issue_rows = "".join(_issue_row(item) for item in issues[:50])
        if not issue_rows:
            issue_rows = '<tr><td colspan="5">Data issue yok</td></tr>'
        workspace_rows = "".join(
            _workspace_row(item.to_dict()) for item in workspaces[:50]
        )
        if not workspace_rows:
            workspace_rows = '<tr><td colspan="8">Workspace yok</td></tr>'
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
</style></head><body><h1>🎼 Virtuoso Multi-Project Engine</h1>
<div class="grid"><section class="card"><h2>Aktif Projeler</h2><ul>{project_items}</ul></section>
<section class="card"><h2>Görev / Proje Tetikleyici</h2>
<form action="/upload" method="post" enctype="multipart/form-data">
<label>Var Olan Proje</label><select name="selected_project"><option value="">Otomatik yeni proje</option>{options}</select>
<label>Görev Açıklaması</label><textarea name="description" required></textarea>
<label>Agent</label><select name="agent">{agent_options}</select>
<label>Dosya</label><input type="file" name="file"><button type="submit">Görevi Orkestre Et</button>
</form></section></div>
<section class="card"><h2>Supervisor</h2><p>{supervisor_summary}</p><p>{parallel_summary}</p></section>
<section class="card"><h2>Event Outbox</h2><p>{outbox_summary}</p></section>
<section class="card"><h2>Task Supervisor</h2><table><thead><tr>
<th>Task</th><th>Project</th><th>Status</th><th>Selected</th><th>Current</th>
<th>Attempts / Retries</th><th>Validation</th><th>Review</th><th>Snapshot</th>
<th>PID</th><th>Heartbeat</th><th>Updated</th><th>Last error</th><th>Actions</th>
</tr></thead><tbody>{task_rows}</tbody></table></section>
<section class="card"><h2>Task Workspaces</h2><table><thead><tr>
<th>Workspace</th><th>Task</th><th>Project</th><th>Status</th><th>Branch</th>
<th>Base</th><th>Path</th><th>Changes</th>
</tr></thead><tbody>{workspace_rows}</tbody></table></section>
<section class="card"><h2>Data Issues / Quarantine</h2><table><thead><tr>
<th>Project</th><th>Path</th><th>Type</th><th>Error</th><th>Detected</th>
</tr></thead><tbody>{issue_rows}</tbody></table></section></body></html>"""

    @application.post("/upload")
    async def handle_upload(
        selected_project: Optional[str] = Form(None),
        description: str = Form(...),
        agent: str = Form(...),
        file: Optional[UploadFile] = File(None),
    ):
        project = selected_project.strip() if selected_project else None
        if project and project not in coordination.list_projects():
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
                agent=agent,
                project_name=project,
                source="Web Gateway",
                asset_name=asset_name,
                asset_content=asset_content,
            )
        except (KeyError, ValueError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {
            "status": "queued",
            "project": submission.project,
            "task_id": submission.task_id,
            "task_file": f"{submission.task_id}/task.md",
        }

    @application.get("/tasks")
    def list_tasks(project: Optional[str] = None):
        try:
            return {"tasks": [item.to_dict() for item in coordination.list_tasks(project)]}
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/supervisor")
    def supervisor_status():
        return coordination.get_supervisor_health()

    @application.get("/issues")
    def data_issues():
        return {"issues": coordination.list_issues()}

    @application.get("/outbox")
    def outbox_status(project: Optional[str] = None):
        try:
            return {
                "health": coordination.get_outbox_health(project),
                "events": coordination.list_outbox_events(project),
            }
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/workspaces")
    def workspace_status(project: Optional[str] = None):
        try:
            return {
                "workspaces": [
                    item.to_dict()
                    for item in coordination.list_workspaces(project)
                ]
            }
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get(
        "/workspaces/{project}/{workspace_id}/diff", response_class=HTMLResponse
    )
    def workspace_diff(project: str, workspace_id: str):
        try:
            diff = coordination.inspect_workspace_diff(project, workspace_id)
        except (ValueError, WorkspaceError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        suffix = "\n\n[DIFF TRUNCATED]" if diff.truncated else ""
        return (
            "<!doctype html><html><head><meta charset='utf-8'><title>Workspace diff</title>"
            "<style>body{background:#090d16;color:#f1f5f9;padding:24px}pre{white-space:pre-wrap}</style>"
            f"</head><body><h1>{html.escape(workspace_id)}</h1>"
            f"<p>{diff.byte_count} bytes</p><pre>{html.escape(diff.patch + suffix)}</pre></body></html>"
        )

    @application.post("/workspaces/{project}/{workspace_id}/snapshot")
    def snapshot_workspace(project: str, workspace_id: str):
        try:
            result = coordination.snapshot_workspace(project, workspace_id)
            return {"commit": result.commit, "created": result.created}
        except InvalidReviewTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except (ValueError, WorkspaceError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post("/workspaces/{project}/{workspace_id}/revalidate")
    def revalidate_workspace(project: str, workspace_id: str):
        try:
            return coordination.revalidate_workspace(project, workspace_id).to_dict()
        except InvalidReviewTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except (ValueError, WorkspaceError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.get("/tasks/{project}/{task_id}")
    def task_detail(project: str, task_id: str):
        try:
            return coordination.get_task(project, task_id).to_dict()
        except TaskNotFoundError as error:
            raise HTTPException(status_code=404, detail="Task not found") from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post("/tasks/{project}/{task_id}/cancel")
    def cancel_task(project: str, task_id: str):
        return _task_operation(coordination, "cancel", project, task_id)

    @application.post("/tasks/{project}/{task_id}/retry")
    def retry_task(project: str, task_id: str):
        return _task_operation(coordination, "retry", project, task_id)

    @application.post("/tasks/{project}/{task_id}/resume")
    def resume_task(project: str, task_id: str):
        return _task_operation(coordination, "resume", project, task_id)

    @application.post("/tasks/{project}/{task_id}/accept")
    def accept_review(project: str, task_id: str):
        return _review_operation(coordination, "accepted", project, task_id, None)

    @application.post("/tasks/{project}/{task_id}/rework")
    def rework_review(project: str, task_id: str, reason: str = Form(...)):
        return _review_operation(
            coordination, "rework_requested", project, task_id, reason
        )

    @application.post("/tasks/{project}/{task_id}/reject")
    def reject_review(project: str, task_id: str, reason: str = Form(...)):
        return _review_operation(coordination, "rejected", project, task_id, reason)

    @application.post("/tasks/{project}/{task_id}/publishes")
    def create_publish_proposal(
        project: str,
        task_id: str,
        target_branch: Optional[str] = Form(None),
    ):
        try:
            selected = target_branch.strip() if target_branch else None
            return coordination.create_publish_proposal(
                project, task_id, selected
            ).to_dict()
        except InvalidPublishTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post(
        "/publishes/{project}/{task_id}/{publish_id}/preflight"
    )
    def run_publish_preflight(project: str, task_id: str, publish_id: str):
        try:
            return coordination.run_publish_preflight(
                project, task_id, publish_id
            ).to_dict()
        except InvalidPublishTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @application.post("/publishes/{project}/{task_id}/{publish_id}/publish")
    def publish(project: str, task_id: str, publish_id: str):
        try:
            return coordination.publish(
                project, task_id, publish_id, "web-operator"
            ).to_dict()
        except InvalidPublishTransition as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    return application


app = create_app()


def get_active_projects():
    return app.state.coordination.list_projects()


def _task_operation(
    coordination: CoordinationService, action: str, project: str, task_id: str
):
    operations = {
        "cancel": coordination.cancel_task,
        "retry": coordination.retry_task,
        "resume": coordination.resume_task,
    }
    try:
        record = operations[action](project, task_id)
        return record.state.to_dict()
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found") from error
    except InvalidTaskTransition as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


def _review_operation(coordination, decision, project, task_id, reason):
    try:
        return coordination.review_task(
            project, task_id, decision, reviewer="web-operator", reason=reason
        ).to_dict()
    except TaskNotFoundError as error:
        raise HTTPException(status_code=404, detail="Task not found") from error
    except InvalidReviewTransition as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


def _task_row(task):
    project = html.escape(task["project"])
    task_id = html.escape(task["id"])
    status = html.escape(task["status"])
    validation = task.get("validation") or {}
    review = task.get("review") or {}
    workspace = task.get("workspace") or {}
    publish = task.get("publish") or {}
    preflight = publish.get("preflight_result") or {}
    conflicts = preflight.get("conflicted_files") or []
    publish_summary = (
        f"{len(preflight.get('changed_files') or [])} files · "
        f"+{int(preflight.get('insertions') or 0)} "
        f"-{int(preflight.get('deletions') or 0)}"
    )
    actions = []
    if task["status"] == TaskStatus.RUNNING.value:
        actions.append("cancel")
    elif task["status"] == TaskStatus.FAILED.value:
        actions.append("retry")
    elif task["status"] == TaskStatus.BLOCKED.value:
        actions.extend(("retry", "resume"))
    elif task["status"] == TaskStatus.CANCELLED.value:
        actions.append("resume")
    buttons = "".join(
        f'<form method="post" action="/tasks/{project}/{task_id}/{action}">'
        f'<button type="submit">{html.escape(action.title())}</button></form>'
        for action in actions
    )
    if review.get("status") == "pending":
        if not workspace.get("snapshot_commit"):
            buttons += (
                f'<form method="post" action="/workspaces/{project}/'
                f'{html.escape(str(workspace.get("workspace_id") or ""))}/revalidate">'
                '<button type="submit">Revalidate</button></form>'
            )
        if validation.get("status") == "passed" and not workspace.get("snapshot_commit"):
            buttons += (
                f'<form method="post" action="/workspaces/{project}/'
                f'{html.escape(str(workspace.get("workspace_id") or ""))}/snapshot">'
                '<button type="submit">Snapshot</button></form>'
            )
        if validation.get("status") == "passed" and workspace.get("snapshot_commit"):
            buttons += (
                f'<form method="post" action="/tasks/{project}/{task_id}/accept">'
                '<button type="submit">Accept</button></form>'
            )
        for action in ("rework", "reject"):
            buttons += (
                f'<form method="post" action="/tasks/{project}/{task_id}/{action}">'
                '<input name="reason" maxlength="2000" required placeholder="Reason">'
                f'<button type="submit">{action.title()}</button></form>'
            )
    if review.get("status") == "accepted" and not publish:
        buttons += (
            f'<form method="post" action="/tasks/{project}/{task_id}/publishes">'
            '<input name="target_branch" maxlength="200" '
            'placeholder="Default target branch">'
            '<button type="submit">Create Publish Proposal</button></form>'
        )
    publish_status = publish.get("status")
    publish_id = html.escape(str(publish.get("publish_id") or ""))
    if publish_status in {
        "proposed", "conflicted", "validation_failed", "failed"
    }:
        buttons += (
            f'<form method="post" action="/publishes/{project}/{task_id}/'
            f'{publish_id}/preflight">'
            '<button type="submit">Run/Re-run Preflight</button></form>'
        )
    if publish_status == "ready":
        buttons += (
            f'<form method="post" action="/publishes/{project}/{task_id}/'
            f'{publish_id}/publish" '
            'onsubmit="return confirm(\'Publish this exact snapshot to the target branch?\')">'
            '<button type="submit">Publish</button></form>'
        )
    return (
        f'<tr><td><a href="/tasks/{project}/{task_id}"><code>{task_id}</code></a></td>'
        f"<td>{project}</td><td>{status}</td>"
        f"<td>{html.escape(str(task.get('selected_agent') or '-'))}</td>"
        f"<td>{html.escape(str(task.get('current_agent') or '-'))}</td>"
        f"<td>{int(task.get('attempt_count') or 0)} / {int(task.get('retry_count') or 0)}</td>"
        f"<td>{html.escape(str(validation.get('status') or '-'))}</td>"
        f"<td>{html.escape(str(review.get('status') or 'not reviewed'))} · publish "
        f"{html.escape(str(publish.get('status') or 'not proposed'))}"
        f"<br><code>{html.escape(str(publish.get('target_branch') or '-'))}</code> "
        f"expected <code>{html.escape(str(publish.get('expected_target_head') or '-')[:12])}</code> "
        f"merge <code>{html.escape(str(publish.get('merge_commit') or '-')[:12])}</code>"
        f"<br>integration validation "
        f"<code>{html.escape(str(publish.get('integration_validation_id') or '-'))}</code>"
        f"<br>{html.escape(publish_summary)}"
        f"<br>{html.escape(', '.join(str(item) for item in conflicts)[:500])} "
        f"{html.escape(str(publish.get('failure_reason') or ''))}</td>"
        f"<td><code>{html.escape(str(workspace.get('snapshot_commit') or '-')[:12])}</code></td>"
        f"<td>{html.escape(str(task.get('active_pid') or '-'))}</td>"
        f"<td>{html.escape(str(task.get('last_heartbeat') or '-'))}</td>"
        f"<td>{html.escape(str(task.get('updated_at') or '-'))}</td>"
        f"<td>{html.escape(str(task.get('last_error') or '-')[:160])}</td>"
        f'<td class="actions">{buttons}</td></tr>'
    )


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
        f"<td>{html.escape(str(workspace['status']))}</td>"
        f"<td><code>{html.escape(str(workspace['branch']))}</code></td>"
        f"<td><code>{html.escape(str(workspace['base_revision'])[:12])}</code></td>"
        f"<td><code>{html.escape(str(workspace['path']))}</code></td>"
        f'<td>{html.escape(change_summary)} · <a href="/workspaces/'
        f'{html.escape(str(workspace["project"]))}/{html.escape(str(workspace["workspace_id"]))}/diff">diff</a></td></tr>'
    )
