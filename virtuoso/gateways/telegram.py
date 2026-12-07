"""Telegram gateway backed by the shared CoordinationService."""

import asyncio
import platform
from pathlib import Path
from typing import Optional, cast

from telegram import Document, Message, Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from virtuoso.agents.capabilities import AgentTaskCapability
from virtuoso.bootstrap import create_service
from virtuoso.configuration import Settings
from virtuoso.core.authorization import (
    ANONYMOUS_PRINCIPAL,
    AuthorizationDenied,
    Capability,
    Principal,
)
from virtuoso.core.read_only_report import (
    PUBLISH_NOT_APPLICABLE_READ_ONLY,
    ReadOnlyReport,
    bound_utf16,
    utf16_units,
)
from virtuoso.core.task_redaction import redact_task_text
from virtuoso.core.task_service import CoordinationService, generate_project_slug
from virtuoso.core.workspaces import WorkspaceError
from virtuoso.storage.review_store import InvalidReviewTransition
from virtuoso.storage.task_store import InvalidTaskTransition, TaskNotFoundError
from virtuoso.gateways.identity import TelegramPrincipalResolver
from virtuoso.gateways.telegram_notifications import (
    NotificationLedger,
    notification_loop,
)

# /analyze tasks use a capability outside MUTATION_REQUIRED_CAPABILITIES, so a
# zero-diff run completes instead of failing with no_required_changes (#45).
READ_ONLY_TASK_CAPABILITY = AgentTaskCapability.RESEARCH_PERFORM.value
# /status read-only report (#68) and /status body bound (#71).
# Telegram counts message length in UTF-16 units.
TELEGRAM_MESSAGE_LIMIT = 4096
TELEGRAM_STATUS_FIELD_LIMIT = 500
TELEGRAM_TRUNCATED_FALLBACK = "\n… [truncated]"
TELEGRAM_FIELD_ELLIPSIS = "…"
READ_ONLY_REPORT_TELEGRAM_LIMIT = 2000
READ_ONLY_REPORT_TELEGRAM_MINIMUM = 200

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


