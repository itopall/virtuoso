"""Bounded, redacted report of a succeeded read-only task's latest attempt (#68).

Agent runs do not bound stdout (no ``max_stdout_bytes`` on execution), so the
report is a leading window of it, bounded by ``ConservativeContextRedactor``'s
redact-then-bound rule (#72): stdout within the window is redacted whole and
never cut; longer stdout is scanned ``REDACTION_OVERSCAN_CHARS`` past the window
and, fail-closed, that much is dropped from the end of the redacted text before
it is cut to the window (#81). Without the drop, a secret cut at the window end
could slide inside the display limits (Telegram, Web) once earlier markers have
shortened the text. Another ``ContextRedactor`` must keep the same rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

from virtuoso.agents.capabilities import requires_workspace_mutation
from virtuoso.core.models import RunStatus, TaskStatus
from virtuoso.core.redaction import ConservativeContextRedactor, ContextRedactor

REDACTION_WINDOW_CHARS = 262_144
PUBLISH_NOT_APPLICABLE_READ_ONLY = "publish_not_applicable_read_only"


@dataclass(frozen=True)
class ReadOnlyReport:
    attempt: int
    # Redacted, bounded leading window of the attempt's stdout; surfaces bound it
    # further for display.
    text: str


def _succeeded_read_only_run(
    state: Any,
    runs: Sequence[Any],
    requirement_resolutions: Sequence[Any],
    *,
    run_issues: Sequence[Any] = (),
    requirement_issues: Sequence[Any] = (),
    expected_attempt: Optional[int] = None,
) -> Optional[Any]:
    """Return the latest succeeded read-only run if all fail-closed checks hold."""
    if state.status != TaskStatus.SUCCEEDED:
        return None
    if run_issues or requirement_issues:
        return None
    latest = max(runs, key=lambda run: run.attempt, default=None)
    if (
        latest is None
        or latest.attempt != state.attempt
        or latest.status != RunStatus.SUCCEEDED
    ):
        return None
    if expected_attempt is not None and latest.attempt != expected_attempt:
        return None
    evidence = latest.completion_evidence
    if not isinstance(evidence, Mapping) or evidence.get("mutation_required") is not False:
        return None
    if not requirement_resolutions:
        return None
    required = requirement_resolutions[-1].required_capabilities
    if not required or requires_workspace_mutation(required):
        return None
    return latest


def read_only_report_attempt(details: Any) -> Optional[int]:
    """Attempt whose stdout may be shown, or None. Fail-closed: every check must hold."""
    run = _succeeded_read_only_run(
        details.state,
        details.runs,
        details.requirement_resolutions,
        run_issues=getattr(details, "run_issues", ()),
        requirement_issues=getattr(details, "requirement_issues", ()),
    )
    return run.attempt if run is not None else None


def is_read_only_no_changes(
    state: Any,
    runs: Sequence[Any],
    requirement_resolutions: Sequence[Any],
    workspace: Any,
    *,
    run_issues: Sequence[Any] = (),
    requirement_issues: Sequence[Any] = (),
) -> bool:
    """True iff the task is definitively a succeeded read-only task with no workspace changes."""
    if workspace is None:
        return False
    run = _succeeded_read_only_run(
        state,
        runs,
        requirement_resolutions,
        run_issues=run_issues,
        requirement_issues=requirement_issues,
        expected_attempt=workspace.attempt,
    )
    if run is None:
        return False
    evidence = run.completion_evidence
    if (
        not isinstance(evidence, Mapping)
        or evidence.get("workspace_effect") != "no_changes"
        or evidence.get("effective_outcome") != "completed"
        or evidence.get("process_success") is not True
    ):
        return False
    if (
        not workspace.snapshot_commit
        or workspace.snapshot_commit != workspace.base_revision
    ):
        return False
    if workspace.changed_files or workspace.insertions != 0 or workspace.deletions != 0:
        return False
    return True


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
    if not stdout:
        return ReadOnlyReport(attempt, "")
    redactor = redactor or ConservativeContextRedactor()
    return ReadOnlyReport(
        attempt, redactor.redact_text(stdout, max_chars=REDACTION_WINDOW_CHARS)
    )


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
