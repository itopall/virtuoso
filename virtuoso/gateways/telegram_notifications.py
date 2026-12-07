"""Telegram notifications for events that need the operator (#218).

The gateway polls the durable project outboxes; the supervisor and the outbox
delivery path never call Telegram. Each notified event is claimed in a small
ledger under ``<projects root>/.virtuoso/telegram-notifications`` before it is
sent, so one event produces at most one message:

* the first poll writes ``cursor.json`` with the current time, and only events
  created after it are notified, so turning the feature on (or losing the
  ledger) never sends the backlog;
* a claim is an atomically created ``<event_id>.json``; a send that raises is
  recorded as ``failed`` and retried on later polls up to
  ``MAX_SEND_ATTEMPTS`` times;
* a crash between sending and recording leaves the claim as ``claimed``, which
  is never resent: a lost message is preferred over a duplicate.

Only one gateway process may poll with one bot token (Telegram rejects a
second ``getUpdates`` consumer), so the ledger needs no cross-process lock.
Message text holds identifiers and short status fields only, redacted and
bounded; task prompts, logs and diffs are never sent.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from virtuoso.core.authorization import Capability, Principal
from virtuoso.core.task_redaction import redact_task_text
from virtuoso.storage.filesystem import atomic_create_json, atomic_write_json
from virtuoso.storage.outbox import EVENT_ID_PATTERN, OutboxRecord, OutboxStore
from virtuoso.storage.project_store import ProjectBoundaryError, ProjectStore

LOGGER = logging.getLogger("virtuoso.telegram.notifications")

POLL_SECONDS = 30.0
MAX_SEND_ATTEMPTS = 5
MAX_PER_POLL = 20
FIELD_LIMIT = 120
LEDGER_DIRECTORY = "telegram-notifications"
CURSOR_FILE = "cursor.json"

NOTIFIED_EVENTS = frozenset(
    {
        "task.completed",
        "task.failed",
        "plan.blocked",
        "plan.integration_failed",
        "plan.publish_failed",
    }
)

SendText = Callable[[str], Awaitable[Any]]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _field(value: Any) -> str:
    if value is None or value == "":
        return "-"
    text = redact_task_text(str(value)) or "[redacted]"
    text = " ".join(text.split())
    if len(text) > FIELD_LIMIT:
        text = text[: FIELD_LIMIT - 1] + "…"
    return text


def format_notification(record: OutboxRecord) -> str:
    """Short, redacted message for one notified outbox event."""
    project = _field(record.project)
    payload = record.payload if isinstance(record.payload, dict) else {}
    name = record.event_name
    if name == "task.completed":
        task_id = _field(record.task_id)
        return "\n".join(
            [
                "✅ Görev tamamlandı: doğrulama ve karar için bak",
                f"Proje: {project}",
                f"Görev: {task_id}",
                f"Ajan: {_field(record.agent)} · deneme {_field(payload.get('attempt'))}",
                f"/review {task_id}",
                f"/status {task_id}",
            ]
        )
    if name == "task.failed":
        task_id = _field(record.task_id)
        return "\n".join(
            [
                "❌ Görev başarısız",
                f"Proje: {project}",
                f"Görev: {task_id}",
                f"Ajan: {_field(record.agent)} · deneme {_field(payload.get('attempt'))}",
                f"Durum: {_field(payload.get('status'))} · hata: {_field(payload.get('error_type'))}",
                f"/status {task_id}",
                f"/retry {task_id}",
            ]
        )
    goal_id = _field(payload.get("goal_id") or record.task_id)
    title = {
        "plan.blocked": "⛔ Plan engellendi",
        "plan.integration_failed": "⚠️ Plan entegrasyonu başarısız",
        "plan.publish_failed": "⚠️ Plan publish başarısız",
    }.get(name, f"ℹ️ {_field(name)}")
    return "\n".join(
        [
            title,
            f"Proje: {project}",
            f"Hedef: {goal_id}",
            f"Sonuç: {_field(payload.get('result') or payload.get('reason'))}",
            f"/planstatus {goal_id}",
        ]
    )


@dataclass(frozen=True)
class PendingNotification:
    event_id: str
    project: str
    created_at: datetime
    text: str


class NotificationLedger:
    """Claim records for notified events and the first-run cursor."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    @classmethod
    def for_projects_root(cls, projects_root: Path) -> "NotificationLedger":
        return cls(Path(projects_root) / ".virtuoso" / LEDGER_DIRECTORY)

    def cursor(self) -> datetime:
        """Notify only events created at or after this time."""
        path = self.root / CURSOR_FILE
        self.root.mkdir(parents=True, exist_ok=True)
        atomic_create_json(path, {"schema_version": 1, "since": _utc_now().isoformat()})
        payload = self._read(path)
        since = _parse_time(payload.get("since")) if payload else None
        if since is None:
            # A damaged cursor must not turn into "send everything".
            since = _utc_now()
            atomic_write_json(path, {"schema_version": 1, "since": since.isoformat()})
        return since

    def is_settled(self, event_id: str) -> bool:
        """True when the event needs no (further) send attempt."""
        payload = self._read(self._path(event_id))
        if payload is None:
            return False
        if payload.get("status") != "failed":
            return True
        return int(payload.get("attempts") or 0) >= MAX_SEND_ATTEMPTS

    def claim(self, event_id: str) -> bool:
        path = self._path(event_id)
        self.root.mkdir(parents=True, exist_ok=True)
        record = {
            "schema_version": 1,
            "event_id": event_id,
            "status": "claimed",
            "attempts": 1,
            "updated_at": _utc_now().isoformat(),
        }
        if atomic_create_json(path, record):
            return True
        existing = self._read(path)
        if existing is None or existing.get("status") != "failed":
            return False
        attempts = int(existing.get("attempts") or 0)
        if attempts >= MAX_SEND_ATTEMPTS:
            return False
        record["attempts"] = attempts + 1
        atomic_write_json(path, record)
        return True

    def mark_sent(self, event_id: str) -> None:
        self._update(event_id, "sent", None)

    def mark_failed(self, event_id: str, error: BaseException) -> None:
        # Only the exception class: its text may echo the request or a token.
        self._update(event_id, "failed", error.__class__.__name__)

    def _update(self, event_id: str, status: str, error: Optional[str]) -> None:
        path = self._path(event_id)
        payload = self._read(path) or {"schema_version": 1, "event_id": event_id, "attempts": 1}
        payload["status"] = status
        payload["updated_at"] = _utc_now().isoformat()
        if error is None:
            payload.pop("last_error", None)
        else:
            payload["last_error"] = error
        atomic_write_json(path, payload)

    def _path(self, event_id: str) -> Path:
        if not EVENT_ID_PATTERN.match(event_id):
            raise ValueError("Invalid outbox event id")
        return self.root / f"{event_id}.json"

    @staticmethod
    def _read(path: Path) -> Optional[Dict[str, Any]]:
        try:
            with path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            LOGGER.warning("Unreadable notification ledger record: %s", path.name)
            return {"status": "unreadable"}
        return payload if isinstance(payload, dict) else {"status": "unreadable"}


