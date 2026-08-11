"""In-process event dispatch with explicit failure isolation."""

import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from .models import Event


LOGGER = logging.getLogger(__name__)
EventHandler = Callable[[Event], Any]


class EventDispatchError(RuntimeError):
    pass


@dataclass(frozen=True)
class HandlerRegistration:
    handler: EventHandler
    name: str
    critical: bool = False


@dataclass(frozen=True)
class HandlerResult:
    handler: str
    success: bool
    value: Any = None
    error: Optional[str] = None


class EventDispatcher:
    def __init__(self) -> None:
        self._handlers: Dict[str, List[HandlerRegistration]] = {}

    def subscribe(
        self,
        event_name: str,
        handler: EventHandler,
        *,
        critical: bool = False,
        name: Optional[str] = None,
    ) -> None:
        registration = HandlerRegistration(
            handler=handler,
            name=name or getattr(handler, "__name__", handler.__class__.__name__),
            critical=critical,
        )
        self._handlers.setdefault(event_name, []).append(registration)

    def emit(self, event: Event) -> List[HandlerResult]:
        results: List[HandlerResult] = []
        for registration in tuple(self._handlers.get(event.name, ())):
            try:
                value = registration.handler(event)
                results.append(HandlerResult(registration.name, True, value=value))
            except Exception as error:
                LOGGER.exception(
                    "Event handler %s failed for %s", registration.name, event.name
                )
                results.append(
                    HandlerResult(registration.name, False, error=str(error))
                )
                if registration.critical:
                    raise EventDispatchError(
                        f"Critical handler {registration.name} failed for {event.name}"
                    ) from error
        return results


PROJECT_CREATED = "project.created"
TASK_CREATED = "task.created"
TASK_STARTED = "task.started"
TASK_FAILED = "task.failed"
TASK_COMPLETED = "task.completed"
TASK_CANCEL_REQUESTED = "task.cancel_requested"
TASK_CANCELLED = "task.cancelled"
TASK_RETRY_SCHEDULED = "task.retry_scheduled"
TASK_RETRIED = "task.retried"
TASK_RESUMED = "task.resumed"
TASK_ORPHANED = "task.orphaned"
TASK_RECOVERED = "task.recovered"
HANDOFF_CREATED = "handoff.created"
