"""Bounded, redacted report of a succeeded read-only task's latest attempt (#68).

Agent runs do not bound stdout (no ``max_stdout_bytes`` on execution), so only a
leading window is redacted. The window is redacted whole *before* any display
bound is applied: cutting first could leave a secret fragment its pattern no
longer matches. Display limits (Telegram, Web) are far below the window.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from virtuoso.agents.capabilities import requires_workspace_mutation
from virtuoso.core.models import RunStatus, TaskStatus
from virtuoso.core.redaction import ConservativeContextRedactor, ContextRedactor

REDACTION_WINDOW_CHARS = 262_144


@dataclass(frozen=True)
class ReadOnlyReport:
    attempt: int
    # Redacted leading window of the attempt's stdout; surfaces bound it further.
    text: str


def read_only_report_attempt(details: Any) -> Optional[int]:
    """Attempt whose stdout may be shown, or None. Fail-closed: every check must hold."""
    state = details.state
    if state.status != TaskStatus.SUCCEEDED:
        return None
    latest = max(details.runs, key=lambda run: run.attempt, default=None)
    if (
        latest is None
        or latest.attempt != state.attempt
        or latest.status != RunStatus.SUCCEEDED
    ):
        return None
    evidence = latest.completion_evidence
    if not isinstance(evidence, Mapping) or evidence.get("mutation_required") is not False:
        return None
    if not details.requirement_resolutions:
        return None
    required = details.requirement_resolutions[-1].required_capabilities
    if not required or requires_workspace_mutation(required):
        return None
    return latest.attempt


def build_read_only_report(
    payload: Mapping[str, Any],
    attempt: int,
    *,
    redactor: Optional[ContextRedactor] = None,
) -> Optional[ReadOnlyReport]:
    if payload.get("attempt") != attempt or payload.get("success") is not True:
        return None
    stdout = payload.get("stdout")
    if not isinstance(stdout, str):
        return None
    window = stdout[:REDACTION_WINDOW_CHARS]
    if not window:
        return ReadOnlyReport(attempt, "")
    redactor = redactor or ConservativeContextRedactor()
    return ReadOnlyReport(attempt, redactor.redact_text(window, max_chars=len(window)))


def utf16_units(text: str) -> int:
    """Length as Telegram counts it (UTF-16 code units)."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def bound_utf16(text: str, limit: int) -> str:
    """Longest prefix of ``text`` within ``limit`` UTF-16 units; never splits a pair."""
    if utf16_units(text) <= limit:
        return text
    used = 0
    for index, char in enumerate(text):
        used += 2 if ord(char) > 0xFFFF else 1
        if used > limit:
            return text[:index]
    return text
