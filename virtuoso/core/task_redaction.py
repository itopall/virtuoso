"""Display-time redaction of task result/error text (#70).

Stored task records stay raw; only what a view shows is redacted. Each value is
redacted whole (``max_chars=len(value)``) so ``redact_text`` never truncates
before matching; any display bound is applied by the caller afterwards.
"""

import logging
from typing import Any, Mapping, Optional

from virtuoso.core.redaction import ConservativeContextRedactor, ContextRedactor

LOGGER = logging.getLogger(__name__)

TASK_TEXT_FIELDS = ("result", "error", "last_error_message", "last_error")
WORKSPACE_TEXT_FIELDS = ("last_error",)
TASK_REDACTION_FAILED = "[REDACTED: redaction failed]"

_DEFAULT_REDACTOR = ConservativeContextRedactor()


def redact_task_text(
    value: Any, *, redactor: Optional[ContextRedactor] = None
) -> Optional[str]:
    """Redact one task text value; fail closed without logging the value."""
    if value is None or value == "":
        return value
    text = str(value)
    try:
        return (redactor or _DEFAULT_REDACTOR).redact_text(text, max_chars=len(text))
    except Exception:
        # Only the length is logged: the value and the exception text may hold secrets.
        LOGGER.warning(
            "Task text redaction failed; value withheld (length=%d)", len(text)
        )
        return TASK_REDACTION_FAILED


def redact_task_fields(
    payload: Mapping[str, Any], *, redactor: Optional[ContextRedactor] = None
) -> dict:
    """Return a shallow copy with only ``TASK_TEXT_FIELDS`` redacted."""
    output = dict(payload)
    for key in TASK_TEXT_FIELDS:
        if key in output:
            output[key] = redact_task_text(output[key], redactor=redactor)
    return output


def redact_workspace_fields(
    payload: Mapping[str, Any], *, redactor: Optional[ContextRedactor] = None
) -> dict:
    """Return a shallow copy with only ``WORKSPACE_TEXT_FIELDS`` redacted (#75)."""
    output = dict(payload)
    for key in WORKSPACE_TEXT_FIELDS:
        if key in output:
            output[key] = redact_task_text(output[key], redactor=redactor)
    return output
