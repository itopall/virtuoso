# ADR 0007: Independent supervisor lease and takeover

## Context

The persisted supervisor previously ran inside a gateway lifecycle and used a
plain projects-root lock. Gateway shutdown could therefore stop execution, a
crashed owner could leave no renewable health proof, PID reuse could be mistaken
for a live child, and malformed task/run state was silently skipped.

## Decision

Run supervision through the explicit `python -m virtuoso.supervisor` entrypoint.
Web and Telegram only mutate/read durable task state. Protect one active worker
with a renewable, token-owned projects-root lease. Additional supervisors remain
standby and atomically take over only after expiry. Persist operational health,
audit, and data issues under `<projects-root>/.virtuoso/`, separate from project
`.ai` history.

## Why independent process

Task execution lifetime must not depend on an HTTP or Telegram process. Durable
queued tasks remain acceptable while the supervisor is offline and become
runnable when an owner is active again.

## Why lease instead of plain lock

A lock proves acquisition but not continuing health. A bounded renewable lease
provides explicit heartbeat, expiry, token-verified renew/release, and a safe
takeover point after hard crash. A short atomic guard lock serializes competing
takeovers so only one standby wins.

## Why standby

Standby makes a second local supervisor useful without creating two workers.
Healthy ownership means no scan or execution. Expiry triggers an atomic takeover
attempt and conservative recovery before new claims.

## Why process identity

PID alone is reusable. Linux records the `/proc/<pid>/stat` start token with the
PID for both owner and child. A mismatch is stale/reused. Older records and
unsupported platforms use explicitly limited, conservative PID liveness rather
than fabricated identity certainty.

## Why quarantine without auto repair

Malformed task/run files may contain recoverable operator data. They are not
moved, rewritten, deleted, executed, or retried. A separate runtime issue index
provides path/type/error/timestamps to Web and Telegram while preserving source.

## Why bounded drain

Shutdown stops new claims immediately and gives active work a configured bound.
Drain expiry is visible and non-zero; it does not implicitly force-kill an agent
that may be modifying source. Durable state and lease expiry allow conservative
restart recovery.

## Consequences

- `start_system.sh` launches supervisor, Web, and optional Telegram as separate
  children and forwards shutdown signals.
- Projects-root `.virtuoso` runtime files are ignored by Git and are not part of
  the project `.ai` v0/v1 contract.
- A task/run terminal decision and stable event ID are persisted once under the
  task lock; contradictory late finalization cannot overwrite it.
- Lease and run heartbeats are distinct configuration and storage concepts.
- Windows/non-Linux process-start identity remains explicitly unsupported by the
  standard-library implementation.

## Rejected alternatives

- Gateway-owned background threads: lifecycle coupling remains.
- Existence-only lock files: no health renewal or bounded stale point.
- “Retry when uncertain”: risks duplicate source edits.
- Automatic corrupt-state repair or physical quarantine move: mutates user data.
- Redis, database, distributed workers, Kubernetes, or a general process manager:
  outside this local reliability scope.