def collect_pending(service: Any, principal: Principal, ledger: NotificationLedger) -> List[PendingNotification]:
    """Notified events the principal may read that have not been settled."""
    since = ledger.cursor()
    pending: List[PendingNotification] = []
    for project in service.list_projects():
        try:
            if not service.can(principal, Capability.TASK_READ, project):
                continue
            store = OutboxStore(ProjectStore.from_name(service.projects_root, project))
            records = store.scan()[0]
        except (OSError, ProjectBoundaryError, ValueError):
            LOGGER.warning("Outbox scan failed for a project; skipped this poll")
            continue
        for record in records:
            if record.event_name not in NOTIFIED_EVENTS:
                continue
            created = _parse_time(record.created_at)
            if created is None or created < since:
                continue
            if not EVENT_ID_PATTERN.match(record.event_id) or ledger.is_settled(record.event_id):
                continue
            pending.append(
                PendingNotification(record.event_id, project, created, format_notification(record))
            )
    pending.sort(key=lambda item: item.created_at)
    return pending[:MAX_PER_POLL]


async def notify_once(
    service: Any,
    principal: Principal,
    ledger: NotificationLedger,
    send_text: SendText,
) -> int:
    """One poll: send each pending notification at most once. Returns sends."""
    pending = await asyncio.to_thread(collect_pending, service, principal, ledger)
    sent = 0
    for item in pending:
        if not await asyncio.to_thread(ledger.claim, item.event_id):
            continue
        try:
            await send_text(item.text)
        except Exception as error:  # noqa: BLE001 - a send failure must not stop the loop
            LOGGER.warning("Telegram notification send failed: %s", error.__class__.__name__)
            await asyncio.to_thread(ledger.mark_failed, item.event_id, error)
            continue
        await asyncio.to_thread(ledger.mark_sent, item.event_id)
        sent += 1
    return sent


async def notification_loop(
    service: Any,
    principal: Principal,
    ledger: NotificationLedger,
    send_text: SendText,
    *,
    interval: float = POLL_SECONDS,
) -> None:
    """Poll until cancelled; a failed poll is logged and retried next interval."""
    while True:
        try:
            await notify_once(service, principal, ledger, send_text)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - keep the gateway serving commands
            LOGGER.warning("Telegram notification poll failed: %s", error.__class__.__name__)
        await asyncio.sleep(interval)
