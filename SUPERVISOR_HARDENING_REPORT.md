# SUPERVISOR HARDENING REPORT

## 1. Summary

Virtuoso supervision is now independent from Web and Telegram lifecycles.
`python -m virtuoso.supervisor` owns durable task execution behind a renewable
projects-root lease. Additional instances remain standby, atomic takeover is
single-winner, Linux PID reuse is detected with process-start identity, shutdown
is bounded/draining, malformed records are visible without mutation, and each
run has one idempotent authoritative terminal outcome/event claim.

## 2. Files added

- `virtuoso/supervisor.py`
- `virtuoso/storage/lease.py`
- `virtuoso/storage/process_identity.py`
- `virtuoso/storage/runtime.py`
- `tests/test_lease.py`
- `tests/test_process_identity.py`
- `tests/test_quarantine.py`
- `tests/test_start_system.py`
- `docs/decisions/0007-independent-supervisor-lease-and-takeover.md`
- `SUPERVISOR_HARDENING_REPORT.md`

## 3. Files modified

- `.gitignore`, `start_system.sh`, `ARCHITECTURE.md`
- `virtuoso/bootstrap.py`, `virtuoso/configuration.py`
- `virtuoso/core/events.py`, `models.py`, `orchestrator.py`, `supervisor.py`,
  `task_service.py`
- `virtuoso/storage/audit.py`, `task_store.py`
- `virtuoso/gateways/web.py`, `telegram.py`
- `tests/test_audit.py`, `test_configuration.py`, `test_gateways.py`,
  `test_smoke.py`, `test_supervisor.py`, `test_task_store.py`

## 4. Supervisor process architecture

```text
Web Gateway ─────┐
Telegram Gateway ├──► CoordinationService ──► durable TaskStore
CLI ─────────────┘                                  ▲
                                                    │
python -m virtuoso.supervisor                       │
          │                                         │
          ▼                                         │
 renewable lease ──► TaskSupervisor ────────────────┘
                           │
                           ▼
                      Orchestrator
                           │
                           ▼
                 AgentAdapter / ProcessRunner
```

Gateways submit and inspect durable state. They never own the worker thread or
lease. A supervisor outage leaves new tasks safely queued and operator-visible.

## 5. Supervisor lifecycle

```text
starting ──► standby ──► active ──► draining ──► stopped
                 ▲          │             │
                 └──────────┤             └──► degraded
                            └──► degraded ──► standby
```

Standby is healthy, not a startup failure. `degraded` records lease-renewal or
drain-timeout failure. Signal handlers only set intent; cleanup runs in normal
control flow.

## 6. Lease schema

Actual `supervisor.lease` shape:

```json
{
  "owner_id": "supervisor_8d0f...",
  "pid": 24510,
  "process_start_identity": "90743822",
  "hostname": "workstation",
  "started_at": "2026-08-12T12:00:00+00:00",
  "heartbeat_at": "2026-08-12T12:00:05+00:00",
  "lease_expires_at": "2026-08-12T12:00:35+00:00",
  "token": "9f5c...",
  "schema_version": 1
}
```

Acquire/replacement is serialized by `supervisor.lease.guard`; renew and release
require the original random token.

## 7. Lease heartbeat

The active supervisor renews every 5 seconds by default and extends expiry to 30
seconds. Renewal is atomic and also refreshes `supervisor.json`. Loss of token or
write failure marks local ownership lost and prevents further task claims.
Supervisor lease heartbeat is separate from the 30-second agent run heartbeat.

## 8. Standby takeover algorithm

1. Read the lease under the short guard lock.
2. Validate expiry and recorded owner PID/start identity.
3. If healthy, enter/remain standby and execute nothing.
4. If absent/stale, atomically replace it with a new owner/token.
5. Only the guard-lock winner becomes active; concurrent losers re-read the new
   healthy lease and remain standby.
6. Emit `supervisor.takeover`, run conservative recovery, then claim queued work.

## 9. Process identity model

Linux reads `/proc/<pid>/stat` field 22 and compares PID plus start token. Match
means the recorded process; mismatch means stale/reused PID; missing PID means
dead. Other platforms explicitly return unsupported identity and use conservative
PID liveness with a warning. Windows support is not falsely advertised.

