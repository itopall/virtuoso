# ADR 0008: Durable filesystem event outbox

## Context

Task and run terminal outcomes are durable and idempotent, and every run has a
stable terminal event ID. The previous delivery claim was also durable, but a
process could crash after claiming and before the audit/dispatcher append. In
that window the authoritative task result remained correct while its terminal
event was permanently lost.

## Decision

Persist project-scoped terminal events in
`projects/<project>/.ai/outbox/<event-id>.json`. Task/run state remains the
authority for outcomes. The outbox is only the durable delivery contract. The
active supervisor reconciles missing and pending records in bounded batches,
and records successful delivery atomically.

This first scope covers `task.completed`, `task.failed`, and `task.cancelled`.
Projects-root supervisor lifecycle events remain on the existing global runtime
audit path.

## Why filesystem outbox

Virtuoso is local-first and already uses atomic filesystem state, project/task
locks, and JSONL audit. A small project-local JSON record preserves the existing
operational model, is inspectable without a service, and adds no broker,
database, daemon, or dependency.

## Why no external broker

Redis, Kafka, Celery, and database-backed queues would add installation,
availability, migration, and distributed-failure concerns without solving a
current distributed-worker requirement. This decision addresses only the local
crash window.

## Ordering

Finalization persists terminal run state, terminal task state, and then attempts
atomic outbox creation while serialized by the task lock. Delivery occurs after
that lock is released. Because multiple files cannot be one transaction, the
stable run `terminal_event_id`, event name/outcome, and task link allow restart
reconstruction.

If the run is terminal but task state still names that same run as active, the
write boundary is uncertain. Reconciliation does not infer success; it emits an
operator-visible `outbox_link` issue and leaves the sources unchanged.

## Reconciliation

At the beginning of each active supervisor polling iteration, reconciliation:

1. rebuilds missing records only from sufficient durable terminal metadata;
2. scans project outbox records and exposes corrupt records without repair;
3. selects pending records whose fixed retry delay elapsed;
4. attempts at most 50 records per iteration;
5. marks successful records delivered and links that fact back to the run.

Per-record errors are isolated so poison events do not block task execution or
other events. Failed records remain pending with attempt/time/error metadata and
are visible to operators.

## Delivery semantics

Core delivery requires all critical handlers and the named `audit-jsonl`
handler. Either failure keeps the event pending. Noncritical handler/plugin
failure is recorded as a warning but does not keep core delivery pending.
Delivery failure never changes the authoritative task outcome.

The audit logger deduplicates by stable `event_id` under its append lock. Thus a
crash after audit append but before the outbox delivered flag can retry without
creating a second logical audit event.

## Idempotence boundary

Outbox creation, delivered state, run linking, and audit append are idempotent by
`event_id`. Plugins receive the same ID in `VIRTUOSO_EVENT_JSON`. Arbitrary
handler side effects remain at least once because this phase deliberately does
not implement a plugin execution ledger.

## Crash windows

- Terminal state before outbox: safely reconstructed when task/run links agree.
- Outbox before delivery: pending record is delivered after restart.
- Audit before delivered flag: audit dedupe suppresses duplicate append.
- Delivered flag before restart: delivered records are skipped.
- Partial/inconsistent terminal task/run writes: quarantined for operator action.

## Consequences

- `.ai/outbox/` is an additive v1-compatible project coordination directory.
- Audit append now performs an O(N) event-ID scan under the existing lock. This
  is acceptable for current local logs but is a documented scaling boundary.
- Supervisor task polling also performs bounded event reconciliation.
- Web exposes read-only outbox health/details; Telegram reuses `/issues`.
- Global supervisor events are not protected by this project outbox.

## Rejected alternatives

- Keep the durable claim: preserves the event-loss crash window.
- Dispatch before terminal persistence: risks observable success without a
  durable task result.
- Treat the audit log itself as the queue: mixes delivery intent with
  observability and complicates handler retry.
- Auto-repair inconsistent state: guesses across an uncertain write boundary.
- External broker/database: outside the local-first reliability scope.
- Full plugin idempotence ledger: useful later, but intentionally excluded from
  this event-delivery phase.
