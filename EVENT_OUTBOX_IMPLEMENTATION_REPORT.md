# EVENT OUTBOX IMPLEMENTATION REPORT

## 1. Summary

Virtuoso now persists terminal project events in a project-local filesystem
outbox before delivery. `task.completed`, `task.failed`, and `task.cancelled`
survive supervisor/process restart, are retried independently from task retry,
and are marked delivered only after critical handlers and project audit succeed.
Task/run state remains authoritative; audit remains observability.

The implementation is incremental and standard-library-only. Existing entrypoints,
supervisor lease/takeover, gateway independence, `.ai` v0/v1 files, task/run
schemas, plugin discovery, and VCS behavior remain compatible.

## 2. Files added

- `virtuoso/storage/outbox.py` — atomic project outbox records and per-event locks.
- `virtuoso/core/outbox.py` — bounded delivery/reconciliation policy.
- `tests/test_outbox.py` — unit/integration crash-window coverage.
- `docs/decisions/0008-durable-event-outbox.md` — architecture decision.
- `EVENT_OUTBOX_IMPLEMENTATION_REPORT.md` — this report.

## 3. Files modified

- `ARCHITECTURE.md`
- `virtuoso/bootstrap.py`
- `virtuoso/configuration.py`
- `virtuoso/core/models.py`
- `virtuoso/core/orchestrator.py`
- `virtuoso/core/supervisor.py`
- `virtuoso/core/task_service.py`
- `virtuoso/storage/audit.py`
- `virtuoso/storage/project_store.py`
- `virtuoso/storage/task_store.py`
- `virtuoso/gateways/web.py`
- `virtuoso/gateways/telegram.py`
- `tests/test_configuration.py`
- `tests/test_gateways.py`
- `tests/test_scripts.py`
- `tests/test_smoke.py`
- `tests/test_task_store.py`

## 4. Outbox architecture

```text
authoritative TaskState + RunState
              │
              ▼
  .ai/outbox/<event-id>.json
         status=pending
              │
              ▼
 EventOutboxReconciler (bounded)
      ┌───────┼────────────┐
      ▼       ▼            ▼
  critical  audit      noncritical/plugin
  handlers  JSONL       best-effort
      └───────┼────────────┘
              ▼
 outbox=delivered + run delivery link
```

The active independent supervisor calls reconciliation before task polling.
Gateways only read health/issues and do not own delivery lifecycle.

## 5. Outbox record schema

Actual schema-v1 shape:

```json
{
  "schema_version": 1,
  "event_id": "event_38f...",
  "event_name": "task.completed",
  "scope": "project",
  "project": "demo",
  "task_id": "task_8f4...",
  "run_id": "run_5c2...",
  "agent": "codex",
  "created_at": "2026-08-12T12:00:00+00:00",
  "payload": {
    "run_id": "run_5c2...",
    "attempt": 1,
    "status": "succeeded",
    "error_type": null,
    "reason": "requested_outcome"
  },
  "delivery_status": "pending",
  "delivery_attempts": 0,
  "last_attempt_at": null,
  "delivered_at": null,
  "last_error": null,
  "critical_handlers_completed": false
}
```

Only `pending` and `delivered` are persisted. A delivery error remains pending
with attempt/error metadata; no permanent-failed state was added. Payloads omit
stdout, stderr, tokens, and secrets.

## 6. Terminal event ordering

Under the task lock:

1. Resolve the one authoritative requested/effective terminal outcome.
2. Persist stable event ID/name and terminal run state atomically.
3. Persist terminal task state atomically.
4. Attempt idempotent atomic outbox creation.
5. Release the task lock.
6. Attempt delivery; never run plugins under the task lock.
7. Atomically mark outbox delivered, then idempotently link delivery to the run.

There is no claim-before-dispatch gap anymore. Because three files cannot share
one filesystem transaction, restart reconciliation uses stable terminal run
metadata. If task state still names the same terminal run as active, ordering is
uncertain: it produces an `outbox_link` issue instead of guessing.

## 7. Delivery semantics

Core event delivery succeeds when:

- all critical handlers succeeded; and
- the required `audit-jsonl` handler succeeded.

Critical or audit failure leaves the event pending for later delivery. Other
noncritical/plugin failure is logged and retained as a warning but does not
leave the core event pending indefinitely. Event delivery failure never changes
the durable task result.

