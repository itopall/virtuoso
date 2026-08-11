"""FastAPI gateway backed by the shared CoordinationService."""

import html
import logging
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse

from virtuoso.bootstrap import create_service, create_supervisor
from virtuoso.configuration import Settings
from virtuoso.core.models import TaskStatus
from virtuoso.core.supervisor import SupervisorAlreadyRunning, TaskSupervisor
from virtuoso.core.task_service import CoordinationService, generate_project_slug
from virtuoso.storage.task_store import InvalidTaskTransition, TaskNotFoundError


LOGGER = logging.getLogger(__name__)


def create_app(
    *,
    settings: Optional[Settings] = None,
    service: Optional[CoordinationService] = None,
    supervisor: Optional[TaskSupervisor] = None,
) -> FastAPI:
    selected_settings = settings or Settings.from_environment()
    coordination = service or create_service(selected_settings)
    task_supervisor = supervisor or create_supervisor(
        selected_settings, coordination
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        owns_supervisor = False
        if selected_settings.supervisor_enabled:
            try:
                task_supervisor.start()
                owns_supervisor = True
                LOGGER.info("Virtuoso task supervisor started")
            except SupervisorAlreadyRunning:
                LOGGER.warning("Another process owns the Virtuoso task supervisor")
        try:
            yield
        finally:
            if owns_supervisor and not task_supervisor.stop():
                LOGGER.error("Task supervisor did not stop before shutdown timeout")

    application = FastAPI(title="Virtuoso Control Center", lifespan=lifespan)
    application.state.settings = selected_settings
    application.state.coordination = coordination
    application.state.supervisor = task_supervisor

    @application.get("/", response_class=HTMLResponse)
    def dashboard():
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
            task_rows = '<tr><td colspan="11">Henüz görev yok</td></tr>'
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
<section class="card"><h2>Task Supervisor</h2><table><thead><tr>
<th>Task</th><th>Project</th><th>Status</th><th>Selected</th><th>Current</th>
<th>Attempts / Retries</th><th>PID</th><th>Heartbeat</th><th>Updated</th><th>Last error</th><th>Actions</th>
</tr></thead><tbody>{task_rows}</tbody></table></section></body></html>"""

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


def _task_row(task):
    project = html.escape(task["project"])
    task_id = html.escape(task["id"])
    status = html.escape(task["status"])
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
    return (
        f'<tr><td><a href="/tasks/{project}/{task_id}"><code>{task_id}</code></a></td>'
        f"<td>{project}</td><td>{status}</td>"
        f"<td>{html.escape(str(task.get('selected_agent') or '-'))}</td>"
        f"<td>{html.escape(str(task.get('current_agent') or '-'))}</td>"
        f"<td>{int(task.get('attempt_count') or 0)} / {int(task.get('retry_count') or 0)}</td>"
        f"<td>{html.escape(str(task.get('active_pid') or '-'))}</td>"
        f"<td>{html.escape(str(task.get('last_heartbeat') or '-'))}</td>"
        f"<td>{html.escape(str(task.get('updated_at') or '-'))}</td>"
        f"<td>{html.escape(str(task.get('last_error') or '-')[:160])}</td>"
        f'<td class="actions">{buttons}</td></tr>'
    )
