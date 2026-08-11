from datetime import datetime
import os
import platform
import re
import shutil
import subprocess
import sys
from html import escape
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import HTMLResponse
from orchestrator import MemoryManager

app = FastAPI()

SYSTEM_OS = platform.system()
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECTS_DIR = os.path.join(BASE_DIR, "projects")
os.makedirs(PROJECTS_DIR, exist_ok=True)


def generate_project_slug(text: str) -> str:
    """Görev açıklamasından otomatik olarak dosya sistemine uygun proje adı üretir."""
    # Türkçe karakter dönüşümü
    tr_map = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
    text = text.translate(tr_map).lower()

    # Sadece alfanümerik ve boşlukları tut
    text = re.sub(r"[^a-z0-9\s-]", "", text)

    # İlk 4 anlamlı kelimeyi alarak slug oluştur
    words = [w for w in text.split() if len(w) > 2]
    slug = "-".join(words[:4])

    return slug if slug else f"project-{datetime.now().strftime('%M%S')}"


def get_active_projects():
    if not os.path.exists(PROJECTS_DIR):
        return []
    projects = sorted([
        d
        for d in os.listdir(PROJECTS_DIR)
        if os.path.isdir(os.path.join(PROJECTS_DIR, d)) and not d.startswith(".")
    ])
    for project in projects:
        MemoryManager(os.path.join(PROJECTS_DIR, project))
    return projects


@app.get("/", response_class=HTMLResponse)
def dashboard():
    projects = get_active_projects()
    project_options = "".join(
        [f'<option value="{escape(p)}">{escape(p)}</option>' for p in projects]
    )

    projects_list_html = "".join(
        [
            f'<li class="project-item"><span>📁 {escape(p)}</span><span class="status-dot"></span></li>'
            for p in projects
        ]
    )
    if not projects_list_html:
        projects_list_html = '<li class="project-item empty">Henüz aktif proje yok</li>'

    return f"""
    <!DOCTYPE html>
    <html lang="tr">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Virtuoso Control Center</title>
        <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
        <style>
            :root {{
                --bg-dark: #090d16;
                --panel-bg: rgba(22, 30, 46, 0.7);
                --card-border: rgba(255, 255, 255, 0.08);
                --accent-cyan: #38bdf8;
                --accent-blue: #6366f1;
                --text-main: #f1f5f9;
                --text-muted: #64748b;
            }}
            * {{ box-sizing: border-box; margin: 0; padding: 0; }}
            body {{
                font-family: 'Plus Jakarta Sans', sans-serif;
                background-color: var(--bg-dark);
                color: var(--text-main);
                min-height: 100vh;
                padding: 40px 20px;
                background-image: radial-gradient(circle at 50% 0%, rgba(99, 102, 241, 0.15), transparent 50%);
            }}
            .container {{ max-width: 1100px; margin: 0 auto; }}
            .header {{
                display: flex; justify-content: space-between; align-items: center;
                margin-bottom: 32px; padding-bottom: 20px; border-bottom: 1px solid var(--card-border);
            }}
            .header h1 {{ font-size: 1.5rem; font-weight: 700; letter-spacing: -0.02em; }}
            .badge {{
                background: rgba(56, 189, 248, 0.1); border: 1px solid rgba(56, 189, 248, 0.3);
                color: var(--accent-cyan); padding: 6px 14px; border-radius: 20px; font-size: 0.8rem; font-weight: 600;
            }}
            .grid {{ display: grid; grid-template-columns: 300px 1fr; gap: 24px; }}
            .card {{
                background: var(--panel-bg); backdrop-filter: blur(12px);
                border: 1px solid var(--card-border); border-radius: 16px; padding: 24px;
            }}
            .card h2 {{ font-size: 1rem; font-weight: 600; color: var(--text-muted); margin-bottom: 16px; text-transform: uppercase; letter-spacing: 0.05em; }}
            .project-list {{ list-style: none; }}
            .project-item {{
                display: flex; justify-content: space-between; align-items: center;
                padding: 12px 14px; background: rgba(255,255,255,0.03); border-radius: 8px; margin-bottom: 8px;
                font-family: 'JetBrains Mono', monospace; font-size: 0.85rem; border: 1px solid transparent;
            }}
            .project-item.empty {{ color: var(--text-muted); font-family: inherit; }}
            .status-dot {{ width: 8px; height: 8px; background: #22c55e; border-radius: 50%; box-shadow: 0 0 8px #22c55e; }}
            
            .form-group {{ margin-bottom: 20px; }}
            .form-group label {{ display: block; font-size: 0.85rem; font-weight: 600; margin-bottom: 8px; color: #cbd5e1; }}
            textarea, select, input[type="file"] {{
                width: 100%; background: rgba(15, 23, 42, 0.6); border: 1px solid var(--card-border);
                color: var(--text-main); padding: 12px 16px; border-radius: 10px; font-family: inherit; font-size: 0.9rem;
                transition: all 0.2s ease;
            }}
            textarea {{ min-height: 120px; resize: vertical; line-height: 1.5; }}
            textarea:focus, select:focus {{ outline: none; border-color: var(--accent-cyan); box-shadow: 0 0 0 3px rgba(56, 189, 248, 0.15); }}
            
            .row {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
            
            .btn-submit {{
                width: 100%; background: linear-gradient(135deg, var(--accent-blue), var(--accent-cyan));
                color: white; border: none; padding: 14px; border-radius: 10px; font-weight: 600;
                font-size: 0.95rem; cursor: pointer; transition: transform 0.1s ease, opacity 0.2s ease;
                box-shadow: 0 4px 20px rgba(99, 102, 241, 0.3); margin-top: 10px;
            }}
            .btn-submit:hover {{ opacity: 0.95; transform: translateY(-1px); }}
            .auto-tag {{ font-size: 0.75rem; color: var(--accent-cyan); float: right; font-weight: 400; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header">
                <h1>🎼 Virtuoso Multi-Project Engine</h1>
                <span class="badge">Host OS: {SYSTEM_OS}</span>
            </div>

            <div class="grid">
                <!-- Sol Panel: Aktif Projeler -->
                <div class="card">
                    <h2>Aktif Projeler</h2>
                    <ul class="project-list">
                        {projects_list_html}
                    </ul>
                </div>

                <!-- Sağ Panel: Görev & Proje Tetikleyici -->
                <div class="card">
                    <h2>Görev / Proje Tetikleyici</h2>
                    <form action="/upload" method="post" enctype="multipart/form-data">
                        
                        <div class="form-group">
                            <label>Var Olan Projeye Ekle <span style="font-weight:400; color:var(--text-muted);">(Opsiyonel)</span></label>
                            <select name="selected_project">
                                <option value="">-- Otomatik Yeni Proje Oluşturulsun --</option>
                                {project_options}
                            </select>
                        </div>

                        <div class="form-group">
                            <label>Görev Açıklaması <span class="auto-tag">✨ Otomatik Proje İsimlendirme Aktif</span></label>
                            <textarea name="description" placeholder="Örn: esp32 ile rfid takip sistemi geliştirilecek..." required></textarea>
                        </div>

                        <div class="row">
                            <div class="form-group">
                                <label>Çalıştırılacak Ajan</label>
                                <select name="agent">
                                    <option value="claude-code">Claude Code (Kod/Refactor)</option>
                                    <option value="antigravity">Antigravity (agy - Mimari)</option>
                                    <option value="codex">Codex (Test/Hızlı Kod)</option>
                                </select>
                            </div>

                            <div class="form-group">
                                <label>Görsel / Dosya (Opsiyonel)</label>
                                <input type="file" name="file">
                            </div>
                        </div>

                        <button type="submit" class="btn-submit">🚀 Görevi Orkeste Et</button>
                    </form>
                </div>
            </div>
        </div>
    </body>
    </html>
    """