## 8. Reconciliation algorithm

1. Scan readable tasks and runs.
2. Rebuild a missing outbox record only when terminal metadata is sufficient and
   the task does not still identify that run as active.
3. Surface corrupt outbox JSON and inconsistent links without source mutation.
4. Scan pending records in deterministic path order.
5. Skip records whose fixed retry interval has not elapsed.
6. Attempt at most 50 records per supervisor iteration.
7. Increment attempt/time atomically before handlers.
8. Deliver critical handlers, audit, and best-effort noncritical handlers.
9. Mark delivered and synchronize the run link, or persist a bounded error.
10. Isolate per-record storage failures so one poison event does not stop the
    supervisor task loop.

`CoordinationService.reconcile_events(force=True)` is available for controlled
service-level/manual reconciliation. A new Web mutation endpoint or CLI mode was
not added.

## 9. Crash windows handled

- Terminal state → crash before outbox: safely reconstructed from stable run
  metadata when the task/run link is consistent.
- Outbox persisted → crash before delivery: pending record is delivered after
  supervisor restart.
- Audit appended → crash before delivered flag: retry sees the same `event_id`,
  suppresses duplicate audit append, then marks delivered.
- Delivered flag → restart: delivered record is skipped.
- Partial run/task finalization: no inferred delivery; visible `outbox_link`
  issue and unchanged source.

## 10. Audit deduplication

`AuditLogger` passes stable `event_id` to the JSONL append primitive. Under the
existing audit lock, append scans for that ID and returns without writing if it
already exists. Malformed JSONL raises an explicit failure, leaving the outbox
pending. This is O(N) per terminal append by design at current local-first scale.

## 11. Handler failure semantics

- Critical handler exception: pending; retry after fixed delay.
- Required audit exception/missing result: pending; retry after fixed delay.
- Noncritical handler/plugin exception: delivery completes with warning.
- Storage exception for one record: logged/failed for that reconciliation pass;
  other records and task polling continue.
- Repeated poison event: indefinite low-frequency retry plus operator visibility;
  no tight loop and no max-attempt discard.

## 12. Locking

Finalization uses task lock → short outbox event lock for record creation. Handler
delivery occurs after the task lock is released. Each outbox mutation uses its
own token-verified `FileLock`; audit append uses the audit lock; final run-link
sync uses the task lock only after outbox/audit locks are released. No long-running
handler executes under task/outbox/audit locks.

## 13. Configuration

New setting:

| Environment | Default | Validation | Purpose |
|---|---:|---|---|
| `VIRTUOSO_EVENT_OUTBOX_RETRY_SECONDS` | `30` | positive | Fixed event-delivery retry delay |

It is independent from `VIRTUOSO_RETRY_DELAY_SECONDS`, which controls task
execution retry. Reconciliation batch size is intentionally fixed at 50 in this
small local implementation.

## 14. Web visibility

- Dashboard Event Outbox card: pending count, failed-delivery count, oldest
  pending timestamp.
- `GET /outbox`: read-only aggregate and payload-free event summaries, optionally
  filtered by project.
- Existing `GET /issues` and quarantine table include pending delivery failures.
- Paths are projects-root-relative; error strings are HTML escaped; raw payloads
  and source contents are not rendered.

## 15. Telegram visibility

Authorized `/issues` now combines data/quarantine and event-delivery problems.
No new command was added. Existing `ALLOWED_USER_ID` checks remain unchanged.

## 16. Tests added

`tests/test_outbox.py` verifies:

- atomic/idempotent outbox creation and collision rejection;
- minimal secret-safe payload and pending iteration;
- delivery success, delivered state, and no redispatch;
- missing-outbox reconstruction;
- audit-append/crash/delivered-flag recovery and audit dedupe;
- audit failure, retry interval, and later success;
- critical versus noncritical handler policy;
- corrupt outbox visibility with unchanged source;
- partial task/run finalization quarantine without reconstruction.

Additional coverage:

- `tests/test_configuration.py`: default/env/validation.
- `tests/test_task_store.py`: durable delivery link and idempotent finalization.
- `tests/test_gateways.py`: `/outbox`, dashboard health, Web escaping, Telegram
  delivery issue visibility.