def _message(update: Update) -> Message:
    """The message of a command update.

    Command and message handlers are only registered for updates that carry
    a message, so this is a typing cast, not a check.
    """
    return cast(Message, update.message)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, _ = _dependencies(context)
    if not _authorized(update, settings):
        return
    await _message(update).reply_text(
        f"🤖 Virtuoso AI Orchestrator Online [{platform.system()}]\n\n"
        "• /tasks - Son task durumları\n"
        "• /status <task_id> - Task detayı\n"
        "• /remote <task_id> - Read-only remote delivery status\n"
        "• /observe <task_id> - Read-only timeline ve kullanım özeti\n"
        "• /cancel, /retry, /resume <task_id> - Operator işlemleri\n"
        "• /review, /snapshot <task_id> - Review işlemleri\n"
        "• /accept <task_id> [reason] - Kabul; gerekçe isteğe bağlı (en fazla 2000 karakter)\n"
        "• /publishstatus <task_id> - Read-only publish durumu\n"
        "• /cleanupstatus [project] - Read-only retention durumu\n"
        "• /planstatus <goal-id> - Read-only DAG durumu\n"
        "• /planpublishstatus <goal-id> - Read-only plan publish durumu\n"
        "• /rework, /reject <task_id> <reason> - Review kararı\n"
        "• /supervisor - Supervisor health\n"
        "• /pilothealth - Read-only pilot health and maintenance summary\n"
        "• /issues - Data ve event delivery issues\n"
        "• /status - Aktif projenin CONTEXT.md içeriği\n"
        "• /project <proje_adi> - Projeyi sabitle\n"
        "• /analyze <görev metni> - Salt okuma görevi (dosya değiştirmez)\n"
        "• Metin, resim veya doküman göndererek görev başlatın."
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    if context.args:
        task_id = context.args[0]
        try:
            details = service.find_task(task_id)
            detail = details.to_dict()
            principal = _principal(update, service)
            _require(service, principal, Capability.TASK_READ, detail["project"], "task", task_id)
            if not service.can(
                principal, Capability.REVIEW_ADVISORY_READ, detail["project"]
            ):
                detail.pop("advisory_reviews", None)
            report = service.get_read_only_report(details, principal=principal)
        except AuthorizationDenied:
            await _deny(update)
            return
        except TaskNotFoundError:
            await _message(update).reply_text("❌ Task bulunamadı.")
            return
        text = _format_task(detail)
        if report is not None:
            text += _format_read_only_report(text, report, detail["project"], detail["id"])
        await _message(update).reply_text(text)
        return
    project = context.application.bot_data.get("current_project")
    if not project:
        await _message(update).reply_text("⚠️ Aktif proje seçili değil; otomatik mod açık.")
        return
    try:
        principal = _principal(update, service)
        _require(service, principal, Capability.TASK_READ, project, "project", project)
    except AuthorizationDenied:
        await _deny(update)
        return
    text = service.read_context(project)
    raw_reply = f"📋 CONTEXT.md (`{project}`):\n\n{text[:3500]}"
    await _message(update).reply_text(
        _bound_body_utf16(raw_reply, TELEGRAM_TRUNCATED_FALLBACK)
    )


async def tasks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    try:
        principal = _principal(update, service)
        _require(
            service, principal, Capability.TASK_READ,
            None, "task_collection", "recent",
        )
    except AuthorizationDenied:
        await _deny(update)
        return
    items = [
        item for item in service.list_tasks()
        if service.can(principal, Capability.TASK_READ, item.state.project)
    ][:10]
    if not items:
        await _message(update).reply_text("Henüz task yok.")
        return
    lines = [
        f"{item.state.status.value} | {item.state.project} | {item.state.id}"
        for item in items
    ]
    await _message(update).reply_text("📋 Son task'lar:\n" + "\n".join(lines))


async def observe_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    if not context.args:
        await _message(update).reply_text("Kullanım: /observe <task_id>")
        return
    task_id = context.args[0]
    try:
        detail = service.find_task(task_id).to_dict()
        view = service.get_task_observability(
            detail["project"], task_id,
            principal=_principal(update, service), limit=5,
        )
    except AuthorizationDenied:
        await _deny(update)
        return
    except (TaskNotFoundError, ValueError):
        await _message(update).reply_text("❌ Task observability kaydı bulunamadı.")
        return
    usage = view.get("usage_summary") or {}
    lines = [
        f"{item.get('timestamp') or 'unknown'} | {item.get('kind')} | "
        f"{item.get('status')} | {item.get('title')}"
        for item in (view.get("timeline") or {}).get("items") or []
    ]
    blocker = view.get("blocker") or {}
    await _message(update).reply_text(
        f"Task trace: {view.get('trace', {}).get('trace_id') or '-'}\n"
        f"Usage operations: {usage.get('count', 0)}\n"
        f"Duration ms: {usage.get('duration_ms') if usage.get('duration_ms') is not None else 'unknown'}\n"
        f"Known tokens: {usage.get('known_input_tokens') if usage.get('known_input_tokens') is not None else 'unknown'} / "
        f"{usage.get('known_output_tokens') if usage.get('known_output_tokens') is not None else 'unknown'}\n"
        f"Blocked: {blocker.get('code') or 'no'}\n"
        "Timeline (bounded):\n" + ("\n".join(lines) or "No records")
    )


async def remote_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    if not context.args:
        await _message(update).reply_text("Kullanım: /remote <task_id>")
        return
    task_id = context.args[0]
    try:
        task = service.find_task(task_id).state
        details = service.get_remote_delivery_records(
            task.project, principal=_principal(update, service)
        )
    except AuthorizationDenied:
        await _deny(update)
        return
    except (TaskNotFoundError, ValueError):
        await _message(update).reply_text("❌ Remote delivery kaydı bulunamadı.")
        return
    deliveries = [item for item in details.get("deliveries") or []
                  if (item.get("source_provenance") or {}).get("task_id") == task_id]
    ids = {item.get("delivery_id") for item in deliveries}
    prs = [item for item in details.get("pull_requests") or []
           if item.get("delivery_id") in ids]
    lines = [
        f"{item.get('status')} | {item.get('remote_name')}/{item.get('remote_branch')} | {str(item.get('source_commit') or '')[:12]}"
        for item in deliveries
    ]
    lines.extend(
        f"PR {item.get('remote_pr_number') or '-'} | {item.get('status')} | remote {item.get('remote_state')}"
        for item in prs
    )
    await _message(update).reply_text(
        "Remote status (read-only):\n" + ("\n".join(lines) or "No remote records")
    )


async def supervisor_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    try:
        _require(
            service, _principal(update, service), Capability.SUPERVISOR_READ,
            None, "supervisor", "health",
        )
    except AuthorizationDenied:
        await _deny(update)
        return
    health = service.get_supervisor_health()
    await _message(update).reply_text(
        f"Supervisor: {str(health.get('state', 'offline')).upper()}\n"
        f"PID: {health.get('pid') or '-'}\n"
        f"Heartbeat: {health.get('heartbeat_at') or '-'}\n"
        f"Active task: {health.get('active_task_id') or '-'}\n"
        f"Active tasks: {health.get('active_task_count', 0)} / "
        f"{health.get('max_parallel_tasks', 1)}\n"
        f"Queued: {health.get('queued_count', 0)}"
    )


async def pilot_health(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    try:
        principal = _principal(update, service)
        report = service.get_system_health_report(principal=principal)
        maintenance = service.get_maintenance_state(principal=principal) or {"enabled": False}
    except AuthorizationDenied:
        await _deny(update)
        return
    attention = [
        item["name"] for item in report.get("checks", [])
        if item.get("status") == "attention"
    ]
    await _message(update).reply_text(
        f"Pilot health: {str(report.get('status') or 'unknown').upper()}\n"
        f"Maintenance: {'ON' if maintenance.get('enabled') else 'OFF'}\n"
        f"Warnings: {report.get('warning_count', 0)}\n"
        f"Operator attention: {', '.join(attention) or 'none'}\n"
        "Backup and restore remain CLI-only operator operations."
    )


async def issues(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    try:
        _require(
            service, _principal(update, service), Capability.ISSUES_READ,
            None, "issues", "all",
        )
    except AuthorizationDenied:
        await _deny(update)
        return
    records = service.list_issues()[:10]
    if not records:
        await _message(update).reply_text("Data/event delivery issue yok.")
        return
    lines = [
        f"{item['project']} | {item['record_type']} | {item['path']} | "
        f"{item['error'][:120]}"
        for item in records
    ]
    await _message(update).reply_text("⚠️ Data/event delivery issues:\n" + "\n".join(lines))


async def cancel_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _task_action(update, context, "cancel")


async def retry_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _task_action(update, context, "retry")


async def resume_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _task_action(update, context, "resume")


async def review_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    if not context.args:
        await _message(update).reply_text("Kullanım: /review <task_id>")
        return
    try:
        detail = service.find_task(context.args[0]).to_dict()
        principal = _principal(update, service)
        _require(
            service, principal, Capability.REVIEW_READ,
            detail["project"], "task", context.args[0],
        )
        if not service.can(
            principal, Capability.REVIEW_ADVISORY_READ, detail["project"]
        ):
            detail.pop("advisory_reviews", None)
    except AuthorizationDenied:
        await _deny(update)
        return
    except TaskNotFoundError:
        await _message(update).reply_text("❌ Task bulunamadı.")
        return
    await _message(update).reply_text(_format_task(detail))


async def publish_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    if not context.args:
        await _message(update).reply_text("Kullanım: /publishstatus <task_id>")
        return
    try:
        detail = service.find_task(context.args[0]).to_dict()
        _require(
            service, _principal(update, service), Capability.PUBLISH_READ,
            detail["project"], "task", context.args[0],
        )
    except AuthorizationDenied:
        await _deny(update)
        return
    except TaskNotFoundError:
        await _message(update).reply_text("❌ Task bulunamadı.")
        return
    publish = detail.get("publish") or {}
    if (
        not publish
        and detail.get("publish_status") == PUBLISH_NOT_APPLICABLE_READ_ONLY
    ):
        await _message(update).reply_text(
            f"Publish: {PUBLISH_NOT_APPLICABLE_READ_ONLY}\n"
            "Note: read-only task, nothing to publish"
        )
        return
    preflight = publish.get("preflight_result") or {}
    conflicts = preflight.get("conflicted_files") or []
    await _message(update).reply_text(
        f"Publish: {publish.get('status') or 'not proposed'}\n"
        f"ID: {publish.get('publish_id') or '-'}\n"
        f"Target: {publish.get('target_branch') or '-'}\n"
        f"Snapshot: {publish.get('snapshot_commit') or '-'}\n"
        f"Expected target: {publish.get('expected_target_head') or '-'}\n"
        f"Integration validation: {publish.get('integration_validation_id') or '-'}\n"
        f"Conflicts: {', '.join(str(item) for item in conflicts)[:500] or '-'}\n"
        f"Merge commit: {publish.get('merge_commit') or '-'}\n"
        f"Reason: {publish.get('failure_reason') or '-'}\n"
        "Publish authorization is available only through the Web/operator boundary."
    )


async def cleanup_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    project = (
        context.args[0]
        if context.args
        else context.application.bot_data.get("current_project")
    )
    if not project:
        await _message(update).reply_text("Kullanım: /cleanupstatus <project>")
        return
    try:
        candidates = service.discover_cleanup_candidates(
            project, principal=_principal(update, service)
        )
        plans, _ = service.list_cleanup_plans(
            project, principal=_principal(update, service)
        )
    except AuthorizationDenied:
        await _deny(update)
        return
    except ValueError as error:
        await _message(update).reply_text(f"⚠️ Cleanup durumu okunamadı: {error}")
        return
    eligible = sum(item.eligible for item in candidates)
    preserved = len(candidates) - eligible
    latest = plans[-1].status.value if plans else "none"
    await _message(update).reply_text(
        f"Cleanup {project}: eligible={eligible}, preserved={preserved}, "
        f"latest plan={latest}. Mutation yalnız Web/operator boundary üzerinden."
    )


async def plan_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    if not context.args:
        await _message(update).reply_text("Kullanım: /planstatus <goal-id>")
        return
    goal_id = context.args[0]
    principal = _principal(update, service)
    detail = None
    visible_projects = 0
    for project in service.list_projects():
        if not service.can(principal, Capability.PLAN_READ, project):
            continue
        visible_projects += 1
        try:
            detail = service.get_plan_details(
                project, goal_id, principal=principal
            )
            break
        except (FileNotFoundError, ValueError):
            continue
    if detail is None:
        if not visible_projects:
            await _deny(update)
        else:
            await _message(update).reply_text("❌ Goal bulunamadı.")
        return
    goal = detail["goal"]
    versions = detail.get("versions") or []
    latest = max(
        versions, key=lambda item: int(item.get("version") or 0), default={}
    )
    lines = [
        f"Goal: {goal['title']}",
        f"ID: {goal['goal_id']}",
        f"Project: {goal['project']}",
        f"Status: {goal['status']}",
        f"Approved version: {latest.get('version') or '-'}",
        f"Execution: {(latest.get('execution') or {}).get('status') or '-'}",
    ]
    for node in latest.get("nodes") or []:
        dependencies = ",".join(node.get("depends_on") or []) or "root"
        lines.append(
            f"- {node['node_key']}: {node.get('derived_status') or '-'} "
            f"(depends: {dependencies}; task: {node.get('task_id') or '-'})"
        )
    await _message(update).reply_text("\n".join(lines)[:3500])


async def plan_publish_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings): return
    if not context.args:
        await _message(update).reply_text("Kullanım: /planpublishstatus <goal-id>"); return
    goal_id=context.args[0]; principal=_principal(update,service); detail=None
    for project in service.list_projects():
        if not service.can(principal,Capability.PLAN_READ,project): continue
        try: detail=service.get_plan_details(project,goal_id,principal=principal); break
        except (FileNotFoundError,ValueError): continue
    if detail is None:
        await _message(update).reply_text("❌ Goal bulunamadı."); return
    integrations=detail.get("integrations") or []; publishes=detail.get("plan_publishes") or []
    latest_integration=integrations[-1] if integrations else {}; latest_publish=publishes[-1] if publishes else {}
    workspace=latest_integration.get("integration_workspace") or {}
    await _message(update).reply_text(
        f"Goal: {goal_id}\n"
        f"Integration: {latest_integration.get('status') or 'none'}\n"
        f"Integration ID: {latest_integration.get('integration_id') or '-'}\n"
        f"Commit: {latest_integration.get('integration_commit') or '-'}\n"
        f"Validation: {latest_integration.get('validation_id') or '-'}\n"
        f"Conflicts: {', '.join(workspace.get('conflicts') or [])[:500] or '-'}\n"
        f"Publish: {latest_publish.get('status') or 'none'}\n"
        f"Target: {latest_publish.get('target_branch') or '-'}\n"
        f"Expected head: {latest_publish.get('expected_target_head') or '-'}\n"
        f"Merge: {latest_publish.get('merge_commit') or '-'}\n"
        "Plan publish mutation is available only through the Web/operator boundary."
    )


async def snapshot_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    if not context.args:
        await _message(update).reply_text("Kullanım: /snapshot <task_id>")
        return
    try:
        detail = service.find_task(context.args[0])
        payload = detail.to_dict()
        workspace = payload.get("workspace") or {}
        result = service.snapshot_workspace(
            detail.state.project,
            workspace.get("workspace_id") or "",
            principal=_principal(update, service),
        )
    except AuthorizationDenied:
        await _deny(update)
        return
    except TaskNotFoundError:
        await _message(update).reply_text("❌ Task bulunamadı.")
        return
    except (ValueError, WorkspaceError, InvalidReviewTransition) as error:
        await _message(update).reply_text(f"⚠️ Snapshot uygulanamadı: {error}")
        return
    await _message(update).reply_text(
        f"✅ Snapshot: {result.commit[:12]} ({'created' if result.created else 'unchanged'})"
    )


async def accept_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _review_action(
        update, context, "accepted", reason_required=False,
        usage="Kullanım: /accept <task_id> [reason]\n"
              "Gerekçe isteğe bağlı, en fazla 2000 karakter.",
    )


async def rework_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _review_action(
        update, context, "rework_requested", reason_required=True,
        usage="Kullanım: /rework <task_id> <reason>",
    )


async def reject_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _review_action(
        update, context, "rejected", reason_required=True,
        usage="Kullanım: /reject <task_id> <reason>",
    )


async def _review_action(
    update, context, decision: str, *, reason_required: bool, usage: str
):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    minimum = 2 if reason_required else 1
    if len(context.args) < minimum:
        await _message(update).reply_text(usage)
        return
    try:
        detail = service.find_task(context.args[0])
        reason = " ".join(context.args[1:]) or None
        review = service.review_task(
            detail.state.project,
            detail.state.id,
            decision,
            principal=_principal(update, service),
            reason=reason,
        )
    except AuthorizationDenied:
        await _deny(update)
        return
    except TaskNotFoundError:
        await _message(update).reply_text("❌ Task bulunamadı.")
        return
    except (ValueError, InvalidReviewTransition) as error:
        await _message(update).reply_text(f"⚠️ Review uygulanamadı: {error}")
        return
    await _message(update).reply_text(
        f"✅ Review: {review.review_id} → {review.status.value}"
    )


async def _task_action(update, context, action: str):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    if not context.args:
        await _message(update).reply_text(f"Kullanım: /{action} <task_id>")
        return
    try:
        detail = service.find_task(context.args[0])
        operation = {
            "cancel": service.cancel_task,
            "retry": service.retry_task,
            "resume": service.resume_task,
        }[action]
        record = operation(
            detail.state.project,
            detail.state.id,
            principal=_principal(update, service),
        )
    except AuthorizationDenied:
        await _deny(update)
        return
    except TaskNotFoundError:
        await _message(update).reply_text("❌ Task bulunamadı.")
        return
    except InvalidTaskTransition as error:
        await _message(update).reply_text(f"⚠️ İşlem uygulanamadı: {error}")
        return
    await _message(update).reply_text(
        f"✅ {record.state.id}: {record.state.status.value}"
    )


async def set_project(update: Update, context: ContextTypes.DEFAULT_TYPE):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    if not context.args:
        current = context.application.bot_data.get("current_project") or "otomatik"
        await _message(update).reply_text(f"📌 Mevcut proje modu: {current}")
        return
    requested = " ".join(context.args)
    if requested.lower() in {"auto", "reset", "0"}:
        context.application.bot_data["current_project"] = None
        await _message(update).reply_text("✨ Proje modu otomatik olarak ayarlandı.")
        return
    project = generate_project_slug(requested)
    try:
        _require(
            service, _principal(update, service), Capability.TASK_SUBMIT,
            project, "project", project,
        )
        service.ensure_project(project)
    except AuthorizationDenied:
        await _deny(update)
        return
    context.application.bot_data["current_project"] = project
    await _message(update).reply_text(f"🎯 Aktif proje: `{project}`")


async def handle_media_and_task(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    caption = (
        _message(update).caption
        or _message(update).text
        or "Görsel/Dosya içeriğini incele ve gerekli kodu yaz."
    )
    asset_name: Optional[str] = None
    asset_content: Optional[bytes] = None
    telegram_file = None
    if _message(update).photo:
        telegram_file = await _message(update).photo[-1].get_file()
        asset_name = "photo.jpg"
    elif _message(update).document:
        # Non-None: the elif above just tested this attribute.
        document = cast(Document, _message(update).document)
        telegram_file = await document.get_file()
        asset_name = Path(document.file_name or "upload.bin").name
    if telegram_file:
        downloaded = await telegram_file.download_as_bytearray()
        asset_content = bytes(downloaded)
    project = context.application.bot_data.get("current_project")
    try:
        submission = service.submit_task(
            caption,
            principal=_principal(update, service),
            agent=settings.telegram_default_agent or service.agent_registry.default_agent,
            project_name=project,
            source="Telegram Remote Gateway",
            asset_name=asset_name,
            asset_content=asset_content,
        )
    except AuthorizationDenied:
        await _deny(update)
        return
    except (KeyError, ValueError) as error:
        await _message(update).reply_text(f"❌ Görev reddedildi: {error}")
        return
    await _message(update).reply_text(
        f"🎯 Proje: `{submission.project}`\n"
        f"📥 Görev alındı: `{submission.task_id}`\n"
        f"⏳ {submission.agent} için queued."
    )


async def analyze_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Submit a read-only task: research.perform never requires a workspace diff."""
    settings, service = _dependencies(context)
    if not _authorized(update, settings):
        return
    description = " ".join(context.args or ()).strip()
    if not description:
        await _message(update).reply_text(
            "Kullanım: /analyze <görev metni>\n"
            "Salt okuma görevi: dosya değiştirmez, yayınlanacak değişiklik üretmez."
        )
        return
    try:
        submission = service.submit_task(
            description,
            principal=_principal(update, service),
            agent=settings.telegram_default_agent or service.agent_registry.default_agent,
            project_name=context.application.bot_data.get("current_project"),
            source="Telegram Remote Gateway",
            required_capabilities=(READ_ONLY_TASK_CAPABILITY,),
        )
    except AuthorizationDenied:
        await _deny(update)
        return
    except (KeyError, ValueError) as error:
        await _message(update).reply_text(f"❌ Görev reddedildi: {error}")
        return
    await _message(update).reply_text(
        f"🎯 Proje: `{submission.project}`\n"
        f"🔎 Salt okuma görevi alındı: `{submission.task_id}`\n"
        f"⏳ {submission.agent} için queued."
    )


def _principal(update: Update, service: CoordinationService) -> Principal:
    if update.effective_user is None:
        service.authorization.require(ANONYMOUS_PRINCIPAL, Capability.TASK_READ)
        raise RuntimeError("Unreachable anonymous authorization state")
    return TelegramPrincipalResolver(service.authorization).resolve(
        update.effective_user.id
    )


def _require(
    service: CoordinationService,
    principal: Principal,
    capability: Capability,
    project: Optional[str],
    resource_type: str,
    resource_id: str,
) -> None:
    service.require_capability(
        principal,
        capability,
        project,
        resource_type=resource_type,
        resource_id=resource_id,
    )


async def _deny(update: Update) -> None:
    if update.message is not None:
        await _message(update).reply_text("Bu işlem için yetkiniz yok.")


NOTIFICATION_TASK_KEY = "notification_task"


async def _start_notifications(application: Application) -> None:
    """Start the #218 outbox poll next to the command handlers."""
    settings = application.bot_data["settings"]
    service = application.bot_data["coordination"]
    principal = TelegramPrincipalResolver(service.authorization).resolve(
        settings.allowed_user_id
    )
    ledger = NotificationLedger.for_projects_root(service.projects_root)

    async def send_text(text: str) -> None:
        await application.bot.send_message(chat_id=settings.allowed_user_id, text=text)

    application.bot_data[NOTIFICATION_TASK_KEY] = asyncio.create_task(
        notification_loop(service, principal, ledger, send_text)
    )


async def _stop_notifications(application: Application) -> None:
    task = application.bot_data.pop(NOTIFICATION_TASK_KEY, None)
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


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
    builder = ApplicationBuilder().token(selected_settings.telegram_token)
    if getattr(selected_settings, "telegram_notifications", False):
        builder = builder.post_init(_start_notifications).post_shutdown(
            _stop_notifications
        )
    application = builder.build()
    application.bot_data["settings"] = selected_settings
    application.bot_data["coordination"] = coordination
    application.bot_data["current_project"] = None
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("tasks", tasks))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("observe", observe_task))
    application.add_handler(CommandHandler("remote", remote_status))
    application.add_handler(CommandHandler("cancel", cancel_task))
    application.add_handler(CommandHandler("retry", retry_task))
    application.add_handler(CommandHandler("resume", resume_task))
    application.add_handler(CommandHandler("review", review_task))
    application.add_handler(CommandHandler("publishstatus", publish_status))
    application.add_handler(CommandHandler("cleanupstatus", cleanup_status))
    application.add_handler(CommandHandler("planstatus", plan_status))
    application.add_handler(CommandHandler("planpublishstatus", plan_publish_status))
    application.add_handler(CommandHandler("snapshot", snapshot_task))
    application.add_handler(CommandHandler("accept", accept_review))
    application.add_handler(CommandHandler("rework", rework_review))
    application.add_handler(CommandHandler("reject", reject_review))
    application.add_handler(CommandHandler("supervisor", supervisor_status))
    application.add_handler(CommandHandler("pilothealth", pilot_health))
    application.add_handler(CommandHandler("issues", issues))
    application.add_handler(CommandHandler("project", set_project))
    application.add_handler(CommandHandler("analyze", analyze_task))
    application.add_handler(
        MessageHandler(
            filters.PHOTO | filters.Document.ALL | filters.TEXT,
            handle_media_and_task,
        )
    )
    return application


def main() -> None:
    settings = Settings.from_environment()
    service = create_service(settings)
    application = build_application(settings=settings, service=service)
    print(f"🚀 Virtuoso Telegram Gateway Aktif [{platform.system()}]...")
    application.run_polling()


def _format_read_only_report(
    body: str, report: ReadOnlyReport, project: str, task_id: str
) -> str:
    """Report section that keeps ``body`` + section within the Telegram limit."""
    attempt = report.attempt
    live = f"/tasks/{project}/{task_id}/live"

    def fits(section: str) -> str:
        return section if utf16_units(body + section) <= TELEGRAM_MESSAGE_LIMIT else ""

    if not report.text:
        return fits(f"\n\n📄 Report (read-only, attempt {attempt}): (empty output)")
    header = f"\n\n📄 Report (read-only, attempt {attempt}, redacted):\n"
    total = len(report.text)
    if utf16_units(report.text) <= READ_ONLY_REPORT_TELEGRAM_LIMIT and fits(
        header + report.text
    ):
        return header + report.text

    def marker(shown: int) -> str:
        return f"\n… [truncated: {shown}/{total} chars shown. More: Web {live}]"

    # marker(total) is the longest marker: shown never exceeds total.
    budget = min(
        READ_ONLY_REPORT_TELEGRAM_LIMIT,
        TELEGRAM_MESSAGE_LIMIT - utf16_units(body + header + marker(total)),
    )
    if budget >= READ_ONLY_REPORT_TELEGRAM_MINIMUM:
        shown = bound_utf16(report.text, budget)
        return header + shown + marker(len(shown))
    return fits(
        f"\n\n📄 Report (read-only, attempt {attempt}): too long for Telegram; see Web {live}"
    )


def _format_last_error(raw: object) -> str:
    """Redact task error text whole before display slicing (#71)."""
    if not raw:
        return "-"
    return (redact_task_text(raw) or "-")[:500]


def _body_truncation_marker(project: object, task_id: object) -> str:
    return f"\n… [truncated. More: Web /tasks/{project}/{task_id}/live]"


def _truncate_field_utf16(value: str, limit: int) -> str:
    if utf16_units(value) <= limit:
        return value
    ellipsis = TELEGRAM_FIELD_ELLIPSIS
    budget = limit - utf16_units(ellipsis)
    if budget <= 0:
        return bound_utf16(ellipsis, limit)
    return bound_utf16(value, budget) + ellipsis


def _truncate_changed_files_utf16(changed: list, limit: int) -> str:
    if not changed:
        return "-"
    paths = [str(item) for item in changed]
    joined = ", ".join(paths)
    if utf16_units(joined) <= limit:
        return joined
    kept: list[str] = []
    for index, path in enumerate(paths):
        remaining = len(paths) - (index + 1)
        parts = [*kept, path]
        if remaining > 0:
            parts.append(f"… (+{remaining} more)")
        if utf16_units(", ".join(parts)) <= limit:
            kept.append(path)
        else:
            break
    if kept:
        remaining = len(paths) - len(kept)
        if remaining > 0:
            return ", ".join([*kept, f"… (+{remaining} more)"])
        return ", ".join(kept)
    return _truncate_field_utf16(joined, limit)


def _bound_body_utf16(
    body: str,
    marker: str,
    *,
    limit: int = TELEGRAM_MESSAGE_LIMIT,
) -> str:
    if utf16_units(body) <= limit:
        return body
    chosen = marker if utf16_units(marker) < limit else TELEGRAM_TRUNCATED_FALLBACK
    budget = limit - utf16_units(chosen)
    if budget <= 0:
        return bound_utf16(chosen, limit)
    return bound_utf16(body, budget) + chosen


def _render_task_body(task, *, field_limit: Optional[int] = None) -> str:
    workspace = task.get("workspace") or {}
    changed = workspace.get("changed_files") or []
    validation = task.get("validation") or {}
    validation_checks = ", ".join(
        f"{item.get('name', '?')}={item.get('status', '?')}"
        for item in validation.get("checks") or []
    ) or "no checks ran"
    review = task.get("review") or {}
    publish = task.get("publish") or {}
    routing = task.get("routing") or {}
    resolution = task.get("requirement_resolution") or {}
    suggestions = task.get("requirement_suggestions") or []
    latest_suggestion = suggestions[-1] if suggestions else {}
    advisory_reviews = task.get("advisory_reviews") or []
    latest_advisory = advisory_reviews[-1] if advisory_reviews else {}
    reviewer_routing = task.get("reviewer_routing") or {}

    routing_reason = str(routing.get("reason") or "-")
    product_files = ", ".join(changed) or "-"
    validation_summary = str(validation.get("summary") or "-")
    review_reason = str(review.get("reason") or "-")
    reviewer_routing_reason = str(reviewer_routing.get("reason") or "-")
    last_error = _format_last_error(task.get("last_error"))

    if field_limit is not None:
        routing_reason = _truncate_field_utf16(routing_reason, field_limit)
        product_files = _truncate_changed_files_utf16(changed, field_limit)
        validation_summary = _truncate_field_utf16(validation_summary, field_limit)
        validation_checks = _truncate_field_utf16(validation_checks, field_limit)
        review_reason = _truncate_field_utf16(review_reason, field_limit)
        reviewer_routing_reason = _truncate_field_utf16(
            reviewer_routing_reason, field_limit
        )
        last_error = _truncate_field_utf16(last_error, field_limit)

    publish_line = (
        "Publish: not applicable (read-only task, nothing to publish)\n"
        if not publish
        and task.get("publish_status") == PUBLISH_NOT_APPLICABLE_READ_ONLY
        else (
            f"Publish: {publish.get('status') or 'not proposed'} → "
            f"{publish.get('target_branch') or '-'}\n"
        )
    )
    return (
        f"Task: {task['id']}\n"
        f"Project: {task['project']}\n"
        f"Status: {task['status']}\n"
        f"Routing: {task.get('routing_mode') or '-'} · requested "
        f"{task.get('requested_agent') or '-'}\n"
        f"Selected/Current: {task.get('selected_agent') or '-'} / "
        f"{task.get('current_agent') or '-'}\n"
        f"Routing reason: {routing_reason}\n"
        f"Requirements: {', '.join(resolution.get('required_capabilities') or []) or 'code.modify (default)'}\n"
        f"Preferred: {', '.join(resolution.get('preferred_capabilities') or []) or '-'}\n"
        f"Policy: {resolution.get('policy_fingerprint') or 'none'}\n"
        f"Goal / plan node: {task.get('goal_id') or '-'} / "
        f"{task.get('plan_node_id') or '-'}\n"
        f"Dependency state: {task.get('dependency_state') or '-'}\n"
        f"Advisory suggestion: {latest_suggestion.get('status') or 'none'} · "
        f"{latest_suggestion.get('suggested_task_kind') or '-'} · "
        f"{float(latest_suggestion.get('confidence') or 0.0) * 100:.0f}%\n"
        f"Attempts/Retries: {task.get('attempt_count', 0)} / "
        f"{task.get('retry_count', 0)}\n"
        f"PID: {task.get('active_pid') or '-'}\n"
        f"Heartbeat: {task.get('last_heartbeat') or '-'}\n"
        f"Workspace: {workspace.get('workspace_id') or '-'}\n"
        f"Branch: {workspace.get('branch') or '-'}\n"
        f"Workspace status: {workspace.get('status') or '-'}\n"
        f"Changes: {len(changed)} files, +{workspace.get('insertions', 0)} "
        f"-{workspace.get('deletions', 0)}\n"
        f"Product files: {product_files} "
        "(generated runtime artifacts excluded)\n"
        f"Validation: {validation.get('status') or '-'} · "
        f"{validation_summary}\n"
        f"Validation checks: {validation_checks}\n"
        f"Review: {review.get('status') or 'not reviewed'}\n"
        f"Review reason: {review_reason}\n"
        f"AI review: {latest_advisory.get('effective_status') or 'none'} · "
        f"{latest_advisory.get('verdict') or '-'} · "
        f"{float(latest_advisory.get('confidence') or 0.0) * 100:.0f}% · "
        f"{len(latest_advisory.get('findings') or [])} findings\n"
        f"AI reviewer routing: {reviewer_routing.get('mode') or '-'} · "
        f"{reviewer_routing.get('selected_reviewer') or '-'} · "
        f"{reviewer_routing_reason}\n"
        f"Snapshot: {workspace.get('snapshot_commit') or '-'}\n"
        f"Artifacts: {int(task.get('artifact_count') or 0)} · incoming handoffs: "
        f"{int(task.get('incoming_artifact_count') or 0)}\n"
        f"Delegations: {int(task.get('delegation_proposal_count') or 0)} · active specialists: "
        f"{int(task.get('active_specialist_count') or 0)}\n"
        f"Publish-ready: {'yes' if task.get('publish_ready') else 'no'}\n"
        f"{publish_line}"
        f"Last error: {last_error}"
    )


def _format_task(task) -> str:
    body = _render_task_body(task)
    if utf16_units(body) <= TELEGRAM_MESSAGE_LIMIT:
        return body
    bounded = _render_task_body(task, field_limit=TELEGRAM_STATUS_FIELD_LIMIT)
    if utf16_units(bounded) <= TELEGRAM_MESSAGE_LIMIT:
        return bounded
    marker = _body_truncation_marker(
        task.get("project") or "-", task.get("id") or "-"
    )
    return _bound_body_utf16(bounded, marker)
