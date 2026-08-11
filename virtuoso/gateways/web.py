"""FastAPI gateway backed by the shared CoordinationService."""

import html
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse

from virtuoso.bootstrap import create_service
from virtuoso.configuration import Settings
from virtuoso.core.task_service import CoordinationService, generate_project_slug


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
        return f"""<!doctype html>
<html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Virtuoso Control Center</title>
<style>
body{{font-family:system-ui;background:#090d16;color:#f1f5f9;max-width:900px;margin:40px auto;padding:0 20px}}
.grid{{display:grid;grid-template-columns:1fr 2fr;gap:24px}} .card{{background:#161e2e;padding:24px;border-radius:14px}}
textarea,select,input,button{{width:100%;padding:10px;margin:6px 0 16px;box-sizing:border-box}} textarea{{min-height:120px}}
button{{background:#38bdf8;border:0;border-radius:8px;font-weight:700}} li{{margin:8px 0}}
</style></head><body><h1>🎼 Virtuoso Multi-Project Engine</h1>
<div class="grid"><section class="card"><h2>Aktif Projeler</h2><ul>{project_items}</ul></section>
<section class="card"><h2>Görev / Proje Tetikleyici</h2>
<form action="/upload" method="post" enctype="multipart/form-data">
<label>Var Olan Proje</label><select name="selected_project"><option value="">Otomatik yeni proje</option>{options}</select>
<label>Görev Açıklaması</label><textarea name="description" required></textarea>
<label>Agent</label><select name="agent">{agent_options}</select>
<label>Dosya</label><input type="file" name="file"><button type="submit">Görevi Orkestre Et</button>
</form></section></div></body></html>"""

    @application.post("/upload")
    async def handle_upload(
        background_tasks: BackgroundTasks,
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
        background_tasks.add_task(
            coordination.execute_task,
            submission.project,
            submission.task_id,
            submission.agent,
        )
        return {
            "status": "SUCCESS",
            "project": submission.project,
            "task_id": submission.task_id,
            "task_file": f"{submission.task_id}/task.md",
        }

    return application


app = create_app()


def get_active_projects():
    return app.state.coordination.list_projects()