@app.post("/upload")
async def handle_upload(
    selected_project: Optional[str] = Form(None),
    description: str = Form(...),
    agent: str = Form(...),
    file: Optional[UploadFile] = File(None),
):
    # Eğer kullanıcı listeden var olan bir projeyi seçmediyse, açıklamadan otomatik isim üretilir
    if selected_project and selected_project.strip():
        project_name = selected_project.strip()
        if project_name not in get_active_projects():
            return {"status": "ERROR", "detail": "Geçersiz proje seçimi"}
    else:
        project_name = generate_project_slug(description)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    target_project_path = os.path.join(PROJECTS_DIR, project_name)
    memory = MemoryManager(target_project_path)
    tasks_dir = memory.tasks_dir
    assets_dir = memory.assets_dir

    asset_path = "Yok"
    if file and file.filename:
        safe_filename = Path(file.filename).name
        save_name = f"{timestamp}_{safe_filename}"
        full_asset_path = os.path.join(assets_dir, save_name)
        with open(full_asset_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
        asset_path = os.path.normpath(full_asset_path)

    task_filename = f"task_{timestamp}.md"
    task_file_path = os.path.join(tasks_dir, task_filename)

    with open(task_file_path, "w", encoding="utf-8") as f:
        f.write(
            f"# Task {timestamp}\n- **Project:** {project_name}\n- **Asset:** {asset_path}\n\n## Detay\n{description}"
        )

    if agent not in {"claude-code", "antigravity", "codex"}:
        return {"status": "ERROR", "detail": "Geçersiz ajan"}
    subprocess.Popen(
        [sys.executable, os.path.join(BASE_DIR, "orchestrator.py"),
         "--agent", agent, "--project", target_project_path,
         "--task", task_file_path],
        cwd=BASE_DIR,
    )

    return {
        "status": "SUCCESS",
        "project": project_name,
        "task_file": task_filename,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
