#!/usr/bin/env python3
"""Cross-Platform Telegram Gateway for AI Orchestrator."""

from datetime import datetime
import os
import platform
import re
import subprocess
import sys
from pathlib import Path
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from orchestrator import MemoryManager

SYSTEM_OS = platform.system()
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECTS_DIR = os.path.join(BASE_DIR, "projects")
os.makedirs(PROJECTS_DIR, exist_ok=True)

# Varsayılan Proje: None olduğunda gelen mesajdan OTOMATİK proje adı türetilir.
# Manuel sabitlemek için /project <proje_adi> komutu kullanılır.
CURRENT_PROJECT = None

# GÜVENLİK: Sadece senin Telegram ID'nin komut çalıştırmasına izin ver
ALLOWED_USER_ID = int(os.environ.get("ALLOWED_USER_ID", "0"))


def ensure_existing_projects():
    """Daha önce açılmış projelerde eksik hafıza bileşenlerini tamamlar."""
    for project_name in os.listdir(PROJECTS_DIR):
        project_path = os.path.join(PROJECTS_DIR, project_name)
        if os.path.isdir(project_path) and not project_name.startswith("."):
            MemoryManager(project_path)


ensure_existing_projects()


def is_authorized(update: Update) -> bool:
    return update.effective_user and update.effective_user.id == ALLOWED_USER_ID


def generate_project_slug(text: str) -> str:
    """Görev açıklamasından otomatik olarak dosya sistemine uygun proje adı üretir."""
    tr_map = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
    text = text.translate(tr_map).lower()
    text = re.sub(r"[^a-z0-9\s-]", "", text)

    words = [w for w in text.split() if len(w) > 2]
    slug = "-".join(words[:4])

    return slug if slug else f"project-{datetime.now().strftime('%M%S')}"


