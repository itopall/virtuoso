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


HandlerFailureRecorder = Callable[[Event, str, BaseException], None]


class EventDispatcher:
    def __init__(self, on_handler_failure: Optional[HandlerFailureRecorder] = None) -> None:
        self._handlers: Dict[str, List[HandlerRegistration]] = {}
        # Called for every failed handler so the failure survives the process
        # log; it must never turn a noncritical failure into a critical one.
        self._on_handler_failure = on_handler_failure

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
        results = self.emit_critical(event)
        results.extend(self.emit_noncritical(event))
        return results

    def emit_critical(self, event: Event) -> List[HandlerResult]:
        return self._emit(event, critical=True)

    def emit_noncritical(self, event: Event) -> List[HandlerResult]:
        return self._emit(event, critical=False)

    def _emit(self, event: Event, *, critical: bool) -> List[HandlerResult]:
        results: List[HandlerResult] = []
        for registration in tuple(self._handlers.get(event.name, ())):
            if registration.critical != critical:
                continue
            try:
                value = registration.handler(event)
                results.append(HandlerResult(registration.name, True, value=value))
            except Exception as error:
                LOGGER.exception(
                    "Event handler %s failed for %s", registration.name, event.name
                )
                if self._on_handler_failure is not None:
                    try:
                        self._on_handler_failure(event, registration.name, error)
                    except Exception:
                        LOGGER.exception(
                            "Could not record failure of handler %s", registration.name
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
EVENT_HANDLER_FAILED = "event.handler_failed"
VALIDATION_STARTED = "validation.started"
VALIDATION_PASSED = "validation.passed"
VALIDATION_FAILED = "validation.failed"
REVIEW_CREATED = "review.created"
REVIEW_ACCEPTED = "review.accepted"
REVIEW_REWORK_REQUESTED = "review.rework_requested"
REVIEW_REJECTED = "review.rejected"
WORKSPACE_SNAPSHOTTED = "workspace.snapshotted"
PUBLISH_PROPOSED = "publish.proposed"
PUBLISH_PREFLIGHT_PASSED = "publish.preflight_passed"
PUBLISH_CONFLICTED = "publish.conflicted"
PUBLISH_VALIDATION_FAILED = "publish.validation_failed"
PUBLISH_READY = "publish.ready"
PUBLISH_AUTHORIZED = "publish.authorized"
PUBLISH_COMPLETED = "publish.completed"
PUBLISH_FAILED = "publish.failed"
AUTHORIZATION_DENIED = "authorization.denied"
CLEANUP_PLAN_CREATED = "cleanup.plan_created"
CLEANUP_AUTHORIZED = "cleanup.authorized"
CLEANUP_COMPLETED = "cleanup.completed"
CLEANUP_FAILED = "cleanup.failed"
ROUTING_SELECTED = "routing.selected"
ROUTING_FAILED = "routing.failed"
REQUIREMENTS_RESOLVED = "requirements.resolved"
REQUIREMENTS_FAILED = "requirements.failed"
TASK_REQUIREMENTS_AMENDED = "task.requirements_amended"
REQUIREMENT_SUGGESTION_GENERATED = "requirements.suggestion_generated"
REQUIREMENT_SUGGESTION_FAILED = "requirements.suggestion_failed"
REQUIREMENT_SUGGESTION_ACCEPTED = "requirements.suggestion_accepted"
REQUIREMENT_SUGGESTION_MODIFIED = "requirements.suggestion_modified"
REQUIREMENT_SUGGESTION_REJECTED = "requirements.suggestion_rejected"
REVIEW_ADVISORY_STARTED = "review.advisory_started"
REVIEW_ADVISORY_GENERATED = "review.advisory_generated"
REVIEW_ADVISORY_FAILED = "review.advisory_failed"
REVIEW_ROUTING_SELECTED = "review.routing_selected"
REVIEW_ROUTING_FAILED = "review.routing_failed"
REMOTE_DELIVERY_PROPOSED = "remote.delivery_proposed"
REMOTE_DELIVERY_READY = "remote.delivery_ready"
REMOTE_DELIVERY_PUSHED = "remote.delivery_pushed"
REMOTE_DELIVERY_FAILED = "remote.delivery_failed"
REMOTE_PR_PROPOSED = "remote.pr_proposed"
REMOTE_PR_CREATED = "remote.pr_created"
REMOTE_PR_FAILED = "remote.pr_failed"
REMOTE_PR_STATE_OBSERVED = "remote.pr_state_observed"