## 10. Orphan detection v2

For a running task: resolve its active run, compare child identity, check the
project-lock owner, then evaluate run heartbeat age. Matching or identity-unknown
but live children are not duplicated. Dead/mismatched child plus no live project
owner plus stale heartbeat invokes configured recovery. Default remains
`blocked`; retry remains explicit opt-in and retry-budget constrained.

## 11. Run ownership changes

Backward-compatible run records add:

- `owner_supervisor_id`
- `owner_process_start_identity`
- `process_start_identity` for the child
- requested/effective terminal outcome, reason/time, event ID, emitted flag

Old v1 JSON omitting these fields loads with safe `None`/`False` defaults and is
not eagerly rewritten.

## 12. Drain semantics

Shutdown intent is set before audit/runtime I/O. `draining` supervisors claim no
new queued tasks. Active work gets `supervisor_drain_seconds` to finish. A timeout
sets `degraded` and returns failure without implicitly force-killing an agent that
may be editing source.

## 13. Shutdown semantics

`SIGINT`/`SIGTERM` flow: set intent, stop claims, enter draining, wait bounded
time, stop lease renewal, token-verified release, persist stopped, exit 0.
Configuration/startup failure and drain timeout return non-zero. After hard crash
the unreleased lease expires and a standby can take over.

## 14. Global runtime state

```text
<projects-root>/.virtuoso/
├── supervisor.lease
├── supervisor.json
├── audit.jsonl
└── issues.json
```

This directory is ignored by Git and is not project state. Health includes state,
owner, PID, started/heartbeat/expiry timestamps, active task/run, and last error.
Global supervisor events never pollute a random project `.ai/log.jsonl`.

## 15. Quarantine model

Malformed task/run JSON yields a `StorageIssue`; valid iteration continues.
Issue index fields are project, safe relative path, record type, error,
`first_seen_at`, and `last_seen_at`. Corrupt sources are not run, retried,
repaired, moved, overwritten, deleted, or rendered raw. Web and Telegram expose
the issue index.

## 16. Terminal finalization model

Task lock serializes cancel request, critical completion precondition, durable
outcome, and event claim. A persisted cancel wins over a not-yet-finalized
success/failure. If successful completion precondition holds the task lock, a
concurrent cancel waits and then sees terminal success. Repeated finalization
returns the existing effective outcome. `claim_terminal_event()` is at-most-once,
so one run cannot publish contradictory completed/failed/cancelled audit events.

## 17. New events

Global runtime audit: `supervisor.started`, `supervisor.active`,
`supervisor.standby`, `supervisor.takeover`, `supervisor.draining`,
`supervisor.degraded`, `supervisor.stopped`. Project events retain their names
and now carry stable `event_id` in normalized audit JSONL.

## 18. New configuration

| Environment | Default | Rule |
|---|---:|---|
| `VIRTUOSO_SUPERVISOR_LEASE_HEARTBEAT_SECONDS` | 5 | positive, below timeout |
| `VIRTUOSO_SUPERVISOR_LEASE_TIMEOUT_SECONDS` | 30 | positive |
| `VIRTUOSO_SUPERVISOR_STANDBY_POLL_SECONDS` | 2 | positive |
| `VIRTUOSO_SUPERVISOR_DRAIN_SECONDS` | 30 | non-negative |

Existing poll, agent heartbeat, orphan, retry, and cancel settings are unchanged.

## 19. Web changes

FastAPI lifespan no longer owns supervision. `GET /supervisor` is read-only;
`GET /issues` exposes safe issue metadata. Dashboard shows supervisor state, PID,
heartbeat, lease expiry, active task, queued count, last error, and a quarantine
table. Task submission remains allowed while supervisor is offline.

## 20. Telegram changes

Telegram owns no supervisor. Authorized `/supervisor` reports state/PID/heartbeat,
active task, and queued count. Authorized `/issues` lists recent safe issue
metadata. Existing `ALLOWED_USER_ID` enforcement and task commands remain.

## 21. start_system lifecycle changes