# --- KOMUTLAR ---


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    await update.message.reply_text(
        f"🤖 **Virtuoso AI Orchestrator Online** [{SYSTEM_OS}]\n\n"
        "Kullanılabilir Komutlar:\n"
        "• `/status` - Aktif projenin durumunu (CONTEXT.md) gösterir\n"
        "• `/project <proje_adi>` - Belirli bir projeyi sabitler (Boş bırakırsanız otomatik moda geçer)\n"
        "• Metin, Resim veya Doküman göndererek doğrudan görev başlatabilirsiniz."
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return

    proj_name = CURRENT_PROJECT if CURRENT_PROJECT else "Varsayılan / Otomatik"
    context_path = (
        os.path.join(PROJECTS_DIR, CURRENT_PROJECT, ".ai", "CONTEXT.md")
        if CURRENT_PROJECT
        else None
    )

    if context_path and os.path.exists(context_path):
        with open(context_path, "r", encoding="utf-8") as f:
            text = f.read()
        await update.message.reply_text(
            f"📋 **CONTEXT.md** (`{proj_name}`):\n\n{text[:3500]}"
        )
    else:
        await update.message.reply_text(
            f"⚠️ `{proj_name}` projesine ait henüz bir `CONTEXT.md` bulunamadı."
        )


async def set_project(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global CURRENT_PROJECT
    if not is_authorized(update):
        return

    if context.args:
        arg_project = context.args[0].strip().lower()

        # "auto" veya "reset" yazılırsa otomatik moda dön
        if arg_project in ["auto", "reset", "0"]:
            CURRENT_PROJECT = None
            await update.message.reply_text(
                "✨ **Proje modu OTOMATİK olarak ayarlandı.**\n"
                "Gönderdiğiniz metinlere göre yeni proje klasörleri oluşturulacak."
            )
            return

        CURRENT_PROJECT = generate_project_slug(" ".join(context.args))
        MemoryManager(os.path.join(PROJECTS_DIR, CURRENT_PROJECT))
        await update.message.reply_text(
            f"🎯 **Aktif Proje Sabitlendi:** `{CURRENT_PROJECT}`\n"
            f"Bundan sonraki tüm görevler bu projeye yazılacak."
        )
    else:
        current_status = (
            f"`{CURRENT_PROJECT}` (Manuel Sabit)"
            if CURRENT_PROJECT
            else "✨ Otomatik (Açıklamadan Türetiliyor)"
        )
        await update.message.reply_text(
            f"📌 **Mevcut Proje Modu:** {current_status}\n\n"
            f"• Proje sabitlemek için: `/project <proje_adi>`\n"
            f"• Otomatik moda dönmek için: `/project auto`"
        )


# --- DOSYA, RESİM VE METİN YAKALAYICI ---


async def handle_media_and_task(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    if not is_authorized(update):
        return

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    caption = (
        update.message.caption
        or update.message.text
        or "Görsel/Dosya içeriğini incele ve gerekli kodu yaz."
    )

    # 1. Proje Adını Belirle (Manuel Seçili mi yoksa Otomatik mi?)
    global CURRENT_PROJECT
    if CURRENT_PROJECT:
        project_name = CURRENT_PROJECT
        is_auto = False
    else:
        project_name = generate_project_slug(caption)
        is_auto = True

    # 2. Target Projenin Yollarını Oluştur
    target_project_path = os.path.join(PROJECTS_DIR, project_name)
    memory = MemoryManager(target_project_path)
    tasks_dir = memory.tasks_dir
    assets_dir = memory.assets_dir

    # 3. Dosya veya Fotoğrafı İndir
    file_obj = None
    file_name = f"upload_{timestamp}.file"

    if update.message.photo:
        file_obj = await update.message.photo[-1].get_file()
        file_name = f"photo_{timestamp}.jpg"
    elif update.message.document:
        file_obj = await update.message.document.get_file()
        original_name = Path(update.message.document.file_name or "upload.file").name
        file_name = f"{timestamp}_{original_name}"

    asset_path = "Yok"
    if file_obj:
        full_asset_path = os.path.join(assets_dir, file_name)
        await file_obj.download_to_drive(full_asset_path)
        asset_path = os.path.normpath(full_asset_path)

    # 4. Target Projenin .ai/tasks/ Klasörüne Task Dosyası Oluştur
    task_filename = f"task_{timestamp}.md"
    task_path = os.path.join(tasks_dir, task_filename)

    task_content = f"""# Task {timestamp} [{SYSTEM_OS}]
- **Project:** {project_name}
- **Asset Path:** `{asset_path}`
- **Source:** Telegram Remote Gateway

## Görev
{caption}
"""
    with open(task_path, "w", encoding="utf-8") as f:
        f.write(task_content)

    mode_tag = "(✨ Otomatik İsimlendirildi)" if is_auto else "(🎯 Manuel Sabit)"
    await update.message.reply_text(
        f"🎯 **Proje:** `{project_name}` {mode_tag}\n"
        f"📥 **Görev Alındı:** `{task_filename}`\n"
        f"• Varlık: `{file_name if file_obj else 'Yok'}`\n"
        f"🚀 Ajan orkestratörü tetikleniyor..."
    )

    # 5. Orkestratörü Hedef Proje Yoluyla Tetikle
    subprocess.Popen(
        [sys.executable, os.path.join(BASE_DIR, "orchestrator.py"),
         "--agent", "claude-code", "--project", target_project_path,
         "--task", task_path],
        cwd=BASE_DIR,
    )


if __name__ == "__main__":
    TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN ortam değişkeni tanımlanmalıdır")
    if not ALLOWED_USER_ID:
        raise RuntimeError("ALLOWED_USER_ID ortam değişkeni tanımlanmalıdır")

    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("project", set_project))
    app.add_handler(
        MessageHandler(
            filters.PHOTO | filters.Document.ALL | filters.TEXT,
            handle_media_and_task,
        )
    )

    print(f"🚀 Virtuoso Telegram Gateway Aktif [{SYSTEM_OS}]...")
    app.run_polling()
