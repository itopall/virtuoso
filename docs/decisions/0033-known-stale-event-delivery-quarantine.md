# ADR 0033: Known stale `event_delivery` quarantine record is kept

Status: **Accepted (operator exception)**, 2026-11-30. Coordination task
`Q07-VIRTUOSO-QUARANTINE` (Phase 25 final report §7 item 6).

## Context

- The live store (`~/.local/share/virtuoso/projects/.virtuoso/issues.json`)
  holds one record. It has been unchanged since 2026-11-17 21:00 (sha256
  `f4893ec614f8…`):
  - `issue_2217b5fea95646e991eb5c98e0cd41df`
  - `record_type` `event_delivery`, project `mini-stok-yonetim-sistemi`
  - error `Timed out waiting for lock: …/locks/task-task_872ba3a4….lock`
  - first seen 2026-11-17T17:00:55Z, last seen 18:00:28Z
- Inspected on 2026-11-30, read-only:
  - The project's only outbox event (`event_f4d3f947…`, `task.failed`) was
    delivered on 2026-11-15T18:32:30Z. `critical_handlers_completed` is true
    and there is no error.
  - The task behind the lock ended `failed` on 2026-11-15.
  - The lock file no longer exists.
  - The timeout has not recurred since 2026-11-17.
  - What held the lock that day is not recorded.
- `quarantine` is a critical readiness check (`PilotOperationsService.CRITICAL_HEALTH_CHECKS`).
  Health counts every visible issue. As long as the record exists, health is
  `operator_attention` and readiness is `not_ready`.
- No supported path removes or resolves this record type:
  - `RuntimeStore.record_issue` only adds or updates records.
  - Acknowledge covers only `artifact_*` issues.
  - Retry covers only ambiguous filesystem and policy operations.

## Decision

1. The record is **stale and harmless**. It is kept as is: no hand edit or
   deletion of `issues.json`, because that would bypass the store and leave
   no audit event.
2. While `issues.json` still matches sha256 `f4893ec614f8…` and holds only
   this issue, health `operator_attention` and readiness `not_ready` from the
   `quarantine` check are **expected** on this host.
3. Any other quarantine record, or a change to this one (new `last_seen_at`
   or a different hash), is a real finding and needs inspection.

## Follow-up (issue #98)

- Operators can now resolve a non-artifact runtime issue:
  `scripts/resolve_runtime_issue.py <issue_id> --reason "…"` or
  `POST /issues/{issue_id}/resolve` (capability `quarantine.acknowledge`,
  reason required). The record is kept with `resolved_at`, `resolved_by`,
  `resolution_reason`; an audit event `runtime.issue_resolved` is written;
  health and the dashboard count only open issues; a recurrence reopens it.
- Decision item 1 (keep as is) holds until the operator resolves the record
  with this path after deploy.

## Consequences

- Closing the record properly needs a code change, done as a separate task
  with its own PR and tests. That change would add an operator
  acknowledge/resolve action for non-artifact issues, record it as an audit
  event, and make health ignore resolved stale issues.
- Together with ADR 0032, this documents both current causes of readiness
  `not_ready` on the desktop host.
