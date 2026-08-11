"""Telegram gateway backed by the shared CoordinationService."""

import asyncio
import platform
from pathlib import Path
from typing import Optional

from telegram import Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from virtuoso.bootstrap import create_service
from virtuoso.configuration import Settings
from virtuoso.core.task_service import CoordinationService, generate_project_slug


def _authorized(update: Update, settings: Settings) -> bool:
    return bool(
        update.effective_user
        and update.effective_user.id == settings.allowed_user_id
    )


def _dependencies(context: ContextTypes.DEFAULT_TYPE):
    return (
        context.application.bot_data["settings"],
        context.application.bot_data["coordination"],
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, _ = _dependencies(context)
    if not _authorized(update, settings):
        return
    await update.message.reply_text(
        f"🤖 Virtuoso AI Orchestrator Online [{platform.system()}]\n\n"
        "• /status - Aktif projenin CONTEXT.md içeriği\n"
        "• /project <proje_adi> - Projeyi sabitle\n"
        "• Metin, resim veya doküman göndererek görev başlatın."
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    project = context.application.bot_data.get("current_project")
    if not project:
        await update.message.reply_text("⚠️ Aktif proje seçili değil; otomatik mod açık.")
        return
    text = service.read_context(project)
    await update.message.reply_text(f"📋 CONTEXT.md (`{project}`):\n\n{text[:3500]}")


async def set_project(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    if not context.args:
        current = context.application.bot_data.get("current_project") or "otomatik"
        await update.message.reply_text(f"📌 Mevcut proje modu: {current}")
        return
    requested = " ".join(context.args)
    if requested.lower() in {"auto", "reset", "0"}:
        context.application.bot_data["current_project"] = None
        await update.message.reply_text("✨ Proje modu otomatik olarak ayarlandı.")
        return
    project = generate_project_slug(requested)
    service.ensure_project(project)
    context.application.bot_data["current_project"] = project
    await update.message.reply_text(f"🎯 Aktif proje: `{project}`")


async def handle_media_and_task(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    caption = (
        update.message.caption
        or update.message.text
        or "Görsel/Dosya içeriğini incele ve gerekli kodu yaz."
    )
    asset_name: Optional[str] = None
    asset_content: Optional[bytes] = None
    telegram_file = None
    if update.message.photo:
        telegram_file = await update.message.photo[-1].get_file()
        asset_name = "photo.jpg"
    elif update.message.document:
        telegram_file = await update.message.document.get_file()
        asset_name = Path(update.message.document.file_name or "upload.bin").name
    if telegram_file:
        downloaded = await telegram_file.download_as_bytearray()
        asset_content = bytes(downloaded)
    project = context.application.bot_data.get("current_project")
    try:
        submission = service.submit_task(
            caption,
            agent=service.agent_registry.default_agent,
            project_name=project,
            source="Telegram Remote Gateway",
            asset_name=asset_name,
            asset_content=asset_content,
        )
    except (KeyError, ValueError) as error:
        await update.message.reply_text(f"❌ Görev reddedildi: {error}")
        return
    await update.message.reply_text(
        f"🎯 Proje: `{submission.project}`\n"
        f"📥 Görev alındı: `{submission.task_id}`\n"
        f"🚀 {submission.agent} tetikleniyor."
    )
    task = asyncio.create_task(
        asyncio.to_thread(
            service.execute_task,
            submission.project,
            submission.task_id,
            submission.agent,
        )
    )
    background = context.application.bot_data.setdefault("background_tasks", set())
    background.add(task)
    task.add_done_callback(background.discard)


def build_application(
    *,
    settings: Optional[Settings] = None,
    service: Optional[CoordinationService] = None,
) -> Application:
    selected_settings = settings or Settings.from_environment()
    if not selected_settings.telegram_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN ortam değişkeni tanımlanmalıdır")
    if not selected_settings.allowed_user_id:
        raise RuntimeError("ALLOWED_USER_ID ortam değişkeni tanımlanmalıdır")
    coordination = service or create_service(selected_settings)
    application = ApplicationBuilder().token(selected_settings.telegram_token).build()
    application.bot_data["settings"] = selected_settings
    application.bot_data["coordination"] = coordination
    application.bot_data["current_project"] = None
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("project", set_project))
    application.add_handler(
        MessageHandler(
            filters.PHOTO | filters.Document.ALL | filters.TEXT,
            handle_media_and_task,
        )
    )
    return application


def main() -> None:
    application = build_application()
    print(f"🚀 Virtuoso Telegram Gateway Aktif [{platform.system()}]...")
    application.run_polling()