After manifest dependency installation, the script launches supervisor and Web;
Telegram starts only when both required env values exist. It tracks child PIDs,
prints exits, forwards SIGINT/SIGTERM, and treats unexpected supervisor exit as
system degradation while preserving durable queued tasks. Supervisor-only and
individual gateway entrypoints remain directly runnable.

## 22. Tests added

- `test_lease.py`: acquire/renew/release, token mismatch, stale/takeover race.
- `test_process_identity.py`: Linux match/mismatch and dead PID.
- `test_quarantine.py`: corrupt task/run visibility and source preservation.
- `test_start_system.py`: launcher syntax and independent children.
- Extended supervisor tests: standby, heartbeat, ownership, PID reuse, drain.
- Extended task-store tests: idempotent outcome/event and cancel serialization.
- Extended gateway tests: health/issues, auth, escaping.
- Extended smoke tests: gateway independence and takeover.

## 23. Full test results

Command: `python3 -m unittest discover -s tests -v`

Result: **109 tests passed; 1 expected loopback-socket skip in the restricted
sandbox.** No vendor API/network call was made.

## 24. Standby takeover smoke result

`test_standby_takeover_executes_after_expired_owner_lease` passed. The standby
executed nothing while the lease was live, acquired after expiry, emitted standby
and takeover audit records, then completed the queued fake task.

## 25. Gateway independence smoke result

`test_gateway_shutdown_does_not_own_active_execution` passed. Web lifespan closed
while a fake agent was blocked; supervisor remained alive and finalized success
after release. The explicit loopback suite also passed all 9 smoke tests.

## 26. Git commits

- `fe637de` → `feat: separate supervisor process lifecycle`
- `3dc9645` → `feat: add supervisor lease and standby takeover`
- `ea93cd4` → `feat: harden process identity and supervisor drain`
- `129b01e` → `feat: add quarantine and deterministic finalization`
- `b201fa2` → `feat: expose supervisor health and quarantine`
- `4d133ae` → `feat: manage independent supervisor lifecycle`
- `bf53009` → `test: verify supervisor takeover and gateway independence`
- `eb808c0` → `fix: serialize completion and cancellation finalization`
- `8141780` → `fix: preserve stable terminal event identity`

## 27. Backward compatibility

Root `orchestrator.py`, `server.py`, and `telegram_bot.py` remain. Existing `.ai`
Markdown, v0 flat tasks, v1 task directories, attempt files, runs, audit history,
and `meta.json` remain readable and are never bulk-migrated. New run fields are
optional on read. Runtime `.virtuoso` state is outside the `.ai` contract.

## 28. Remaining risks

- Non-Linux process-start identity is unsupported; conservative PID fallback may
  leave work blocked/running longer rather than risk duplicate execution.
- Terminal event claim is at-most-once, not a transactional outbox: a hard crash
  after claim but before audit append may lose the event, while durable task/run
  state remains authoritative and visible.
- Standby instances are not rostered; operator health shows the active owner or
  offline/degraded state, not every waiting process.
- Issue records are historical and not automatically cleared after manual repair.
- Bash launcher uses Bash 5 `wait -n -p`, matching the current Ubuntu target.

## 29. Deliberately not implemented

No worktree/parallel project writers, capability routing, planner, DAG, approval
gates, distributed/remote workers, Redis/Celery/Kafka/database, Kubernetes,
microservices, WebSockets, plugin marketplace, or plugin idempotence ledger.

## 30. NEXT_FIXES

- Add operator acknowledgement/resolution state for repaired quarantine issues.
- Add a durable terminal-event outbox/reconciliation pass to close the narrow
  post-claim/pre-append crash window.
- Add explicit Windows process-identity/cancellation capability tests when a
  supported implementation is available.

## 31. NEXT_ARCHITECTURE

- Separate runtime health DTOs from raw JSON dictionaries.
- Add a small supervisor-control read model for multiple standby observations if
  operational demand appears.
- Add event delivery reconciliation without introducing an external broker.

## 32. NEXT_FEATURES

- Git worktree isolation per task.
- Capability-based agent selection.
- Planner/DAG and approval gates.
- Remote/distributed agents and live log streaming.

These features were intentionally excluded from this reliability round.