- `tests/test_scripts.py`: plugin subprocess receives stable `event_id`.
- `tests/test_smoke.py`: restart reconciliation produces exactly one audit event.

## 17. Full test results

Command:

```bash
python3 -m unittest discover -s tests -v
```

Result: **120 tests discovered: 119 passed and 1 expected loopback socket skip
in the restricted sandbox.** No real agent, vendor API, or external network call
was made.

Additional local socket command:

```bash
VIRTUOSO_REQUIRE_SOCKET_SMOKE=1 python3 -m unittest discover -s tests -p 'test_smoke.py' -v
```

Result: **10 smoke tests passed, no skips.**

## 18. Crash/restart smoke result

PASS. The smoke persisted a succeeded task/run and a pending outbox record,
verified no terminal audit existed, simulated restart with fresh supervisors,
ran reconciliation twice, and observed one delivered outbox record plus exactly
one audit entry for the stable event ID.

## 19. Git commits

- `1a5add1` → `feat: add durable event outbox and reconciliation`
- `731b9e8` → `feat: expose event delivery health`
- `884dd0f` → `test: verify outbox crash recovery`
- `f61df15` → `fix: quarantine partial outbox reconstruction`
- `ca457fb` → `test: verify outbox backward compatibility`
- `07a7411` → `fix: preserve corrupt linked outbox records`

The documentation/ADR/report commit containing this file follows these
implementation commits and therefore cannot embed its own immutable hash.

## 20. Backward compatibility

- Missing `.ai/outbox/` is normal and created lazily.
- Existing `.ai/log.jsonl`, Markdown, meta, task, attempt, and run files are not
  bulk-rewritten.
- Old run JSON missing the new event-name/checkpoint fields loads with defaults;
  a known effective outcome can reconstruct the historical terminal event name.
- Already-emitted legacy terminal records reconstruct as delivered rather than
  dispatching again.
- Public `server.py`, `telegram_bot.py`, `orchestrator.py`, and independent
  supervisor entrypoints remain unchanged.
- Existing lease/takeover, agent/plugin, VCS, and gateway-independent execution
  tests pass.

## 21. Remaining risks

- Arbitrary handlers/plugins are at least once. A crash after external side
  effect but before checkpoint can repeat that side effect.
- The critical-handler checkpoint is aggregate, not a per-handler ledger.
- Audit dedupe is an O(N) locked scan and can become expensive with very large
  local JSONL files.
- Multi-file task/run/outbox finalization is not transactional; uncertain links
  require operator repair.
- Failed events retry indefinitely; no dead-letter/permanent-failed state exists.
- Global supervisor runtime events still lack a durable outbox.
- Audit delivery currently relies on the reserved handler name `audit-jsonl`;
  additional logging backends are extensible handlers, but replacing the required
  project audit contract needs an explicit policy/config boundary.

## 22. Deliberately not implemented

- Global supervisor event outbox.
- Plugin execution/idempotence ledger.
- External broker, Redis, Kafka, Celery, database, distributed or remote workers.
- Worktrees, same-project parallel agents, capability routing, planner, DAG,
  reviewer, approval gates, WebSocket logs, or plugin marketplace.
- Backoff/dead-letter workflow or operator mutation endpoint for outbox records.

## 23. NEXT_FIXES

- Add a bounded/redacted logging policy so expected handler retry tests do not
  emit full exception tracebacks in normal operator output.
- Add explicit resolution/expiry for runtime issue-index entries after corrupt
  source repair; current event-delivery issues are dynamic, but stored parse
  issues remain historical.
- Make required project audit policy injectable instead of relying on reserved
  handler name `audit-jsonl`.

## 24. NEXT_ARCHITECTURE

- Introduce a small per-handler delivery ledger only when real non-idempotent
  integrations require it; keep stable `event_id` as the key.
- Consider a compact audit event-ID side index only after measured JSONL scan
  cost justifies the additional recovery contract.
- Evaluate a separate projects-root global outbox for supervisor lifecycle audit.

## 25. NEXT_FEATURES

- Operator-triggered reconcile action with authorization and audit trail.
- Read-only filtering/pagination for large outbox histories.
- Event delivery age/SLO indicators in the dashboard.

Worktrees, parallel execution, capability routing, planning, DAGs, approval
gates, and distributed workers remain intentionally deferred to later rounds.
