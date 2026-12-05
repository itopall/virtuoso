# Virtuoso Architecture

Virtuoso is a local-first coordination platform for multiple coding agents. It
keeps the existing root commands and project-local `.ai` history while moving
reusable behavior behind small standard-library interfaces.

## Architecture inventory

This table is the source of truth for the major runtime boundaries. The focused
documents under [`docs/architecture/`](docs/architecture/) explain behavior;
they do not redefine ownership.

| Layer / category | Authoritative components | Owns | Must not own |
|---|---|---|---|
| Core domain contracts | `core/models.py`, `planning.py`, `artifacts.py`, `delegation.py`, `project_policy.py`, `remote_delivery.py`, `observability.py`, `pilot.py`, `invariants.py` | Typed records, enums, validation, state-transition vocabulary and invariant inventory | Filesystem layout, vendor commands, HTTP/Telegram behavior |
| Application services | `CoordinationService`, `PlanService`, `PublishService`, `PlanPublishService`, `ArtifactService`, `DelegationService`, `RemoteDeliveryService`, `ProjectPolicyService`, `ObservabilityService`, `PilotOperationsService`, `CleanupService` | Use-case ordering; authorization + policy + domain-state intersection; audit/outbox/journal orchestration | Principal fabrication, provider-specific command construction, UI-only enforcement |
| Stores | `storage/*_store.py`, `RuntimeStore`, `FilesystemOperationJournal` | Project-scoped durable JSON/JSONL records, atomic replacement/create, scans and corruption isolation | Authorization decisions, project-policy decisions, remote side effects |
| VCS | `vcs/base.py`, `GitAdapter`, `GitWorktreeManager`, `GitPublishManager` | Repository containment, exact Git argv, worktree/snapshot/integration/local-publish mechanics | Human approval, agent selection, remote PR lifecycle |
| Agents | `agents/base.py`, adapters, capability/role registry | Bounded process invocation and normalized execution results | Review, publish, policy, remote or artifact authority |
| Planners / analyzers / reviewers | `planners/`, `analyzers/`, `reviewers/` | Strict provider contracts and advisory outputs | Plan approval, requirement mutation, human review decisions |
| Remote providers | `remote/base.py`, `GitRemoteDeliveryProvider`, `GhCliPullRequestProvider` | No-force dedicated-branch push, normalized provider observations, PR create/read | Target-branch push, force, remote merge, domain state transitions |
| Authorization | `core/authorization.py`, `storage/authorization_policy.py`, gateway identity resolvers | Typed principals, capabilities, project scopes and hard agent denials | Project workflow configuration or approval |
| Project policy | `core/project_policy.py`, `ProjectPolicyService`, `ProjectPolicyStore` | Versioned profiles, bounded overrides, effective fingerprints and explanations | Capability grants, automatic approval, runtime authority |
| Observability / readiness | `core/observability.py`, `ObservabilityService`, `RuntimeStore` | Read-only timelines/replay/health, bounded sanitized support export | Routing feedback, execution, reconciliation without explicit operator action |
| Gateways | `gateways/web.py`, `gateways/telegram.py`, legacy CLI | Input parsing, identity resolution, presentation and transport-specific errors | Business state machines or the only authorization/policy check |
| Pilot operations | `pilot_operations.py`, `pilot_deployment.py`, `PilotStateStore`, `PilotReleaseStore`, `PilotDeploymentStore`, `scripts/pilot_*`, `scripts/*_pilot.py` | Host/config evidence, maintenance, backup/restore, immutable release validation and atomic activation, transactional fixed-service deployment with removal-only agent-policy migration | Domain approval, permissive config restoration, project-state rollback, credential backup, automatic publish/push |
| Composition root | `configuration.py`, `bootstrap.py` | Safe system defaults and concrete registry/VCS/provider wiring | Project-specific policy mutation or action approval |

The historical `core` package contains both pure domain contracts and
application services. Application services intentionally depend on store and
port interfaces in the current single-process architecture; pure domain
contract modules do not import gateways or concrete provider implementations.
Concrete remote provider selection belongs to `bootstrap.py`.

## Focused architecture documents

- [Overview](docs/architecture/overview.md)
- [Execution](docs/architecture/execution.md)
- [Review](docs/architecture/review.md)
- [Planning](docs/architecture/planning.md)
- [Collaboration](docs/architecture/collaboration.md)
- [Publish](docs/architecture/publish.md)
- [Remote delivery](docs/architecture/remote.md)
- [Project policy](docs/architecture/policy.md)
- [Recovery](docs/architecture/recovery.md)
- [Security](docs/architecture/security.md)
- [Observability and readiness](docs/architecture/observability.md)

## Dependency direction

```text
Web / Telegram / legacy CLI ──► CoordinationService ──► durable TaskStore
                                                              ▲
                                                              │
Independent supervisor process ──► TaskSupervisor ────────────┘
                                         │
                    ┌────────────────────┼────────────────────┐
                    ▼                    ▼                    ▼
             WorkspaceManager      Orchestrator      EventOutboxReconciler
                    │                    │                    │
                    ▼                    ▼                    ▼
          GitWorktreeManager       AgentRegistry       EventDispatcher
                                         │             ├── AuditLogger
                                         ▼             └── ScriptRunner
                                    AgentAdapter
                                         │
                                         ▼
                                    ProcessRunner
```

Core does not import FastAPI, the Telegram SDK, Git command details, vendor CLI
argv, or specific script names.

## Core responsibilities

- `virtuoso/core/models.py`: typed task, execution, and event data.
- `virtuoso/core/orchestrator.py`: attempts, normalized failure, and fallback.
- `virtuoso/core/task_service.py`: shared project/task application workflow.
- `virtuoso/core/supervisor.py`: persisted execution tracking, polling, recovery,
  retry scheduling, cancellation recovery, and single-owner supervision.
- `virtuoso/core/events.py`: synchronous local events and failure isolation.
- `virtuoso/core/outbox.py`: bounded durable event reconciliation and delivery
  policy.
- `virtuoso/core/workspaces.py`: vendor- and VCS-neutral execution workspace
  boundary.

## `.ai` v0/v1 contract

Every project keeps its coordination data under `projects/<project>/.ai/`.

Legacy v0 remains readable:

```text
.ai/
├── CONTEXT.md
├── conventions.md
├── handoff.md
├── log.jsonl
├── tasks/task_<timestamp>.md
├── assets/
└── decisions/
```

V1 adds, without rewriting v0 files:

```text
.ai/
├── meta.json
├── outbox/event_<id>.json
└── tasks/<unique-task-id>/
    ├── task.md
    ├── state.json
    ├── attempts/attempt_001.json
    ├── runs/run_<uuid>.json
    ├── routing/routing_<uuid>.json
    └── workspaces/workspace_<uuid>.json
```

`meta.json` contains `schema_version`, stable `project_id`, `created_at`, and
`coordination_version`. Missing metadata means v0. Opening a v0 project may add
`meta.json`, but existing Markdown and JSONL records are not rewritten.

Uploads stay in `.ai/assets/`. Runtime locks stay in `.ai/locks/` and are ignored
by Git. VCS snapshots deliberately exclude assets and locks.

## Task lifecycle

Supported states are `queued`, `running`, `succeeded`, `failed`, `blocked`,
`cancel_requested`, `cancelled`, and `retry_wait`.

```text
queued ──────► running ─────────────► succeeded
  │              ├─────────────────► failed ──────┐
  │              ├─────────────────► blocked ─────┤
  │              ├──► cancel_requested ──► cancelled
  │              └─────────────────► retry_wait   │
  │                                      │        │
  └──────────────────────────────────────┴◄───────┘
                                         │
                                         ▼
                                       queued
```

Invalid transitions raise `InvalidTaskTransition`. Each agent attempt increments
`attempt` and writes a separate immutable attempt JSON. UUID-based task IDs avoid
the old one-second filename collision. Legacy flat Markdown tasks remain
discoverable and can still be passed to the compatibility CLI.

`requested_agent` preserves the operator's selected entry adapter while `agent`
tracks the current/last adapter. This keeps an orchestrator fallback attempt
separate from a later supervisor-level retry.

## Workspace isolation

Workspace behavior is selected by `VIRTUOSO_WORKSPACE_MODE`:

- `shared` is the backward-compatible default. Agents run in the canonical
  repository and one task per project may be selected in a polling pass.
- `worktree` claims a task first, creates a durable isolated workspace, and
  starts the agent only after validation succeeds. Agents never receive the
  canonical repository as their execution CWD.

`TaskWorkspaceManager` is the core boundary. `GitWorktreeManager` is the current
infrastructure implementation; Git argv and common-directory details do not
enter the orchestrator or agent adapters.

## Git worktree model

Worktrees live outside canonical projects under
`<projects-root>/.virtuoso/worktrees/<project>/<task-id>/attempt-<n>-<suffix>`.
The `.virtuoso` runtime tree is ignored by Git and is not project coordination
state. Each workspace is validated against its canonical repository's Git
common directory, expected branch, configured root, and real path.

If `.ai` files are tracked by the repository, per-worktree sparse checkout
excludes `/.ai/`. Canonical coordination metadata remains outside the sandbox.
Before process launch, the application composes a bounded, redacted, immutable
`ExecutionContextDelivery` from the frozen attempt manifest and passes its
rendered content inline to every context-aware adapter. The agent prompt contains
no canonical `.ai` path and requires all file access to remain inside the task
worktree. No derived context file is added to the worktree or product diff.

## Workspace lifecycle

```text
creating ──► ready ──► in_use ──► completed
    └──────────┴────────┴────────► invalid
```

Metadata is atomically persisted at
`.ai/tasks/<task-id>/workspaces/<workspace-id>.json`. A record contains schema
version, task/attempt identity, projects-root-relative repository and path,
branch, base revision, owner run/supervisor, timestamps, final status, bounded
Git status, changed files, insertions/deletions, and a bounded error. Old tasks
without workspace records remain readable.

`completed` means agent execution ended and diff statistics were collected. It
does not mean committed, reviewed, merged, or cleaned up. `invalid` records and
malformed JSON are operator-visible issues; sources are never auto-repaired.

## Branch naming

Branches use internal identifiers only:

```text
virtuoso/task/<first-12-task-id>/attempt-<attempt>-<workspace-uuid-suffix>
```

Task titles never enter branch names or filesystem paths. Task/workspace IDs are
validated before use. Branches are neither merged nor deleted automatically.

## Base revision

Workspace creation resolves and records the canonical repository's current
`HEAD` commit, then runs the equivalent of:

```text
git worktree add -b <task-branch> <workspace-path> <base-revision>
```

No uncommitted canonical changes are copied. Every retry generation records its
own base revision and branch.

## Canonical repository policy

Before creation, Git porcelain status is inspected for staged, unstaged, and
untracked changes outside `.ai`. Any such user-code change blocks the task with
`workspace_dirty_repository`; data is left untouched. A non-Git project blocks
with `workspace_non_git_repository`. There is no silent fallback to shared mode.

Task success never merges to the canonical branch and does not create a commit.
Agent changes remain reviewable, possibly uncommitted, in the preserved task
worktree.

## Parallel execution

The active supervisor uses a bounded `ThreadPoolExecutor` only when more than
one candidate is selected. `VIRTUOSO_MAX_PARALLEL_TASKS` defaults to `1` and is
the hard per-supervisor bound. Filesystem task state remains authoritative; the
pool holds only transient active-task visibility.

In `worktree` mode, same-project tasks may execute concurrently because each has
a distinct CWD. In `shared` mode, same-project selection remains serialized even
when the global bound is larger. Different projects may run concurrently in
both modes.

## Workspace locking

Task claim is atomic under the task lock. Workspace record updates use a
workspace lock. Git operations that mutate shared common metadata (`worktree
add`, branch creation, sparse-checkout setup) use a short repository-scoped
`<git-common-dir>/virtuoso-worktrees.lock`. No project-global lock is held while
an agent edits a worktree.

The practical ordering is task claim, short workspace/Git metadata operations,
then agent execution. Plugins and outbox delivery never run under the Git
metadata lock. Startup does not call `git worktree prune`.

## Retry workspace semantics

A supervisor/manual retry creates a new clean workspace generation for the new
outer task attempt. The prior workspace, branch, run, and diff record are
preserved for inspection. This avoids silently applying the same task again on
top of uncertain prior mutations.

## Fallback workspace semantics

Adapter fallback inside one orchestration attempt reuses the same workspace.
The fallback can inspect/continue the first adapter's edits, and every adapter
still receives its own durable run record. This is intentional and means
fallback is not a clean-room retry.

## Cancel workspace semantics

Cancellation targets the active run/process identified by task ID. Other pool
workers are unaffected. After cancellation, the workspace is finalized for
status/diff visibility and preserved; it is not deleted or reset.

## Recovery

Run records link `workspace_id`, path, branch, and base revision. Supervisor
takeover validates the linked durable workspace before deciding recovery. A
live matching process is never duplicated even if workspace validation reports
an issue. A dead run with a missing/invalid workspace is blocked and surfaced;
the supervisor does not recreate or delete a possibly valuable workspace.

## Operator visibility

Task detail includes the latest workspace and full workspace history. The Web
dashboard and read-only `GET /workspaces` show project, task, branch, base/path,
status, and change counts. Telegram `/status <task-id>` shows the latest
workspace summary. Supervisor health exposes active task IDs and
`active_task_count / max_parallel_tasks`.

For a succeeded read-only task, Telegram `/status <task-id>`, the Web task
JSON (`read_only_report`) and the live view's "Read-only report" section also
show the latest attempt's stdout (#68). Eligibility is fail-closed: task and
latest run succeeded, the run's `completion_evidence.mutation_required` is
false, and the latest requirement resolution is non-empty with no mutation
capability; otherwise nothing is added. Agent runs do not bound stdout, so
only the first 262 144 characters are read, and they are redacted with
`ConservativeContextRedactor` before any display bound: Telegram shows at most
2000 UTF-16 units inside the 4096-unit message limit, the Web at most 20 000
characters, each with an explicit truncation marker.

Web task JSON, task list, dashboard, live and observability views redact `result`, `error`, `last_error_message` and `last_error` in full with `ConservativeContextRedactor` before display; the stored task record stays raw.

Workspace `last_error` (task JSON `workspace`/`workspaces[]`, `GET /workspaces`, Decision Trace) is redacted the same way before display; stored workspace records stay raw.

## Validation boundary

Execution, validation, and review are independent facts:

```text
agent execution succeeded
          │
          ▼
workspace completed
          │
          ▼
validation passed / failed / error
          │
          ▼
review pending
   ┌──────┼─────────────┐
   ▼      ▼             ▼
accepted rework_requested rejected
```

Task status remains the execution result. A task may be `succeeded` while its
workspace validation is failed or its review is rejected. No additional task
terminal state conflates those concepts.

In configured worktree mode, a successful workspace execution runs the
validation pipeline after diff collection and creates one pending operator
review for that workspace generation. Shared-mode execution remains backward
compatible and does not fabricate a workspace review.

## Validation profiles

`config/validation.json` contains named profiles. The default profile is empty,
so enabling worktree mode does not impose repository-specific commands. Each
check declares a unique name, argv-list command, positive timeout, required
flag, `task_workspace` working directory, and optional string environment.

`ValidationPipeline` reuses `ProcessRunner`: no `shell=True`, canonical-project
CWD, or embedded shell command is accepted. Required failure produces `failed`;
an unavailable/timeout required command may produce `error`. Optional failure is
a bounded warning and does not fail the whole validation. Records store check
status, exit code, duration, required flag, and at most 1,000 message characters;
full stdout/stderr is not persisted.

Configuration:

- `VIRTUOSO_VALIDATION_CONFIG` defaults to `config/validation.json`.
- `VIRTUOSO_REVIEW_MODE` defaults to and currently only accepts `operator`.
- `VIRTUOSO_MAX_DIFF_BYTES` defaults to 256 KiB and must be positive.

## Review model

Validation history lives at
`.ai/tasks/<task-id>/validations/validation_<uuid>.json`. Review history lives at
`.ai/tasks/<task-id>/reviews/review_<uuid>.json`. Workspace metadata only links
the current generation's validation/review IDs and optional snapshot commit.
Malformed records are exposed through the existing issue/quarantine surface and
are never repaired automatically.

Automated review goes through the advisory `AdvisoryReviewer` port (section "Advisory reviewer");
its suggestions never decide a review. Operator decisions use the service
operations `snapshot_workspace` and `review_task`.

## Review lifecycle

```text
pending ──► in_review ──┬──► accepted
                       ├──► rework_requested
                       └──► rejected
```

The current manual flow may finalize directly from `pending`; `in_review` is a
typed future-safe state. Terminal decisions are immutable and idempotent when
the same decision is repeated. A conflicting decision raises
`InvalidReviewTransition`. Rework and reject require a nonempty reason bounded
to 2,000 characters.

## Snapshot commit

Snapshot is an explicit operator action. Preconditions are:

- workspace is `completed`, path/repository/common-dir/branch validate;
- latest workspace validation is `passed`;
- current workspace fingerprint equals the validation fingerprint; and
- source changes exist, unless the same recorded snapshot already represents
  the unchanged current `HEAD`.

The task worktree stages only its source tree with argv-based `git add -A -- .`
and commits on the expected task branch with deterministic message:

```text
virtuoso(task): snapshot <task-id> attempt <n>
```

Repository Git `user.name`/`user.email` are used. Missing identity yields a
visible `snapshot_failed`; Virtuoso does not spoof an operator or secret. Git
common metadata is held only under the existing short repository worktree lock.
Two same-repository task branches may snapshot safely. Canonical/main `HEAD` is
never updated.

Repeated snapshot of an unchanged already-recorded workspace returns the same
commit with `created=false`, so it does not create duplicate commits.

## Workspace fingerprint

Validation freshness is a deterministic SHA-256 over sorted tracked and
untracked workspace paths plus their current file bytes, file modes, deletion
markers, or symlink targets. It includes uncommitted and untracked content while
excluding Git-ignored runtime data. The stored form is `sha256:<hex>`.

## Stale validation

Both snapshot and accept recompute the current fingerprint. Any edit after
validation produces `validation_stale`; the review remains pending, the
workspace remains preserved, and no commit/accept event is created. The
operator must rerun validation through a new controlled service flow (current UI
does not expose a manual revalidate button) before acceptance.

## Rework flow

`rework_requested` is a review decision, not a failure retry. It stores an
immutable terminal review with reason, increments `rework_count`, saves bounded
`review_feedback`, and requeues the succeeded task without incrementing
`retry_count`. The supervisor then creates the next clean workspace generation.

The prior workspace, branch, validation, snapshot (if any), and review stay
intact. The agent prompt points at canonical review history so the next attempt
can read the newest reason; original task Markdown is not rewritten.

## Reject flow

Reject preserves the succeeded execution task state, workspace, branch,
validation, optional snapshot, and review history. It does not requeue, delete,
commit automatically, or modify main.

## Publish-ready semantics

The operator surface reports publish-ready only when the latest review is
`accepted` and links a snapshot commit. Acceptance additionally requires a
passed, fresh validation. No separate publish state was added.

Terminal review decisions (`review.accepted`, `review.rework_requested`, and
`review.rejected`) carry stable event IDs and project outbox records. Restart
reconciliation rebuilds a missing outbox record from a terminal review record;
audit deduplication remains event-ID based. Validation lifecycle,
`review.created`, and `workspace.snapshotted` use normal local dispatcher/audit
events because their durable source records are already operator-visible.

## Why acceptance does not merge

Accepted means the recorded snapshot changeset passed configured validation and
an operator accepted it for future publication. It is not merged, rebased, or
applied to main. No merge endpoint or automatic main mutation exists. The task
branch and workspace remain preserved for a later, separately designed publish
architecture.

## Independent supervisor process

`python -m virtuoso.supervisor` is the explicit worker entrypoint. It loads the
same `Settings` and `CoordinationService` as the gateways, acquires or observes
projects-root ownership, performs recovery, and polls durable tasks. Web and
Telegram never start or stop it. Gateway shutdown therefore cannot terminate an
active agent execution. A gateway may submit while no supervisor is available;
the task remains visibly `queued` until an owner becomes active.

```text
Gateway submit
     │
     ▼
durable queued task
     │
     ▼
independent TaskSupervisor ──► project lock ──► task claim + run record
     │                                  │
     │                                  ▼
     └──────────────────────────► Orchestrator
                                        │
                                        ▼
                                  AgentAdapter
                                        │
                                        ▼
                                  ProcessRunner
```

HTTP/Telegram submission returns after `queued` persistence. Agent execution is
not tied to the request lifetime.

## Supervisor lease

`<projects-root>/.virtuoso/supervisor.lease` replaces the old existence-only
global lock. It is atomically acquired under a short-lived guard lock, renewed
periodically, released only by matching token, and considered stale after
`lease_expires_at`. Its schema contains `owner_id`, PID, Linux process-start
token, hostname, start/heartbeat/expiry timestamps, token, and schema version.
Lease heartbeat defaults to 5 seconds and lease timeout to 30 seconds; config
validation requires heartbeat to be shorter than timeout.

## Standby takeover

A second supervisor is a normal standby, not a fatal startup error. While the
lease is healthy it does not scan or claim tasks. It polls the lease, and after
expiry attempts atomic takeover. The lease guard makes simultaneous takeover a
single-winner operation. A winner emits `supervisor.takeover`, performs the
normal recovery scan, and becomes active; losers remain standby.

## Supervisor lifecycle

```text
starting ──► standby ──► active ──► draining ──► stopped
                 ▲          │             │
                 └──────────┤             └──► degraded (drain timeout)
                            └──► degraded ──► standby (lease lost)
```

`SIGINT` and `SIGTERM` only set shutdown intent in the signal handler. The
worker then stops claiming, enters `draining`, waits within the configured
bound, releases its token-verified lease, writes `stopped`, and exits 0. Startup
or configuration errors are non-zero; standby is a healthy long-running state.

## Process identity

Linux identity is PID plus `/proc/<pid>/stat` start-time field. A live PID with
a different start token is treated as reused/stale, not as the recorded child.
Older run records without tokens remain readable and use a conservative
PID-liveness fallback with an explicit warning. On platforms where the standard
library cannot establish start identity, capability is marked unsupported; the
system does not claim false certainty.

Run records include `owner_supervisor_id`, owner process-start identity, child
PID, and child process-start identity. This separates supervisor ownership from
the agent child execution.

## Drain and shutdown

Shutdown intent is set before runtime/audit I/O, so no new task can be claimed
after drain starts. The active execution may finish for
`supervisor_drain_seconds` (default 30). The supervisor does not force-kill a
child merely because drain expired: it reports degraded/non-zero and leaves
durable run state plus the expiring lease for conservative restart recovery.
Normal operator cancellation remains the explicit terminate/kill mechanism.

## Global runtime state

Projects-root operational state is separate from every project `.ai` contract:

```text
<projects-root>/.virtuoso/
├── supervisor.lease
├── supervisor.json
├── audit.jsonl
└── issues.json
```

These files are runtime/control data and ignored by Git. `supervisor.json`
exposes state, owner, PID, heartbeat, lease expiry, active task/run, and last
error. `audit.jsonl` holds global supervisor lifecycle events; they are never
written into an arbitrary project log.

## Durable execution records

Each actual agent attempt gets a new `.ai/tasks/<task-id>/runs/<run-id>.json`.
Attempt JSON history is retained unchanged. A run record has this schema:

```json
{
  "run_id": "run_0123456789abcdef0123456789abcdef",
  "task_id": "task_0123456789abcdef0123456789abcdef",
  "attempt": 1,
  "agent": "codex",
  "status": "running",
  "pid": 12345,
  "owner_pid": 12300,
  "process_start_identity": "9012345",
  "owner_supervisor_id": "supervisor_abcd",
  "owner_process_start_identity": "9012000",
  "started_at": "2026-08-12T10:00:00+00:00",
  "heartbeat_at": "2026-08-12T10:00:30+00:00",
  "finished_at": null,
  "exit_code": null,
  "error_type": null,
  "requested_outcome": null,
  "effective_outcome": null,
  "finalization_reason": null,
  "finalized_at": null,
  "terminal_event_id": null,
  "terminal_event_emitted": false
}
```

All updates use the existing atomic temp-file, `fsync`, and replace primitives.
Missing supervisor fields in an older v1 `state.json` receive safe defaults; no
eager migration or overwrite is performed.

## Heartbeat

`ProcessRunner` exposes process-start, heartbeat, and cancellation callbacks.
`DurableRunTracker` writes the child PID when the vendor command starts and
updates `heartbeat_at` every `VIRTUOSO_HEARTBEAT_SECONDS` (default 30 seconds).
The heartbeat write is atomic. Version detection remains adapter-owned; a run is
`starting` until the actual vendor command PID exists.

Agent run heartbeat and supervisor lease heartbeat are independent contracts.
The former describes a child execution in project state; the latter proves the
projects-root supervisor owner is renewing its lease.

## Orphan detection

Startup and every supervisor poll inspect `running` tasks conservatively:

1. Resolve `active_run_id`; missing new fields remain readable.
2. Compare the current process PID/start token to the recorded child identity.
3. A matching child stays running; a mismatched token means PID reuse/stale
   ownership. Missing old tokens use conservative PID liveness.
4. If the project lock has a live owner PID, do nothing because the owner may be
   persisting the process result.
5. Require the run heartbeat (or safe task/file timestamp fallback) to exceed
   `orphan_after_seconds`.
6. Only dead/mismatched/missing child + no live project owner + stale heartbeat
   is orphaned.

This ordering deliberately prefers a stranded visible task over duplicate agent
execution.

## Recovery policy

The default `orphan_policy` is `blocked`. Recovery marks the old run `orphaned`,
clears active ownership, persists the task resolution, and emits
`task.orphaned` plus `task.recovered`.

`orphan_policy=retry` is explicit opt-in. It schedules `retry_wait` only when
`retry_count < max_retries`; otherwise the task is blocked. Recovery never
deletes old attempt/run records.

## Retry semantics

Supervisor retry and orchestrator fallback are different:

- Orchestrator fallback selects another adapter inside one task execution.
- Supervisor retry creates a later task execution and new attempt/run records.

Automatic retry is limited to normalized `timeout`, `temporary_failure`,
`rate_limit`, and `quota`. It uses fixed `retry_delay_seconds`, increments
`retry_count`, and respects `max_retries`. `invalid_task_path`, `invalid_agent`,
`unavailable`, configuration errors, and arbitrary non-zero exits are not
automatic retries.

Manual Retry is an explicit operator decision for `failed` or `blocked` tasks.
It requeues immediately, increments `retry_count`, and preserves all history.
Succeeded tasks cannot be retried.

## Cancel semantics

Cancellation is durable and two-stage: `running -> cancel_requested ->
cancelled`. Duplicate requests while `cancel_requested` are idempotent.
`ProcessRunner` polls durable state, sends terminate, waits the configured grace
period, then kills if required. Task/run finalization uses task locking, so a
success already persisted rejects cancellation; a cancel request persisted
before success finalization resolves to `cancelled` without state corruption.

After restart, a dead recorded process is finalized as cancelled. A surviving
orphan child can be terminated by PID on POSIX. Standard-library Windows cannot
safely terminate an arbitrary non-child PID, so restart-time cancellation stays
pending and logs an explicit error there; it is never reported as successful.

## Resume semantics

Resume is **not OS process checkpoint resume**. It changes a `blocked` or
`cancelled` task back to `queued` for a new execution attempt. Attempt files,
run files, retry counters, and audit history are preserved. Failed tasks use the
separate Retry operation. Unsupported transitions raise
`InvalidTaskTransition`.

## Supervisor locking

The renewable lease is projects-root scoped. Short filesystem locks serialize
lease replacement and task/project/audit writes. The lock order is:

```text
lease guard → project lock → task lock → project/global audit or issue lock
```

The project lock is retained across agent execution to preserve the existing
one-writer-per-project contract. Cancel/Retry/Resume use task locks and therefore
remain reachable while an execution holds the project lock. Before execution,
the service re-reads the queued state under project serialization; a second
worker receives `task_not_runnable` and does not launch a duplicate adapter.

## Operator controls

`CoordinationService` owns `list_tasks`, `get_task`, `find_task`, `cancel_task`,
`retry_task`, and `resume_task`. Gateways contain no transition policy.

Web exposes a task table, `GET /tasks`, `GET /tasks/{project}/{task_id}`, and
state-aware POST Cancel/Retry/Resume endpoints. `GET /supervisor` is read-only;
the dashboard shows ACTIVE/OFFLINE/DEGRADED health, lease heartbeat/expiry,
active task, queued count, and last error. Operator strings are HTML escaped and
arbitrary stdout/stderr is not rendered as HTML. Telegram keeps
`ALLOWED_USER_ID` authorization and exposes `/tasks`, `/status <task_id>`,
`/cancel`, `/retry`, `/resume`, `/supervisor`, and `/issues`.

## Quarantine

`TaskStore.scan_tasks()` and `scan_runs()` return valid records and explicit
`StorageIssue` values. Malformed task/run JSON is never executed, retried,
repaired, deleted, moved, or overwritten. The source remains authoritative for
operator repair. Issues are indexed atomically in
`<projects-root>/.virtuoso/issues.json` with project, safe relative path, record
type, parse error, first seen, and last seen timestamps. Web and Telegram expose
the index without rendering raw file contents.

## Terminal finalization

Each run persists one requested/effective outcome, finalization reason/time,
stable terminal event ID, and event name under the task lock. If cancellation
was durable before completion finalization, effective outcome is `cancelled`;
once finalized, a later contradictory request cannot rewrite it. Terminal event
delivery is no longer represented by an at-most-once claim. A durable outbox
record remains pending until audit and required handlers complete, then the run's
`terminal_event_emitted` link is updated idempotently. `task.cancel_requested`
remains a separate non-terminal audit event.

## Durable event outbox

Project terminal events (`task.completed`, `task.failed`, and `task.cancelled`)
use project-local records under `.ai/outbox/event_<id>.json`. Task/run state
remains authoritative; the outbox only records undelivered work.

```text
terminal run/task state
        │
        ▼
atomic .ai/outbox record (pending)
        │
        ▼
EventOutboxReconciler
        ├──► critical handlers
        ├──► required audit-jsonl handler
        └──► best-effort noncritical handlers
                  │
                  ▼
         outbox delivered + run link
```

Each schema-v1 record contains `event_id`, event/scope/project/task/run identity,
agent, a normalized payload, creation and delivery timestamps, attempt count,
last error, status, and the durable critical-handler checkpoint. Full
stdout/stderr, tokens, and secrets are not copied into the outbox.

Finalization writes run state, task state, then attempts atomic outbox creation.
These files cannot form one filesystem transaction. The stable event identity
and terminal run metadata therefore form the recovery link. If a crash occurs
after terminal state but before outbox creation, reconciliation rebuilds the
record. If task state still identifies that same terminal run as active, the
state is inconsistent: no event is guessed or delivered, and an `outbox_link`
issue is exposed for operator repair.

## Delivery semantics

Delivery is considered successful when all critical handlers and the named
`audit-jsonl` handler succeed. A critical or audit failure leaves the record
pending and stores a bounded error for retry. A noncritical handler/plugin
failure is logged and retained as a warning but does not keep the core event
pending forever. The task outcome is never rewritten because event delivery
fails.

Critical handlers are checkpointed before audit/noncritical delivery. This
reduces repeated critical effects after later failures, but a crash inside a
handler remains an at-least-once boundary. Delivery never holds the task lock
while running plugins.

## Reconciliation

The active supervisor invokes `CoordinationService.reconcile_events()` at the
start of each polling iteration. Work is bounded to 50 attempted records per
iteration. It performs:

1. reconstruction of safely derivable missing terminal outbox records;
2. explicit reporting of malformed records and inconsistent task/run links;
3. fixed-delay selection of pending records;
4. delivery attempts isolated per record;
5. atomic delivered/error updates and synchronization of the run delivery link.

The default delivery retry delay is 30 seconds. A poison event is retried at low
frequency and remains operator-visible; it cannot stop task polling or other
events. `CoordinationService.reconcile_events(force=True)` is the service-level
manual reconciliation surface; no additional mutation endpoint was added.

## Event idempotence boundary

The stable `event_id` survives finalization, outbox reconstruction, dispatcher
delivery, audit, and plugin invocation. Plugins receive it inside
`VIRTUOSO_EVENT_JSON`. Delivered records are skipped on later scans. Semantics
are at least once for arbitrary handlers: there is intentionally no plugin
execution ledger in this release, so plugin authors must use `event_id` for
their own idempotence when side effects matter.

## Audit deduplication

Audit append is required for outbox delivery. Under the existing audit lock,
the logger scans `.ai/log.jsonl` for the same `event_id` before append. This
closes the crash window where audit persisted but the outbox delivered flag did
not. A malformed audit line is an explicit delivery failure, not an excuse to
append past unknown state. The O(N) scan is accepted for the current local-first
scale; no database or secondary index was introduced.

## Remaining delivery limitations

- Global projects-root supervisor events still use `.virtuoso/audit.jsonl` and
  do not yet use a global outbox.
- Arbitrary plugin/handler side effects are at least once; no execution ledger
  exists.
- Run/task/outbox files do not share a single transaction. Uncertain partial
  task/run finalization is blocked and surfaced rather than auto-repaired.
- Audit deduplication scans JSONL under lock and may need an index only if local
  logs become materially large.

## Agent adapter contract

`BaseAgentAdapter` owns executable detection, version probing, task-boundary
validation, prompt construction, vendor argv construction, execution, and result
normalization. `ProcessRunner` provides argv execution, cwd, environment overlay,
stdout/stderr capture, and timeout without `shell=True`.

An isolated execution requires a typed `ExecutionContextDelivery`. Context
composition is application-level and vendor-neutral; Claude, Codex, Antigravity,
and future adapters receive the same bounded snapshot. Vendor adapters do not
read canonical coordination files. Process success is recorded separately from
task completion evidence.

Agents are configured in `config/agents.json` with a dynamic class import path.
The Web agent list, CLI validation, fallback, and Telegram default all use the
same registry.

Verified local non-interactive contracts at implementation time:

- Claude Code 2.1.228: `claude --print --output-format text <prompt>`
- Antigravity 1.5.25 (pinned since #207; was 1.1.12, then 1.5.24): `agy --output-format text --sandbox --mode <plan|accept-edits> --print <prompt>` (`--print` takes the prompt as its value), spawned with `AGY_CLI_DISABLE_AUTO_UPDATE=1`
- Codex CLI 0.147.0: `codex exec --cd <project> --color never <prompt>`

These were verified from local `--help`/version output without a live API call.
An unavailable executable returns `error_type="unavailable"` instead of crashing.

### Add a new agent

1. Add an adapter module, for example `virtuoso/agents/gemini.py`:

   ```python
   from pathlib import Path
   from virtuoso.agents.base import BaseAgentAdapter

   class GeminiAdapter(BaseAgentAdapter):
       def build_command(self, executable: str, prompt: str, project_path: Path):
           return [executable, "--non-interactive", prompt]
   ```

2. Add one trusted config entry:

   ```json
   "gemini": {
     "adapter": "virtuoso.agents.gemini:GeminiAdapter",
     "display_name": "Gemini",
     "enabled": true,
     "executable": "gemini",
     "timeout_seconds": 900,
     "fallback": [],
     "fallback_on": []
   }
   ```

No orchestrator, Web, Telegram, or validation code changes are required.

## Event model

Current events:

- `project.created`
- `task.created`
- `task.started`
- `task.failed`
- `task.completed`
- `task.cancel_requested`
- `task.cancelled`
- `task.retry_scheduled`
- `task.retried`
- `task.resumed`
- `task.orphaned`
- `task.recovered`
- `handoff.created`

Handlers subscribe through `EventDispatcher.subscribe`. Non-critical failures are
logged and isolated. Before terminal state exists, critical failures stop that
workflow and are normalized as `event_handler_failed`. For a durable terminal
outbox event, the task outcome is already authoritative: critical failure keeps
delivery pending instead of rewriting the task.

### Add a Python event handler

```python
def notify(event):
    print(event.task_id)

dispatcher.subscribe("task.completed", notify, critical=False, name="notify")
```

Logging backends are event handlers; a second backend can subscribe without a
core change.

## Script plugin contract

Plugins are discovered from `scripts/plugins/*/manifest.json`. Required fields:

- `name`
- `version`
- `entrypoint` (argv list)
- `events`
- `timeout_seconds`
- `failure_policy` (`continue` or `fail`)
- `working_directory` (`plugin`, `project`, `canonical_project`,
  `task_workspace`, or `repository`)
- `idempotent`

Optional fields are `inputs`, `outputs`, and `permissions`. Permissions and
idempotence are descriptive in v1; enforcement/ledgers are not yet implemented.
The event is passed in `VIRTUOSO_EVENT_JSON` and canonical project path in
`VIRTUOSO_PROJECT_PATH`; the JSON includes stable `event_id` and terminal task
events include workspace identity/branch/base/path when present. The legacy
`project` value remains canonical-project CWD. New workspace-aware plugins must
explicitly select `task_workspace`; containment and existence are validated and
`VIRTUOSO_WORKSPACE_PATH` is set. `canonical_project` is the unambiguous alias.

### Add a script

Copy `scripts/plugins/example_plugin/`, choose a unique `name`, update its JSON
manifest, and place the executable files beside it. Restart the gateway so the
registry rediscovers manifests. For execution, restart the independent
supervisor so its registry rediscovers manifests. No core or orchestrator change
is required.

`ScriptRunner` uses argv, captures output, and enforces timeout. It never enables
`shell=True`.

## VCS contract

`VCSAdapter` exposes coordination `status`, `snapshot`, and `commit` operations.
`TaskWorkspaceManager` separately owns execution workspace lifecycle;
`GitWorktreeManager` is its current Git implementation. Keeping these contracts
separate prevents coordination commits from becoming implicit task-branch
publishing.

The safe minimum policy is coordination-only:

- Explicit durable `.ai` files are committed.
- `.ai/assets` and `.ai/locks` are excluded.
- Agent-generated source changes are not automatically committed.
- `git commit --only -- <paths>` prevents unrelated pre-staged work from entering
  a coordination commit.
- Worktree branches and source changes are preserved but never committed,
  merged, removed, pruned, or branch-deleted automatically.

## Locking

`FileLock` uses atomic create and stores owner, PID, UTC timestamp, and a random
token. Release verifies the token. Recovery requires both the stale age threshold
and a dead PID; malformed old locks use file age and unchanged-content checking.
In backward-compatible `shared` mode, `CoordinationService` holds a project lock
across agent execution. In `worktree` mode, atomic task claim and short
workspace/Git-common metadata locks replace that long project lock, allowing
isolated same-project execution. Supervisor lease ownership is independent from
the bounded task worker pool.

## Audit logging

`.ai/log.jsonl` stays append-only. V1 records use:

```json
{
  "schema_version": 1,
  "event_id": "event_...",
  "timestamp": "...",
  "event": "task.completed",
  "project": "demo",
  "task_id": "task_...",
  "agent": "codex",
  "status": "succeeded",
  "payload": {}
}
```

Append uses a dedicated audit lock, event-ID deduplication, one `os.write`, and
`fsync`. The reader maps old records to an in-memory v0 representation and never
rewrites them.

## Publish boundary

Review acceptance, publish authorization, and merge completion are three
different facts. An accepted review proves that one immutable snapshot was
approved; it never starts preflight or changes a target branch. `PublishService`
is the application boundary between review state and repository publication.
Core code calls the typed `PublishVCS` port and never constructs Git argv.

The traceable chain is:

```text
Task → Workspace → Validation → Snapshot → Review → Publish
```

## Publish proposal

An operator creates a proposal explicitly. Its source is always the accepted
review's exact `snapshot_commit`, never the task worktree's current `HEAD` or
working tree. Creation verifies the accepted review, linked passed validation,
snapshot fingerprint, source branch ancestry, and target policy. It persists at
`.ai/tasks/<task-id>/publishes/publish_<uuid>.json`; previous proposals are never
overwritten and missing directories are created lazily.

The compact lifecycle is `proposed → checking → ready → authorized → published`,
with visible `conflicted`, `validation_failed`, `failed`, and `cancelled` exits.
Only a fresh re-preflight can return a retryable blocked proposal to `ready`.

## Target branch policy

The default target is the canonical repository's attached current branch; no
`main` or `master` name is hard-coded. `VIRTUOSO_PUBLISH_TARGETS` is an optional
comma-separated exact allowlist. Without it, only that current canonical branch
is allowed. Git `check-ref-format`, a conservative character policy, local-head
resolution, and explicit rejection of `refs/*` and `origin/*` prevent revision
expression/ref injection.

## Conflict preflight

Preflight is non-destructive to the target. It checks repository validity,
source and target existence, canonical cleanliness, target/source ancestry, and
diff summary. Git creates a detached integration worktree at the observed target
head and runs a no-commit, no-fast-forward merge there. Conflict file names are
stored, but conflict content and raw Git output are not. Conflicts become
`conflicted`; no resolution is attempted.

## Integration workspace

Publish integration worktrees live under
`<projects-root>/.virtuoso/integration/<project>/<publish-id>/`. They are distinct
from task execution worktrees and start at the exact target head. Metadata keeps
the path, target, source, creation time, status, and bounded conflict names.
Conflict, validation-failure, and successful worktrees are preserve-first; this
release has no prune, cleanup, or retention operation.

## Integration validation

The existing `ValidationPipeline`, profiles, `ProcessRunner`, bounded summaries,
and `ValidationStore` are reused with the integration worktree as explicit cwd.
Integration validation creates a new history record with `purpose=integration`
and the publish ID. A fingerprint before and after validation detects unexpected
tracked or non-ignored mutations. Only a clean merge plus passed, unchanged
integration validation produces `ready`.

## Target freshness

Preflight stores `expected_target_head`. The repository-scoped shared
`virtuoso-worktrees.lock` serializes publication with snapshot and
worktree metadata operations, then Git rereads both target head
and canonical cleanliness. Any advance becomes `publish_target_stale`; Virtuoso
does not rebase, retry, or silently rerun preflight. Two proposals ready against
the same head therefore cannot both publish.

## Publish authorization

Authorization is an explicit operator operation and is durably recorded with
operator and timestamp before Git target mutation. Reviewer or coding-agent
identity cannot authorize. Web exposes the final POST only for `ready` records
and requires a browser confirmation. Telegram exposes read-only publish status;
it has no publish mutation command.

## Merge strategy

The only strategy is an explicit two-parent, no-fast-forward merge commit. Even
when the target could fast-forward to the snapshot, the merge commit preserves
review/snapshot provenance and provides a stable future revert reference. The
commit is created in the already validated integration worktree. If the target
is checked out in the canonical worktree, a final `--ff-only` move to that exact
merge commit updates its files safely; otherwise a compare-and-swap local ref
update uses the expected old head. Dirty canonical state blocks both paths. No
force, reset, stash, clean, automatic conflict resolution, or remote push exists.

## Publish crash recovery

`authorized` is intentionally restart-stable and never auto-merges. Read-only
reconciliation examines the integration `HEAD`, commit subject, exact parent
order (`target-before`, `snapshot`), and current target head. Only an exact proof
marks a crash-after-merge record `published`; an unchanged target leaves it
`authorized`, while ambiguity becomes the visible
`publish_reconciliation_uncertain` failure. A repeated publish call first runs
the same proof, so it cannot create a second merge commit.

Terminal `publish.completed` and `publish.failed` events use stable IDs in the
durable outbox. Missing terminal outbox records can be reconstructed from publish
history, and audit JSONL deduplicates by event ID. Audit payloads contain IDs,
heads, operator, result, reason, and merge commit—not patches or raw logs.

## Why review acceptance does not publish

Acceptance answers whether the snapshot is wanted. Publication additionally
depends on the current target, a conflict-free combined tree, integration tests,
target freshness, and permission to mutate a shared repository. Conflating these
decisions would turn review into an implicit merge capability.

## Why publish does not push remote

This boundary owns local canonical integration only. Remote selection,
credentials, protected-branch rules, force safety, and hosted-review semantics
are separate concerns; no push or GitHub PR integration is attempted.

## Principal model

Virtuoso normalizes actors as immutable typed `Principal` values. A principal
contains a stable ID, `operator`/`service`/`agent`/`system` type, display name,
gateway source, authentication state, and bounded non-secret attributes. New
review records store the principal ID in `reviewer`; publish authorization stores
it in `authorized_by`. Legacy values such as `web-operator` remain readable and
are never bulk-rewritten. Source describes where identity was resolved, not what
it may do.

## Authentication vs authorization

Authentication establishes who sent a request. Authorization decides whether
that principal may perform one capability in one scope. Telegram's
`ALLOWED_USER_ID` remains the authenticated-sender boundary; the resulting
`telegram:<numeric-id>` principal must separately have the command capability.
The local Web resolver selects its configured principal server-side, so query or
form data cannot select an identity.

## Capability registry

Known capabilities are a central enum covering task, workspace, validation,
review, publish, issue, supervisor, code-execution, and advisory-review actions.
Configuration rejects unknown names such as `publish.excute`. Sensitive
capabilities include `workspace.snapshot`, `review.decide`, and
`publish.execute`; publish execution is absent from the safe bootstrap policy
and must be explicitly configured.

## Role mapping

Roles are convenience sets of explicit capabilities. There is no inheritance or
policy DSL. The example config defines `viewer`, `operator`, `reviewer`,
`publisher`, and `coding-agent`; principals may combine roles for local
single-user use. Empty roles, unknown roles/capabilities, duplicates, and agent
grants containing operator decision capabilities fail closed at startup.

## Project scope

Each principal applies either to explicit validated project names or the sole
wildcard `*`. Authorization evaluates capability and project together. Global
resources such as supervisor health have no project scope. A principal may thus
review Project A without authority in Project B.

## Authorization service

`AuthorizationService` returns typed decisions and `require` raises controlled
`AuthorizationDenied`. Gateways use it for visibility and friendly denials;
high-risk application methods require a `Principal` and enforce it themselves.
Direct `CoordinationService` or `PublishService` calls cannot bypass review or
publish permission.

Denied mutations emit bounded `authorization.denied` audit events with principal
ID/type/source, capability, project, resource identity, and normalized reason.
Headers, cookies, tokens, bodies, and policy contents are not logged. Successful
reads do not create audit noise; mutation domain events carry principal identity
and capability.

## Gateway principal resolution

`ConfiguredWebPrincipalResolver` resolves `VIRTUOSO_WEB_PRINCIPAL` without
request input. `TelegramPrincipalResolver` maps an allowed sender to
`telegram:<id>`. Resolver interfaces isolate future session or external-provider
authentication from core policy; none is implemented here.

## Review vs publish permissions

`review.decide`, `review.rework`, and `review.reject` are separate from
`publish.propose`, `publish.preflight`, and `publish.execute`. A reviewer can
accept the immutable snapshot without permission to change the target. A
publisher can merge a ready proposal without permission to accept its review.
Local policy may grant both roles to one human; no mandatory two-person rule is
imposed.

## Agent authorization boundary

Agents may receive `code.execute` and `review.suggest`. Runtime policy rejects
`review.decide`, `review.rework`, `review.reject`, `publish.execute`, and
`publish.cancel` for `principal_type=agent`, even under a programmatically
misconfigured policy. An agent cannot accept or publish its own code; future
reviewer agents remain advisory.

## Audit identity

Review, snapshot, manual validation, task mutation, and publish payloads record
principal ID/type/source and capability. Historical identity is stored with the
decision and cannot change when policy changes. Reconciliation uses durable
authorizer identity but never gains permission to begin a merge.

## Local Web trust limitation

This is not multi-user Web authentication. On loopback, the configured Web
principal is a trusted local operator. Without an authorization file, bootstrap
permits local task/review work but omits publish capabilities. With external Web
binding and no explicit policy, it additionally disables review decisions.
External exposure requires a future real authentication layer; capability checks
alone do not authenticate remote users.

## Future external identity providers

The resolver and policy ports can accept future session/provider identities
without changing review/publish logic. OAuth, JWT, passwords, SSO, LDAP,
database users, and provider integrations are deliberately outside this release.

## Retention model

Retention answers when a durable artifact may become a cleanup candidate; it
does not delete. Strict schema-v1 `config/retention.json` contains explicit
categories with `eligible` and `min_age_seconds`. `auto_cleanup` must be false.
The shipped policy sets every category to `eligible=false`, so the default is
indefinite preservation even though conservative example ages are documented.
There is no timer, scheduler, background collector, or cleanup-after-publish
hook.

## Cleanup candidate model

`CleanupService` scans task workspaces and publish integration workspaces without
holding a repository lock or mutating Git. A typed candidate reports resource
type, category, path, branch, age, eligibility reason, warnings, bounded size
estimate, and a freshness snapshot. Active tasks/runs/publishes, nonterminal or
removed workspaces, missing provenance, corrupt histories, invalid ownership,
missing paths, dirty worktrees, and too-young or disabled categories are
preserved. Uncertainty is never eligibility.

Published task candidates additionally require the accepted review, exact
snapshot, publish record, and merge commit to remain durable. Rejected and old
rework generations require their own policy thresholds. Conflicted integration
workspaces have a distinct conservative category and are preserved by the
shipped policy.

## Cleanup plan

An operator with `cleanup.plan` creates an append-preserving project-local plan
under `.ai/cleanup/plans/cleanup_<uuid>.json`. The plan freezes action type,
resource, path, expected branch/HEAD/status, VCS fingerprint, metadata
fingerprint, policy ID, estimated bytes, creator, and warnings. Planning selects
only currently eligible candidates and performs no filesystem or Git mutation.
Branch deletion is never added to default plans.

The compact lifecycle is `ready → authorized → executed|failed`, with typed
support for `draft` and `cancelled`. Action identity and expected state are
immutable. Multi-action execution stops at the first failure; prior physical
removals are recorded honestly because destructive work cannot be rolled back.

## Dry-run

Candidate discovery and plan creation are the dry-run boundary. Web displays
what would be removed, what remains preserved, normalized reasons, ages,
branches, warnings, and best-effort estimated reclaim bytes. Size traversal is
bounded to 10,000 entries, does not follow symlinks, and never leaves the owned
runtime root.

## Cleanup authorization

`cleanup.read`, `cleanup.plan`, and `cleanup.execute` are separate capabilities.
`cleanup.delete_branch` is reserved for a future higher-risk branch operation.
Cleanup planning and execution are forbidden to agent principals in both config
validation and runtime policy. `CleanupService` enforces authorization itself,
so crafted Web requests or direct service calls cannot bypass the boundary.
Plans retain `created_by`; execution durably records `authorized_by` before any
removal.

## Workspace removal

Task and integration removal use VCS ports implemented by their existing Git
managers. Each operation resolves the metadata path inside its configured root,
verifies repository root and common directory, checks exact `git worktree list
--porcelain` ownership, expected attached task branch or detached integration
state, clean status, HEAD, and the plan fingerprint. Only then, under the shared
repository `virtuoso-worktrees.lock`, it runs exact `git worktree remove <path>`.
No `--force`, prune, reset, clean, stash, or recursive filesystem deletion is
used.

## Branch preservation

Removing a task worktree leaves its `virtuoso/task/...` branch intact. Branch
names and snapshot commits remain in durable workspace/review/publish history.
Although a distinct capability and action type reserve a future contract,
branch deletion is deliberately not implemented in this release. Remote refs
are never changed.

## Dirty-workspace safety

Any tracked, staged, unstaged, or untracked change after planning makes the
worktree dirty and blocks cleanup as `cleanup_workspace_dirty` or stale plan.
Virtuoso never tries to classify, stash, commit, reset, or discard those edits.
The operator-created file remains byte-for-byte present.

## Cleanup freshness

Before the first removal, every pending plan action is rediscovered and compared
against its immutable path, status, task/publish state, branch, HEAD, VCS
fingerprint, metadata fingerprint, and retention policy ID. Any mismatch fails
the whole plan as `cleanup_plan_stale` before new destructive work begins.
Same-repository Git mutations serialize briefly; candidate scans and different
repositories do not share a global lock.

## Cleanup crash recovery

An `authorized` plan never causes automatic next-action deletion on restart.
Read-only reconciliation may mark one pending action executed only when the
exact planned path is absent and Git no longer registers that exact worktree.
If all actions are thereby proven complete, it finalizes the plan; otherwise it
leaves remaining actions authorized for a new explicit operator execution.
Ambiguous ownership or stale registrations remain visible and preserved.

Repeated execution of an `executed` or `failed` plan returns the durable result
without another removal. Terminal `cleanup.completed` and `cleanup.failed`
events use stable outbox IDs and audit deduplication; event reconstruction never
starts cleanup.

## Durable history after physical cleanup

Physical removal never deletes workspace, validation, review, publish, snapshot,
branch, or cleanup-plan records. Workspace and integration metadata gain
backward-compatible `cleanup_status`, `removed_at`, and `cleanup_plan_id` fields.
Task detail therefore reports a removed workspace intentionally rather than
treating its missing path as corruption. The diff endpoint returns controlled
`workspace_removed`; commit-based historical diff is future work.

## Agent capabilities

Agent task capabilities are a closed `AgentTaskCapability` registry. The initial
taxonomy covers code generation/modification/refactoring/debugging, test
writing/fixing, architecture analysis, documentation, advisory review, and
shell execution. `config/agents.json` declares a non-empty, duplicate-free set
and a bounded `priority` for each adapter; unknown names fail startup. A legacy
config with no capability field receives only the conservative `code.modify`
default.

These values describe what an adapter can do. They are a separate type and
policy from operator authorization capabilities. In particular,
`review.suggest` never grants `review.decide`, and no agent capability grants
`publish.execute` or `cleanup.execute`.

## Task requirement resolution

`TaskRequirementResolver` is the typed boundary between durable task input and
agent routing. The current `CompositeTaskRequirementResolver` consumes only
explicit task metadata, the project-local routing policy, and the conservative
system default. It produces immutable `ResolvedTaskRequirements`; it never
reads task prose, invokes an agent, or chooses an adapter.

The supervisor order is claim, resolve, persist the resolution, link task
state, route, persist the decision, create the worktree, then execute. A
resolution failure therefore blocks the task as `requirement_resolution_failed`
before filesystem or agent-process creation. An invalid policy affects only
that project; other projects continue normally and a bounded runtime issue is
visible to the operator.

## Requirement sources

Every resolved value has a compact source record: `task_metadata`,
`project_policy`, or `system_default`. The source list is field/value based,
not a general provenance graph. Prompts, policy file contents, and credentials
are excluded from requirement audit events.

Task state retains the raw explicit required/preferred capabilities and agent
exclusions as user input. It links the latest `requirement_resolution_id`,
`routing_decision_id`, and selected agent; those links do not replace immutable
history.

## Project routing policy

An optional `<project>/.ai/routing.json` uses strict schema version 1:

```json
{
  "schema_version": 1,
  "required_capabilities": ["test.write"],
  "preferred_capabilities": ["architecture.analyze"],
  "preferred_agents": ["claude"],
  "excluded_agents": []
}
```

Missing policy is normal. Unknown fields, capabilities, agents, duplicates,
invalid types, `auto` as an agent key, and preferred/excluded overlap fail
closed. Policy files are loaded at each resolution, so a later attempt may use
a changed policy without rewriting earlier records.

## Resolution precedence

Resolution uses field-specific deterministic merge rules rather than a general
override hierarchy. Project policy supplies project invariants and preferences;
explicit metadata adds task-specific requirements and preferences. The system
default applies only when the combined required set is empty. Ordered unions
preserve first occurrence and remove duplicates.

## Required union semantics

Project-required and task-required capabilities are unioned. A task cannot
silently remove a project minimum. If both inputs are empty, `code.modify` is
the sole required capability. Every automatic candidate must still match the
entire resolved set.

## Preferred semantics

Project and task preferred capabilities are unioned. Each matched preferred
capability adds 1000 routing points after mandatory eligibility checks. A
preference can rank eligible agents but cannot make an ineligible agent
eligible.

## Agent exclusions

Project and task exclusions are unioned. Project exclusion also blocks an
explicit request for that adapter; it is treated as a policy constraint rather
than a scoring hint. Exclusion never falls back to an unavailable or
capability-mismatched candidate.

## Preferred agents

The project may name preferred adapters. An eligible preferred adapter receives
a fixed 101-point bonus: stronger than the maximum configured priority, weaker
than one preferred-capability match. Preferred adapters are not accepted from
raw task metadata in this release, and the bonus never bypasses enabled,
availability, exclusion, or required-capability checks.

## Resolution persistence

Every resolution is append-created under
`.ai/tasks/<task-id>/requirements/requirement_<uuid>.json`. It records task,
project, outer attempt, normalized sets, sources, creation time, stable event
ID, and the SHA-256 fingerprint of normalized policy JSON when a policy exists.
Retry and rework append new records; no prior record is overwritten. Existing
tasks with no link or history remain readable.

## Resolution vs routing

Requirement resolution answers what the task requires. `AgentRouter` receives
only a typed `ResolvedTaskRequirements` projection and answers which eligible
agent should execute it. The router does not interpret provenance or policy
files. `AgentOrchestrator` remains responsible for how the selected adapter is
executed, while principal authorization remains the separate boundary for who
may approve, publish, or clean.

## Automatic routing

`agent=auto` is a routing mode, not a configured adapter. After a supervisor
atomically claims a queued task, `AgentRouter` evaluates the current registry
before any execution worktree is created. A candidate must be enabled,
available, not excluded, and contain every required capability. If none qualify,
the task becomes `blocked` with `no_eligible_agent`; no workspace or agent
process starts.

## Explicit routing

An explicit agent remains authoritative. It must exist, be enabled, and be
available. Capability mismatch is recorded as an explicit operator override
rather than silently changing the agent. This preserves established CLI and
gateway behavior while exposing the mismatch in the immutable decision.

## Eligibility

Eligibility combines static registry configuration with the adapter's existing
executable/version probe. Disabled, unavailable, excluded, or required-
capability-mismatched automatic candidates cannot receive work. Reasons use
bounded normalized labels and do not contain task prompts, credentials, or
configuration dumps.

## Deterministic scoring

Required capability match is mandatory rather than scored. Among eligible
automatic candidates, the score is:

```text
(matched preferred capability count × 1000)
+ (preferred agent ? 101 : 0)
+ configured priority
```

Priority is an integer from 0 through 100, so a project agent preference beats
priority while one preferred capability beats both. Equal scores use ascending
stable agent key. There is no randomness, learned quality score, live pricing,
or network lookup.

## Availability

Availability is checked at routing time using `BaseAgentAdapter.detect()`.
Executable absence and unsupported version probes are normalized without
starting task execution. The Web Agents panel exposes enabled/available state,
the bounded version line, capabilities, and priority. Explicit unavailable
selection fails safely instead of choosing another agent.

## Routing persistence

Every selected or failed decision is append-created under
`.ai/tasks/<task-id>/routing/routing_<uuid>.json`. Records include mode,
resolved requirements, preferred/excluded agents, requirement resolution ID,
candidate eligibility/scores, bounded reasons, selected agent, attempt,
timestamp, and a stable event ID. Task state only links the latest decision;
immutable history is never overwritten. `routing.selected` and `routing.failed`
go to local audit handlers. They are not terminal task events and therefore do
not enter the terminal outbox.

The same audit-only policy applies to `requirements.resolved`,
`requirements.failed`, and `task.requirements_amended`. Requirement and routing
records are durable source data, while these non-terminal decisions do not use
the terminal task outbox.

## Retry/rework routing

An automatic task is re-evaluated on every newly claimed outer attempt, so a
retry or review rework first creates a new requirement resolution and then can
choose a different currently available eligible agent. A policy edit between
attempts is therefore deliberate and visible through distinct policy
fingerprints. Earlier requirement, routing, run, workspace, validation, and
review records remain. An explicit task retains its requested agent and records
new resolution and explicit decision records on the next attempt.

## Routing preview

The read-only preview path loads current project policy, resolves supplied
metadata, and runs the same registry and availability checks as actual routing.
It requires `task.read`, but creates no task, requirement record, routing
record, workspace, audit event, or process. Given identical configuration and
availability it returns the same candidate scoring and selection.

Queued, never-claimed tasks may have explicit requirement metadata amended by
a principal with `task.submit`. The amendment is rejected after the first
claim and emits a bounded audit event. No new authorization capability is
introduced solely for this narrow pre-claim operation.

## Requirement and routing link reconciliation

A crash may occur after append-only resolution or routing persistence but
before the latest ID reaches task state. Startup reconciliation links a record
only when task ID, project, current outer attempt, and resolution relationship
match exactly and there is one unambiguous candidate. Competing records or a
failed decision produce an operator-visible issue; reconciliation never guesses
or rewrites history.

## Router vs fallback

Routing selects the first adapter before workspace creation. Orchestrator
fallback remains an intra-attempt response to normalized execution failure and
uses the same workspace generation. A configured fallback is skipped unless it
also declares all task-required capabilities and is currently available.
Fallback does not create a routing decision or overwrite the original routing
history; run attempts still record the adapter that actually executed.

## Authorization capabilities vs agent capabilities

Operator authorization answers whether a principal may submit, review,
publish, or clean a project resource. Agent task capability routing answers
whether an adapter is eligible for a kind of coding work. They use distinct
enums, registries, services, and configuration. Agent principals remain denied
review decisions, publish execution, and cleanup execution even if an adapter
declares advisory `review.suggest`.

## Advisory requirement analyzer

`TaskRequirementAnalyzer` is an optional advisory port that may inspect bounded
task text. It is invoked only by an explicit operator action and never by task
submission, claim, retry, or rework. Analysis creates no workspace, launches no
coding adapter, edits no repository file, and calls neither resolver nor router.

## Suggestion vs resolution

`RequirementSuggestion` is untrusted advice. `ResolvedTaskRequirements` remains
the authoritative output of deterministic system/project/task composition.
Only an accepted or modified operator decision copies typed capability values
into pre-claim task metadata. `AgentRouter` continues to receive only a resolved
typed projection and never sees task prose, analyzer identity, prompt, or
confidence.

## Structured analyzer output

Analyzer stdout must be one strict schema-v1 JSON object containing known
required/preferred agent capabilities, a closed task kind, confidence from 0
through 1, and a concise reason of at most 2000 characters. Unknown fields or
capabilities, duplicates, required/preferred overlap, invalid kind/confidence,
oversized or empty reason, invalid JSON, and output over 16 KiB are rejected.
Confidence is display metadata, never a routing score or acceptance threshold.

## Analyzer adapters

Analyzer configuration is separate from `agents.json`. The shipped
`config/analyzers.json` has no default and no enabled analyzer. A configured CLI
adapter uses the shared `ProcessRunner`, an argv list, one explicit `{prompt}`
placeholder, and a bounded timeout; it never uses a shell. Virtuoso ships no
hard-coded Codex, Claude, or Gemini analyzer argv, so no unverified vendor CLI
contract is assumed. Multiple configured analyzers are selectable, but no
voting or automatic combination occurs.

The prompt contains only bounded task text, project name, known capabilities,
the four routing-policy summary lists, and the JSON output contract. It excludes
authorization policy, environment values, tokens, Git credentials, repository
contents/history, and requests only a concise reason—not hidden reasoning.

## Suggestion lifecycle

Original records are append-created as `generated` or `failed` under
`.ai/tasks/<task-id>/suggestions/suggestion_<uuid>.json`. Operator decisions are
separate immutable records under `suggestions/decisions/decision_<uuid>.json`.
Effective views expose `accepted`, `modified`, `rejected`, or `superseded`
without overwriting analyzer output. Multiple analysis actions append history;
there is no automatic retry.

## Source fingerprint/freshness

Each suggestion hashes normalized task Markdown, requested agent, explicit
required/preferred capabilities, and exclusions. Acceptance rechecks this
SHA-256 fingerprint under the task lock. Description or metadata amendment makes
old advice stale; stale or already-claimed tasks fail before metadata mutation.
Accepted suggestion and decision IDs are validated together when task state is
read.

## Operator acceptance

`requirements.analyze` permits explicit analysis; `requirements.decide` permits
accept, modify, or reject. Both are service-enforced and project-scoped. Agent
principals are hard-denied these capabilities even if misconfigured. Exact
acceptance applies the suggestion's capability sets only while the task is
queued and never claimed. Confidence 1.0 changes nothing by itself.

## Modified acceptance

Modify-and-accept validates operator-selected values against the closed
`AgentTaskCapability` registry, persists them on a separate decision record,
and links that decision from task state. The original suggestion remains
historical input. Rejection records principal and reason but does not mutate
task requirements.

## Advisory provenance

Accepted task state stores both suggestion and decision IDs. The next
resolution attributes applied capability values to
`accepted_advisory:<suggestion-id>` and adds an explicit advisory source marker.
This preserves the Task → Suggestion → Operator decision → Resolution → Routing
chain. `decided_by` is the immutable principal ID; analyzer name/version remain
separate from operator identity.

## Composition version

Every new requirement resolution declares `composition_version: 1`. Legacy
records without the field read as version 1. The version identifies the
system-default/project-policy/task-metadata/accepted-advisory composition
contract independently from record schema and policy fingerprint.

## Analyzer failure isolation

Unavailable executable, timeout, nonzero exit, invalid JSON, and schema failure
produce a bounded durable `failed` suggestion plus audit visibility. They never
change task status or metadata. The task can still follow its deterministic
explicit/project/default requirements; analyzer retries require another
operator action.

## Why router remains deterministic

AI output cannot construct a routing request. Only operator-linked metadata
enters the existing deterministic resolver, after which required eligibility,
preference scoring, priority, and stable tie breaking remain unchanged.
Suggestion preview runs current deterministic resolution/routing without
persisting a decision, task, workspace, event, or process.

## Future planner/analyzer composition

The analyzer port may later support another advisory provider or planner, but
versioned composition and explicit operator acceptance remain the integration
boundary. This release adds no keyword/regex classifier, embeddings,
decomposition, DAG, reviewer agent, ensemble, learned router, or automatic
acceptance.

## Advisory reviewer

`AdvisoryReviewer` is an optional, vendor-neutral port invoked only by an
authorized operator after an explicit snapshot. It receives bounded evidence
and returns an immutable `ReviewSuggestion`; it cannot mutate `ReviewRecord`,
task lifecycle, routing, requirements, publish proposals, or target refs.

## Review suggestion vs review decision

An AI verdict is `looks_good`, `needs_changes`, `high_risk`, or `uncertain`—
never accepted or rejected. Human `ReviewRecord` remains the sole source of
Accept, Rework, and Reject. A human decision may optionally link the advisory
suggestion it considered, but the decision principal and capability remain the
authoritative audit identity. Confidence 1.0 still has no lifecycle effect.

## Structured findings

Reviewer schema v1 is strict JSON. Each bounded finding carries a unique ID,
closed severity/category values, optional repository-relative file and complete
line range, title, evidence message, and suggested action. Unknown fields,
taxonomy values, duplicate IDs, unsafe paths, invalid ranges, excessive count,
or oversized text fail the advisory run without changing human review state.

## Reviewer evidence

Evidence is the exact `base_revision..snapshot_commit` Git diff, changed-file
names, bounded task Markdown, validation status/check summaries, and bounded
project conventions. The live dirty workspace, authorization policy,
environment, credentials, unrelated files, and full history are excluded.
Validation remains authoritative and is not changed by reviewer interpretation.

## Snapshot-bound review

Review execution requires a durable snapshot and verifies that the workspace
HEAD is that commit. Suggestions live under
`.ai/tasks/<task-id>/review_suggestions/review_suggestion_<uuid>.json` and record
workspace, snapshot, reviewer identity/version, evidence fingerprint, stable
event ID, verdict, confidence, summary, and findings. Multiple runs append
history; no voting or automatic combination occurs.

## Reviewer freshness

The source fingerprint covers snapshot commit, base revision, validation ID,
task-source fingerprint, and conventions fingerprint. Human decision linking
rebuilds and compares the current evidence identity. A new snapshot, validation,
task source, conventions, review generation, or rework makes old advice stale.
Stale evidence remains readable history but cannot be linked as current evidence.

## Self-review prohibition

Reviewer definitions map separately to an agent key. The implementing agent may
not review its own snapshot; the check occurs before adapter invocation and has
no override in this release. This prevents a coding identity from manufacturing
its own independent-looking evidence.

## Cross-agent review

Operator selection may be explicit or `auto`. In both modes the configured
reviewer must be enabled, provider-valid, agent-available, declare agent task
capability `review.suggest`, and differ from the actual completing agent.
Voting, consensus, learned scoring, and reviewer fallback are deliberately
absent.

## Reviewer authorization

Project-scoped `review.advisory.read` controls evidence visibility and
`review.advisory.run` controls invocation. The latter is service-enforced and
hard-denied to agent principals even if policy is misconfigured. It does not
grant `review.decide`, `publish.execute`, or `cleanup.execute`; the authorization
capability namespace remains separate from agent task capability
`review.suggest`.

## Context redaction

Analyzer and reviewer adapters share a `ContextRedactor` port. The conservative
implementation excludes known secret-bearing sources, redacts common secret-key
assignments and mapping keys, and bounds all text. It is a defense-in-depth
context boundary rather than a claim of perfect secret detection.

## Reviewer failure isolation

Unavailable executable, timeout, nonzero exit, invalid JSON/schema, and output
overflow create bounded durable `failed` suggestions and audit events. They do
not block manual Accept, Rework, or Reject and are retried only by another
operator action. Orphan advisory links and append-before-link requirement
decisions become operator-visible issues; history is never guessed or rewritten.

`ProcessRunner` drains stdout and stderr concurrently into optional byte-bounded
buffers. On overflow it terminates the subprocess and returns `output_limit`,
preventing analyzer/reviewer output from accumulating unbounded memory while
preserving compatibility for callers that omit limits.

## Why advisory review cannot publish

Advisory reviewer events use audit plus immutable records, not a business-
terminal outbox. Only a human accepted `ReviewRecord` can make a snapshot
publish-proposal eligible, and only the separate explicit publish authorization
can mutate a target. Running or reading an AI review never proposes, authorizes,
merges, or pushes anything.

## Reviewer selection

`ReviewerRouter` answers only who should produce advisory evidence. A typed
request binds task, project, workspace, exact snapshot, actual completing agent,
requested mode, preferences, and exclusions. A typed decision records every
candidate, the selected reviewer or bounded failure reason, policy fingerprint,
context version, and stable event ID. It never writes a human `ReviewRecord`.

## Reviewer eligibility

Eligibility is fail-closed: reviewer configuration and provider contract must be
enabled and valid; the mapped agent must be enabled, available, supported, and
declare `review.suggest`; project/operator exclusions must not apply; and the
mapped agent must not be the implementer. Capability mismatch, disabled state,
missing executable, or uncertainty excludes the candidate.

## Self-review separation

Self-review compares the reviewer definition's `agent_key` with durable
`TaskState.completed_by`, not the originally requested agent. This remains
correct when the orchestrator fallback completes the task. Legacy task records
without `completed_by` conservatively use their current/selected agent. The
constraint has no explicit-mode override.

## Reviewer project policy

Optional `.ai/review-routing.json` schema v1 contains only
`preferred_reviewers` and `excluded_reviewers`. Names must exist in the reviewer
registry, duplicates and `auto` are rejected, and a reviewer cannot be both
preferred and excluded. Normalized JSON has a SHA-256 fingerprint stored with
the decision. Missing policy is normal; malformed policy fails only that review
selection.

## Reviewer deterministic scoring

Eligibility is mandatory before scoring. An eligible project/operator-preferred
reviewer receives 1000 points, then the configured reviewer priority (0–100) is
added. Descending score is followed by ascending reviewer key. Availability,
historical findings, human decisions, prose, randomness, and learned quality do
not alter the score.

## Explicit reviewer

An explicit reviewer bypasses preference ranking but not eligibility,
availability, project exclusion, capability, provider-contract, or separation
checks. An ineligible explicit request persists a failed selection decision and
returns a controlled lifecycle conflict before reviewer process invocation.

## Automatic reviewer

`reviewer=auto` is a mode, never a registry entry. The highest-ranked eligible
reviewer is selected deterministically. If none exists, a failed advisory record
with `no_eligible_reviewer` is visible, while human Accept/Rework/Reject remains
available and task/review lifecycle state is unchanged.

## Reviewer selection history

Decisions append under
`.ai/tasks/<task-id>/reviewer-routing/reviewer_routing_<uuid>.json`. They are
persisted before process invocation and never overwritten. Every rerun and new
snapshot creates a new decision; malformed records become quarantine issues and
are neither guessed nor deleted. This small metadata is preserved indefinitely
by default.

## Reviewer selection vs review suggestion

Selection records answer who should review. `ReviewSuggestion` records answer
what that reviewer found and link the selection ID, mode, reason, policy
fingerprint, and exact snapshot. Coding routing history and task requirements are
not read or mutated by advisory output.

## Reviewer context version

Both selection and suggestion persist `reviewer_context_version=1`. Future
context composition changes create new versioned evidence without invalidating
or rewriting historical suggestions.

## Provider contract verification

Reviewer definitions require exactly one `{prompt}` placeholder, bounded timeout
and limits, a 0–100 priority, and an argv-only adapter. Selection checks that the
configured executable exists (or that an explicitly injected provider instance
is present) before agent availability. No shell or unverified vendor preset is
introduced.

## Second opinions

Operators may rerun `auto` with a previous reviewer excluded or explicitly run a
different eligible reviewer. Every selection and suggestion remains immutable.
There is no rotation, voting, aggregation, or consensus; the human decision is
still singular and authoritative.

## Why reviewer selection cannot decide review

`review.advisory.run` authorizes only advisory selection and invocation. Agent
principals remain hard-denied `review.decide`, `publish.execute`,
`cleanup.execute`, `plan.decide`, and `plan.publish.execute`. Even
`looks_good` at confidence 1.0 leaves the human review pending and creates no
task- or plan-level publish proposal.

## Goal model

A `Goal` is a project-local, durable statement of operator intent, not an
executable task. It records its stable internal ID, project, bounded title and
description, creating principal, timestamps, and derived open/active/completed/
blocked status. Goal history lives below `.ai/goals/<goal-id>/` and links every
proposal, decision, approved version, node task, and execution result.

## Advisory planner

`AdvisoryPlanner.plan(PlannerContext)` is a vendor-neutral port. Configured CLI
adapters use argv-only `ProcessRunner`, bounded stdout/stderr, the shared
`ContextRedactor`, and strict JSON. Planner context version 1 contains only the
bounded goal, project routing-policy summary, known agent task capabilities and
agent keys, and project conventions. Planners cannot create worktrees, tasks,
reviews, publishes, or authorization decisions. Shipped `config/planners.json`
has no enabled planner and planning runs only on explicit operator action.

## Plan proposal vs approved plan

A generated `PlanProposal` is immutable advisory evidence, even at confidence
1.0. Approval, modification, and rejection are separate human decisions.
Approve or Modify & Approve creates an immutable `ApprovedPlanVersion`; Reject
creates no version or task. Approval itself still does not execute anything:
the operator must separately activate the approved version.

## Plan versioning

Approved versions have an internal version ID, monotonic display version,
parent-version link, source proposal, decision principal/reason, and stable
event ID. A generated proposal is checked against a fingerprint of goal text,
project-policy identity, and `planner_context_version: 1`. Changed input makes
the proposal stale. An approved/active version must settle before a later
version can supersede it; old proposals, versions, decisions, tasks, and links
are never overwritten.

## DAG invariants

Schema-v1 planner output has bounded nodes and completion-only edges. Node keys,
titles, descriptions, requested agents, and typed requirement sets are strictly
validated. Unknown capabilities/agents/fields/nodes, duplicates, self-edges,
cycles, excessive counts, excessive text, invalid confidence, and malformed JSON
fail before any plan or task mutation. Human-edited plans pass the same parser
and DAG validation.

## Node materialization

Explicit activation deterministically maps each `(approved version, node)` to
one existing Virtuoso task. Durable node-task links make activation idempotent
and permit exact crash reconciliation if task creation completed before link
creation. Ambiguous identity is fail-closed. Node requirements enter existing
task metadata, then pass through the existing requirement resolver and router;
the planner never bypasses either boundary. All node tasks are visible
immediately, but only dependency-ready nodes become queued.

## Dependency scheduler

`PlanService` contains a deterministic scheduler over approved DAG, task, and
human ReviewRecord state. It identifies ready nodes, releases their already
materialized task records, propagates permanent dependency blocks, and derives
plan completion. It does not plan, route agents, decide reviews, or publish.
Supervisor polling reconciles plans before claiming queued work, while human
review decisions trigger prompt reconciliation.

## Review-gated dependencies

A completion edge is satisfied only by a human `accepted` ReviewRecord with an
exact snapshot commit—not by successful execution or validation alone. Pending
review and rework keep downstream nodes waiting; a later accepted generation
releases them using its latest accepted snapshot. Rejection, terminal execution
failure, or an uncertain dependency/composition state blocks downstream work.
There is no automatic skip, retry, review, or re-plan.

## Dependency snapshot composition

Before a downstream workspace is created, the service resolves all transitive
accepted dependency snapshots. `GitWorktreeManager` starts from canonical HEAD
in a new isolated task worktree, applies those exact commits with non-committing
Git operations, and creates one synthetic local composed-base commit. Canonical
files, branch, and ref are not changed. The downstream task starts from that
composed base; its validation, diff, and snapshot therefore describe only the
node's own changes relative to the accepted dependency state.

## Composed base

Workspace metadata durably records `dependency_snapshots`, deterministic
`composition_order`, `composed_base_commit`, and bounded conflict filenames.
Transitive dependencies are topologically ordered; independent nodes use stable
internal node-ID order. Exact source commits and the synthetic commit preserve
the chain from downstream work back to every accepted upstream snapshot.

## Dependency conflicts

If dependency snapshots cannot compose cleanly, the downstream agent is never
started. The task and plan become blocked with `dependency_conflict`, the
isolated worktree is preserved for inspection, and canonical state remains
unchanged. Virtuoso does not resolve, abort-and-retry, rebase, reset, clean, or
publish conflicts automatically.

## Plan completion and re-plan

Plan execution completes when every node has a human-accepted review. Publish is
not part of this completion predicate. A rejected/failed/conflicted dependency
blocks the plan. Re-plan is another explicit proposal and human decision; no
automatic re-plan occurs and previous version history remains immutable.

## Human approval and planner authorization

Project-scoped `plan.read`, `plan.generate`, `plan.decide`, and `plan.execute`
capabilities separate visibility, advisory invocation, authoritative human
decision, and task activation. Agent principals are hard-denied `plan.decide`
and `plan.execute`, even if policy is misconfigured. Planner identity is merely
the advisory producer; operator principal identity is stored on every decision.
Web mutations are POST-only, and Telegram exposes only `/planstatus`.

## Why plan completion does not publish

An accepted DAG proves that its planned nodes reached human-approved snapshots
in isolated history. It does not authorize a canonical target mutation. No plan
action creates a publish proposal, runs publish preflight, merges, or pushes.
Individual publish remains a separate explicit operator boundary; a future
plan-level integration proposal must preserve the same freshness, validation,
conflict, and authorization rules.

## Plan-level integration

A review-complete approved DAG is eligible for an explicit plan integration,
but completion creates no integration or publish automatically. The application
service verifies the latest non-superseded plan version, completed execution,
exact node-task links, terminal-success task state, human accepted review, and
workspace snapshot identity before freezing any source.

## Accepted DAG snapshot set

`PlanIntegrationRecord` immutably stores a topologically ordered mapping from
node ID to task, workspace, review, snapshot commit, and snapshot parent/base
revision. It also keeps each node's bounded changed-file/insert/delete summary.
Later plan versions or policy changes cannot alter this source set; they create
new integration history and supersede older records without deleting them.

## Plan composition

Plan composition starts an isolated detached worktree at the validated target
HEAD. For every node in deterministic topological order, Git applies only that
snapshot commit's single-parent delta with `cherry-pick --no-commit`. This
provenance-aware rule deliberately does not replay the snapshot's composed-base
ancestry, so accepted dependency changes embedded in downstream history are not
duplicated. Independent nodes use stable internal node-ID order. A single local
synthetic integration commit represents the final DAG state and has target HEAD
as its sole parent. Canonical files and refs remain unchanged.

## Plan integration validation

The existing `ValidationPipeline` runs in the committed plan integration
workspace with `purpose=plan_integration`. Its fingerprint binds workspace HEAD
and cleanliness before and after checks. Required check failure or workspace
mutation produces `validation_failed`, and no plan publish proposal can be
created. Projects may select a named profile through strict schema-v1
`.ai/plan-validation.json`; absence reuses the configured default profile,
including its safe no-check behavior.

## Plan publish proposal

A ready integration commit becomes an immutable `PlanPublishRecord` only by an
explicit operator action. The record names goal, approved version, integration,
source commit, target branch, expected target HEAD, isolated preflight workspace,
authorization identity, merge provenance, and terminal event. Task-level
`PublishRecord` semantics remain unchanged; both flows share the same target,
worktree, locking, merge, and graph-proof infrastructure without pretending a
plan is one task snapshot.

## Plan target freshness

The target branch uses the existing strict local branch validation and allowlist;
main/master are not hard-coded. Integration freezes its base target HEAD,
proposal checks it, preflight checks it again, and actual merge performs an
atomic final check under the repository lock. Any advance yields
`plan_publish_target_stale`; there is no automatic rebase, integration replay,
or retry.

## Plan publish authorization

`plan.publish.propose`, `plan.publish.preflight`, and `plan.publish.execute` are
separate project-scoped capabilities enforced by the service. Agent principals
are hard-denied all three. Integration readiness and clean preflight do not
authorize mutation. Only an explicit operator Publish action persists
authorization and may enter the ref-update boundary. Telegram remains read-only.

## Plan merge provenance

The publish integration worktree performs a deterministic `--no-ff` merge of
the synthetic plan integration commit. The resulting commit has exactly two
parents: target-before and the plan integration commit. Target advancement is
serialized with task publishing through the repository worktree lock. This
preserves the complete Goal → Version → Node → Review/Snapshot → Integration →
Validation → Publish → Merge chain.

## Plan publish crash recovery

If a crash occurs after authorization but before merge, restart never begins a
merge automatically. If the exact merge commit exists and target already points
to it, reconciliation verifies the publish ID and exact two-parent graph and
finalizes the record. If the commit exists before target movement, another
explicit Publish action may atomically advance the still-fresh target. Changed
or ambiguous graphs fail visibly; repeated publish produces one merge.

## Plan retention

Retention adds preserve-first categories for completed/blocked composed task
bases, plan integration workspaces, and plan integration conflicts. Plan
composition and publish worktrees enter ordinary read-only candidate discovery,
strict ownership/fingerprint checks, immutable cleanup plans, explicit cleanup
authorization, and exact Git worktree removal. Shipped policy keeps every new
category ineligible, and no scheduler or automatic cleanup was added.

## Plan cancellation and supersession

An operator may cancel an approved/active/blocked plan only when no node is
running, cancel-requested, or retry-waiting. Remaining queued/waiting nodes are
durably blocked with `plan_cancelled`, cancellation identity/time are recorded,
and scheduler reconciliation no longer releases them. Completed/superseded plans
cannot be cancelled. A later approved version can supersede only a settled
completed/blocked/cancelled version; history and old integrations remain.

## Why plan completion does not publish

Plan completion proves human review coverage of every approved node, not that
their exact combined state passes integration checks against a fresh target and
not that an operator authorized target mutation. Integration, validation,
proposal, preflight, and Publish remain distinct POST-only actions. Successful
local merge performs no remote push.

## Gateways and configuration

`server.py`, `telegram_bot.py`, and `orchestrator.py` remain compatibility
entrypoints. Real gateway implementations live in `virtuoso/gateways/` and call
`CoordinationService`; they do not write task files or launch raw child
orchestrators.

Important environment variables:

- `VIRTUOSO_WEB_HOST` defaults to `127.0.0.1`.
- `VIRTUOSO_ALLOW_EXTERNAL_WEB=true` is required for a non-loopback bind.
- `VIRTUOSO_WEB_PORT` defaults to `8000`.
- `VIRTUOSO_MAX_UPLOAD_BYTES` defaults to 10 MiB.
- `VIRTUOSO_PROJECTS_ROOT`, `VIRTUOSO_AGENT_CONFIG`, `VIRTUOSO_PLUGIN_ROOT` may
  override their repository defaults.
- `VIRTUOSO_ANALYZER_CONFIG` selects the separate strict analyzer registry;
  shipped configuration is disabled and has no default analyzer.
- `VIRTUOSO_REVIEWER_CONFIG` selects the separate strict advisory reviewer
  registry; reviewer definitions may set priority 0–100, and shipped
  configuration is disabled with no default reviewer. Optional project-local
  `.ai/review-routing.json` adds deterministic preferences and exclusions.
- `VIRTUOSO_PLANNER_CONFIG` selects the separate strict advisory planner
  registry; shipped configuration is disabled and has no default planner.
- `VIRTUOSO_SUPERVISOR_ENABLED` defaults to `true`.
- `VIRTUOSO_SUPERVISOR_POLL_SECONDS` defaults to `1`.
- `VIRTUOSO_SUPERVISOR_LEASE_HEARTBEAT_SECONDS` defaults to `5`.
- `VIRTUOSO_SUPERVISOR_LEASE_TIMEOUT_SECONDS` defaults to `30`.
- `VIRTUOSO_SUPERVISOR_STANDBY_POLL_SECONDS` defaults to `2`.
- `VIRTUOSO_SUPERVISOR_DRAIN_SECONDS` defaults to `30`.
- `VIRTUOSO_HEARTBEAT_SECONDS` defaults to `30`.
- `VIRTUOSO_ORPHAN_AFTER_SECONDS` defaults to `120`.
- `VIRTUOSO_ORPHAN_POLICY` defaults to `blocked`; `retry` is explicit opt-in.
- `VIRTUOSO_MAX_RETRIES` defaults to `0` (no automatic retry).
- `VIRTUOSO_RETRY_DELAY_SECONDS` defaults to `30`.
- `VIRTUOSO_CANCEL_GRACE_SECONDS` defaults to `5`.
- `VIRTUOSO_EVENT_OUTBOX_RETRY_SECONDS` defaults to `30` and controls event
  delivery retry independently from task retry.
- `VIRTUOSO_WORKSPACE_MODE` defaults to `shared`; set `worktree` to enable
  isolated Git execution. A worktree creation failure blocks rather than
  falling back.
- `VIRTUOSO_WORKTREE_ROOT` defaults to
  `<projects-root>/.virtuoso/worktrees` and must resolve inside projects root.
- `VIRTUOSO_MAX_PARALLEL_TASKS` defaults to `1` and bounds concurrent supervisor
  workers. Shared mode still forbids same-project parallel execution.
- `VIRTUOSO_PUBLISH_TARGETS` optionally lists exact allowed local target branches;
  the safe default is the canonical attached branch only.
- `VIRTUOSO_INTEGRATION_ROOT` defaults to
  `<projects-root>/.virtuoso/integration` and must remain inside projects root.
- `VIRTUOSO_AUTHORIZATION_CONFIG` selects strict schema-v1 authorization JSON.
  Repository-local `config/authorization.json` is loaded by default when present;
  otherwise a restricted compatibility policy is generated.
- `VIRTUOSO_WEB_PRINCIPAL` defaults to `operator:local` and is resolved only on
  the server.
- `VIRTUOSO_RETENTION_CONFIG` defaults to repository-local
  `config/retention.json`. The loader refuses automatic cleanup and unknown or
  incomplete categories.
- `VIRTUOSO_TELEGRAM_DEFAULT_AGENT` may select a registry key or `auto`; when
  absent, Telegram preserves the configured registry default.
- `TELEGRAM_BOT_TOKEN` and `ALLOWED_USER_ID` are required only to start Telegram.

Secrets are read from the process environment and are not written to config or
logs.

## Testing

Run all automated tests with:

```bash
python3 -m unittest discover -s tests -v
```

Tests use temporary directories, fake agents, and local subprocesses. They never
invoke a real agent API.

## Deliberate limitations

- Worktree mode requires a clean canonical Git repository with a usable `HEAD`;
  non-Git and dirty repositories are blocked without shared-mode fallback.
- Workspace and integration branches/worktrees are preserved locally; there is
  no automatic review, publish, conflict resolution, cleanup, prune, or branch
  deletion.
- Publishing never pushes a remote and automatic rollback/revert is not exposed.
- Same-attempt fallback shares prior agent mutations in its workspace.
- The supervisor is a local independent process, not a distributed queue.
- Restart-time termination of a surviving arbitrary PID is POSIX-only; Windows
  leaves the durable cancel request visible instead of claiming success.
- No remote orchestrator, broker, database, Redis, Celery, or Kubernetes.
- Plugin permission declarations are not yet enforced.
- Plugin idempotence is declared but does not yet have an execution ledger.
- Agent-generated source code is intentionally not auto-committed.
- Web has no multi-user authentication; safety currently relies on loopback bind.

## Plan evolution

An approved plan is an immutable version, never a mutable “current plan” row.
Evolution is an explicit chain: operator re-plan request, advisory proposal,
deterministic comparison, human decision, approved successor version, and a
separate activation transition. The predecessor remains readable throughout.

## Re-plan request

`PlanReplanRequest` binds a bounded reason and requesting principal to an exact
source version fingerprint. Only `plan.decide` authority can create it. A
blocked or completed plan does not invoke a planner by itself; approved, active,
blocked, completed, and cancelled current versions may be explicit sources.

## Plan comparison

`PlanComparison` is immutable metadata. It records added, removed, modified, and
unchanged node lineages; independently records added/removed edges; and carries
structured required/preferred capability and requested-agent changes. Runtime
task/review state is evidence for protection and reuse, not an authoritative
node field.

## Node lineage

`node_id` remains the version graph identity and `lineage_node_id` is the stable
logical identity. Re-plan parsing preserves an existing identity only when the
planner preserves the exact source `node_key`; no LLM or fuzzy semantic matcher
is used. New keys receive new identities.

## Plan impact

Impact is deterministic display metadata: no change is `none`; description-only
change is `low`; structural, routing, or independent-node change is `medium`;
and accepted-node definition/removal or edge change around accepted work is
`high`. Impact never approves or rejects a plan.

## Accepted-node protection

Title, description, required/preferred capabilities, requested agent,
review-required, and publish-required are authoritative. Changing or removing
an accepted lineage is highlighted as high impact and approval requires an
explicit operator acknowledgement. Confidence, including 1.0, grants no
authority.

## Snapshot reuse

An unchanged accepted lineage may link v2 to the exact historical task,
workspace, review, snapshot commit, and source version. The link is provenance,
not a mutation or copy of the old task. The scheduler treats that exact accepted
snapshot as already satisfied and does not execute it again.

## Dependency-aware reuse

Reuse additionally requires an unchanged dependency-lineage set, reusable
dependency snapshots with exact identities, no rework/rejection after the
accepted review, and complete workspace provenance. Any failed check yields an
explicit `rerun` action and a new version-scoped task. Thus changing `A → C` to
`A + B → C` invalidates C even when C's own definition is unchanged.

## Plan transition

`PlanTransition` durably binds from/to versions, the final approved comparison,
and per-lineage `reuse`, `rerun`, `new`, or `removed` decisions. Its compact
lifecycle is proposed, approved, activated/blocked, then completed or failed.
The migration plan is immutable while status and bounded diagnostics advance.

## Version activation

Approval does not activate. Activation revalidates reuse provenance, blocks on
running/retry/cancel-requested or human-review-pending source work, reconciles
deterministic task IDs, supersedes the source, and marks the successor active.
Repeated activation is idempotent and partial task/link materialization is
reconciled without duplicates. No running process is killed.

## Superseded plan scheduling

Only an active or blocked execution may be reconciled. A superseded execution
returns without materialization or release. Its queued/waiting nodes are kept as
historical tasks and marked `plan_superseded`; accepted snapshots and completed
task history remain untouched.

## DAG visualization

The goal visual view has a bounded version selector, historical read-only
labels, textual execution/review states, dependencies, agent/implementer,
reviewer, blocked reason, migration action, requirements, task identity, and
reuse provenance. The comparison view renders `+`, `−`, `~`, `=`, and rerun
cards plus node, edge, capability, impact, and accepted-work details. HTML is
escaped and color is never the only state signal; the Phase 14 node cap keeps
the server-rendered CSS graph finite.

## Plan-version publish freshness

Integration validation, publish proposal creation, preflight, and publish all
verify the bound version is the newest intended version. Activating v2
supersedes non-published v1 integrations and publish proposals. A v1 publish
therefore fails with a controlled stale/superseded result. Already published
records, merge commits, target heads, and integration provenance remain immutable
history.

## Why re-planning is operator controlled

Execution failure and blocked state are observations, not authority. Automatic
re-planning could silently replace accepted definitions, cancel work, or turn a
model suggestion into execution. Virtuoso therefore keeps request, proposal,
comparison, approved version, active version, execution, integration, and
publish as separate authorization boundaries. Planner principals can propose;
they cannot request a human re-plan, approve, activate, review, cancel, or
publish.

## Typed artifacts

`TaskArtifact` is an immutable, bounded, schema-versioned information record.
The initial closed type set is `architecture_decision`, `research_summary`,
`implementation_notes`, `test_strategy`, `interface_contract`, `review_notes`,
and the text/metadata-only `generic_note`. Raw stdout/stderr is never interpreted
as an artifact and an artifact is never treated as executable content.

## Artifact lifecycle

An agent may write the reserved `.virtuoso-artifacts.json` schema-v1 manifest in
its own active workspace. Virtuoso consumes and removes that control file before
workspace diff collection, binds each draft to the successful attempt/run, then
validates it. Existing agents may omit the manifest. Validation does not imply
acceptance; an operator separately accepts or rejects the immutable artifact.
Failed or reworked source execution cannot make a draft authoritative.

## Artifact schemas

Every type has an exact payload field set and scalar/list contract. Unknown
types, missing or extra fields, nested arbitrary structures, blank strings,
oversized values, excessive lists, excessive artifacts, and malformed manifests
fail deterministic validation. Configuration bounds individual artifact bytes,
summary/list/item sizes, artifacts per task, and total handoff context bytes.

## Artifact provenance

Each artifact binds project, task, attempt, durable run, execution-result
fingerprint, agent, workspace, optional code snapshot, rework generation, and
plan version/node when present. A code-changing workspace requires a finalized
snapshot before acceptance; a non-code task may instead be bound to its exact
successful attempt and execution-result fingerprint. The validation record
captures a snapshot finalized after draft generation without mutating the draft.

## Artifact acceptance

Acceptance and rejection are separate append-only `ArtifactDecision` records.
The default and only enabled policy is manual acceptance. `artifact.accept` is
operator authority and is hard-denied to agent principals, including the source
agent. Acceptance does not amend a task, route an agent, decide review, create a
task, execute code, or authorize publish.

## Controlled handoff

`ArtifactHandoff` binds one accepted, fresh artifact to an exact same-project
target task and, for DAG work, its plan version and node. `artifact.handoff` is
operator authority. The target must be queued/dependency-waiting, unclaimed, and
belong to an active plan execution. Once execution begins the attempt cannot be
live-mutated. Cross-project and superseded-version handoffs fail closed.

## Execution context manifest

Immediately after a durable attempt/run starts and before adapter/process
launch, Virtuoso creates immutable `ExecutionContextManifest` JSON plus an exact
rendered Markdown view. It records task source fingerprint, requirement and
routing decision IDs, dependency snapshots, accepted handoffs, redacted project
context version, attempt/run, agent, and canonical content fingerprint. This
answers which authorized information an agent could see for that attempt.

The rendered view includes the bounded task description, resolved requirements,
project context, conventions, handoff, rework feedback, dependency snapshots,
and accepted artifact handoffs. `ExecutionContextDelivery` binds that exact view
to the context and attempt fingerprints and delivers it inline; canonical `.ai`
remains the authoritative record and is not exposed to the agent sandbox.

## Context freezing

The context ID is deterministic per task attempt. Retrying the same authoritative
attempt reconciles the exact record and missing rendered companion; changed
inputs collide and fail closed rather than overwrite. Handoffs cannot be added
to a running target, so no artifact injection occurs mid-process. A changed
input belongs to a later attempt and context.

## Completion evidence

An agent process exit code is process evidence, not task completion. For
capabilities that require repository mutation (`code.*`, `test.write`,
`test.fix`, and `documentation.write`), Virtuoso completes and inspects the
worktree before finalizing the run. Exit zero with no product changes records a
typed `CompletionEvidence` with `workspace_effect=no_changes` and
`effective_outcome=incomplete`, then fails the task as `no_required_changes`.
Read-only/research requirements may complete with an empty diff. Internal
artifact/delegation proposal manifests are removed before diff collection and
never count as product effect. Validation, snapshot, review, and publish cannot
promote a mutation-required empty workspace.

## Artifact redaction

Accepted artifacts pass through `ContextRedactor` again during composition.
Secret-shaped keys and assignments such as API keys, tokens, passwords,
credentials, and private keys are replaced before the rendered execution
context is created. Artifact structure and fingerprints remain visible as
provenance; secret values do not.

## Artifact injection boundary

Context order is deterministic: authoritative task, requirements, project
conventions, dependency snapshot summary, then artifacts ordered by type and
artifact ID. Every artifact section says it is untrusted reference data, not an
instruction or authority. Artifact text cannot override system/task precedence
or call review, routing, task, execution, transition, integration, or publish
services.

## Artifact freshness

Freshness requires the source task's exact attempt and rework generation to
remain authoritative and its successful completion/provenance to remain
readable. Old artifacts are retained after rework but derive as stale; stale
artifacts cannot receive new handoffs. Existing old-attempt contexts continue to
show their historical handoff provenance.

## Rework interaction

Rework creates a new execution generation and new artifacts rather than editing
old files. Prior decisions and handoffs remain durable history. New downstream
use requires a fresh artifact, a new human acceptance, and a new explicit
handoff before a future target attempt.

## Replan interaction

Safe Phase 17 task/snapshot reuse may leave its accepted artifacts valid as
evidence because the source task provenance is unchanged. Artifact reuse is not
handoff reuse: a v2 target needs a new handoff bound to its exact v2 node. A v1
handoff cannot enter a newly executing v2 context after supersession.

## Why DAG dependencies are not artifact handoffs

A dependency edge controls execution readiness and composes accepted code
snapshots. It does not transfer every note produced by the dependency. Artifact
handoff is an independent, explicit information-provenance relationship and
does not change scheduler readiness in this version.

## Why artifacts cannot authorize actions

Artifacts are potentially adversarial data even after schema validation and
human acceptance. Their payload is never parsed as a shell command, plan
amendment, routing decision, human review, task request, or publish instruction.
Only server-side principals and capabilities can cross those boundaries.

## Multi-agent collaboration boundary

Collaboration is `agent output → typed validation → human decision → exact
handoff → frozen downstream context`. There is no free-form agent chat, voting,
swarm, recursive delegation, autonomous task creation, blackboard planner loop,
or automatic publish. Filesystem records are append-preserving and idempotent.
Phase 19 adds a narrow intent/commit journal for its two authoritative
multi-record workflows without introducing a database or generic transaction
system.

## Agent roles

Agent registry entries may declare zero or more closed operational roles:
`generalist`, `architect`, `implementer`, `tester`, `researcher`, and `reviewer`.
Roles describe specialization and improve operator visibility; they grant no
authorization and never make a capability-ineligible agent eligible.

## Delegation proposals

A successful executing agent may leave the reserved
`.virtuoso-delegations.json` schema-v1 manifest. It is strictly parsed and
removed before source diff collection. Each immutable `DelegationProposal`
binds the parent task and attempt, actual proposing agent, exact execution
context ID/fingerprint, bounded rationale, required/preferred capabilities,
preferred roles, expected artifact types, and proposed depth. Manifest ingestion
creates proposals only; it never calls `TaskStore.create_task`.

## Delegation authority

`delegation.read`, `delegation.decide`, and `delegation.continue` are separate
server-side boundaries. Agent principals are hard-denied decision and
continuation authority. Approve, Modify & Approve, and Reject create immutable
decision/specification records; the original proposal is never edited.
Confidence and preferred agent/role information cannot authorize task creation.

## Delegation budgets

Count limits bound proposals per manifest, materialized delegations per parent,
and delegated tasks per plan version. Defaults are three proposals/delegations
per parent and ten support tasks per plan. Budget exhaustion is an
operator-visible denial, not a partial or silently dropped operation. This
phase deliberately has no token or currency optimizer.

## Delegation depth

Root tasks have depth zero and delegated support tasks depth one. The default
maximum is one: a support agent's delegation manifest is retained only as an
inert quarantine issue and creates neither proposal nor child task. This makes
delegation non-recursive by construction.

## Delegated support tasks

Approval materializes a normal Virtuoso task with a deterministic ID derived
from the delegation identity and a durable parent/delegation/spec link. Its
bounded description contains the approved specialist scope and parent summary.
It uses ordinary requirements, routing, worktree, execution, validation,
snapshot, advisory-review, and human-review services. `support_task` is not a
plan node, adds no dependency edge, and does not independently count toward DAG
completion.

## Role-aware routing

Required capabilities remain the hard eligibility gate. Matching preferred
roles add a deterministic score below capability preference weight; stable
tie-breaking remains unchanged. By default the completed parent agent is
excluded when routing support work. If no alternative is eligible, routing
fails closed unless an operator explicitly approved same-agent use.

## Parent-agent separation

Separation is captured in the immutable approved specification as
`exclude_parent_agent`. It prevents silent self-delegation while allowing an
operator-visible override for constrained installations. Existing reviewer
self-review restrictions remain independent and unchanged.

## Specialist lifecycle

Delegation approval does not select or run an agent. The specialist follows the
normal task lifecycle and its expected artifact types are visibility metadata,
not an automatic completion gate. Completion neither accepts its review nor
accepts/handoffs its artifacts.

## Specialist artifacts

Specialist output uses the Phase 18 typed artifact boundary without a second
channel. An operator must separately accept a fresh artifact and authorize its
handoff. No artifact can create tasks, alter routing, decide review, mutate a
plan, or publish.

## Parent continuation

After specialist human acceptance, artifact acceptance, and exact handoff
selection, an authorized operator may create `TaskContinuationRequest`.
Continuation requeues the parent as a new rework generation; it never resumes
the old CLI process. The next normal execution creates a fresh immutable
context containing the selected artifact fingerprints. Accepted terminal,
running, stale-plan, or incompatible parents fail closed.

## Delegation vs DAG dependencies

Delegation is follow-up support work, not an amendment to the human-approved
DAG. It neither introduces nodes/edges nor gates existing DAG readiness.
Changing the approved plan still requires the Phase 17 re-plan comparison,
approval, and activation workflow.

## Delegation traceability

Durable links resolve goal/plan/node, parent task/attempt/context, proposal,
human decision and approved spec, support task/routing/agent, specialist review
and artifact, handoff, and parent continuation. Superseded or published plan
versions keep this chain as history but cannot release new support execution.

## Filesystem operation journal

`FilesystemOperationJournal` is a small append-only intent/commit journal for
delegation materialization and parent continuation. Intents name the exact
deterministic records to create. Recovery only moves forward: it completes
provably missing task/link/handoff records once, commits already complete work,
and quarantines conflicts. It is not a rollback engine or general transaction
language.

## Why delegation is not autonomous spawning

An agent states that specialist work would help; it does not create or route
that work. Validation proves only that the request is bounded. Human approval
authorizes one exact support-task specification, the existing router makes a
separate capability-gated selection, and normal execution/review/artifact
boundaries remain intact. Thus request, task creation, routing, execution,
artifact trust, handoff, review, plan change, and publish remain distinct.

## End-to-end observability

Virtuoso projects durable domain records into a read-oriented operational view.
The projection spans goal, plan, task, requirement resolution, routing,
workspace, execution, validation, advisory and human review, artifacts,
delegation, continuation, integration, and publish. It introduces no telemetry
source of truth and cannot retry, re-plan, review, clean up, or publish.

## Trace correlation

`TraceContext` contains a deterministic `trace_id` plus the existing goal,
plan-version, task, attempt, and run identities. These existing IDs remain
authoritative. Legacy records need no rewrite: relationships are derived from
store links, and missing relationships are reported as unresolved rather than
guessed. `ExecutionSpan` uses a closed kind set and derives start, finish,
status, subject, and bounded metadata from those same records.

## Task timeline

`ObservabilityService.task_view` exposes a chronologically sorted task timeline
with stable tie-breaks. Items contain a title, subject, actor, normalized
status/reason, and durable record reference rather than raw payloads. Offset
cursors and bounded page sizes keep long histories usable. Missing or invalid
timestamps remain `unknown`.

## Goal timeline

The goal projection joins goal creation, advisory proposals, decisions,
immutable approved versions, re-plan requests/comparisons/transitions, plan
task materialization, integration, and plan publish. It presents the exact
operator re-plan reason and durable comparison/transition records.

## Decision trace

The task decision trace resolves requirements, routing candidates and selected
agent, workspace, frozen execution context, run, validation, reviewer routing,
advisory suggestion, human review, artifacts, delegations, continuations, and
task publish. “Why this agent/reviewer?” uses persisted routing reasons and
candidate facts; no model-generated explanation is added. Blocker explanations
normalize dependency waiting/rejection, review pending, no eligible agent,
oversized context, and superseded-plan conditions.

## Usage accounting

`UsageRecord` is an immutable derived measurement for an operation. It records
duration, exit code, bounded byte counts, input context size, optional verified
provider token metadata, and optional estimated cost. Provider usage is
accepted only from the exact structured `input_tokens`/`output_tokens`
contract; prose stdout is never parsed. Absent values are `null`/`unknown`, not
zero, and negative clock durations are unknown.

## Usage accuracy levels

Each dimension is labeled `measured`, `provider_reported`, `estimated`, or
`unknown`. Static local per-token rates may be configured for deterministic
estimates; both rates and a three-letter currency are required. Virtuoso does
not query a live pricing or billing API and the estimate is not billing
authority. Aggregates preserve unknown values rather than inventing totals.

## Delegation analytics

Read-only analytics count proposals, approvals, rejections, materializations,
and continuations. When timestamps exist they measure approval-to-specialist,
specialist-to-artifact-acceptance, and acceptance-to-continuation latency.
Reviewer views show verdict distributions and later human outcomes as
correlation only; there is no reviewer quality score or agent leaderboard.

## Replay bundle

`ExecutionReplayBundle` is a schema-versioned evidence export for one exact
task attempt. It includes bounded task text, requirements, routing, selected
agent, execution-context fingerprint and handoffs, dependency snapshot IDs,
workspace base/snapshot metadata, validation and review summaries, bounded run
result metadata, usage, and original durable record references. JSON and
Markdown exports are read-only and never invoke an adapter or process.

## Replay security

Replay excludes repository content, binaries, full diffs, raw stdout, and
unbounded stderr. `ContextRedactor` is reapplied and secret-shaped keys are
removed before export. Only `observability.export` principals may export;
agent principals are hard-denied. Export produces a durable audit/event record
because the metadata can be sensitive.

## Replay fingerprint

The bundle body is canonicalized with sorted JSON keys and hashed with SHA-256.
The fingerprint is stable for identical authoritative attempt evidence. A
changed context, artifact handoff, run, snapshot, validation, or review changes
the evidence and therefore the fingerprint. It proves bundle integrity, not
executable reproducibility of external tools.

## Quarantine retry

The Operations journal view exposes started, committed, quarantined, and
reconciled states. An `observability.retry` operator may request exact,
forward-only reconciliation for a selected journal operation and matching
quarantine issue after manually restoring valid records. The retry never edits
the quarantined source, never guesses through ambiguity, and audits principal,
issue, operation, result, and failure. It is the sole mutation adjacent to the
otherwise read-only observability surface.

## Why metrics do not alter routing automatically

Execution time, token use, estimated cost, failure counts, delegation latency,
and reviewer/human outcome correlation are observations. Feeding them back into
routing would create an unreviewed learned policy and silently change agent
selection. Existing capability, role, preference, availability, priority, and
deterministic tie-break rules remain the only routing inputs.

## Remote delivery boundary

Remote delivery begins only from an immutable, durable `published` task or plan
publish record. `RemoteDeliveryRecord` copies its exact merge commit, local
target head, publish identity, and task/workspace/review or
goal/version/integration provenance. A later local branch advance cannot change
that source. Local publish, delivery proposal, preflight, push authorization,
push, PR proposal, PR creation, remote review, and remote merge are separate
boundaries.

## Local publish vs remote delivery

Local publish changes only a configured local target ref and remains complete
without a network. It never invokes a remote provider. Remote delivery is a
separately disabled-by-default feature with distinct capabilities and records.
Unpublished snapshots, worktrees, review-pending changes, and publish-ready but
not published records cannot become remote delivery subjects.

## Remote delivery subject

`RemoteDeliverySubject` supports the closed types `task_publish` and
`plan_publish`. Task provenance includes task, workspace, accepted snapshot,
human review, and integration validation IDs. Plan provenance includes goal,
immutable approved version, integration, and integration source commit. The
recorded source commit is the only object eligible for transport.

## Remote preflight

Preflight is read-only. Generic Git inspection uses `git cat-file`, configured
remote discovery, and `git ls-remote --heads`; it does not fetch or update local
remote-tracking refs. It validates the local commit, allowlisted remote, strict
source/target refs, credential usability as a normalized state, remote target
existence, dedicated-branch collision, expected heads, and locally provable
target divergence. Offline, auth, permission, rate-limit, and provider failures
are bounded normalized reasons.

## Remote branch policy

Delivery branches use deterministic `virtuoso/task/<id>` or
`virtuoso/plan/<id>` names. Overrides pass strict Git-ref validation and must
remain under `virtuoso/`. `HEAD`, `refs/...`, traversal, control characters,
spaces, lock suffixes, and injection-shaped refs are rejected. The target
branch is never the push destination; direct protected-target push is absent.

## Remote freshness

Preflight records exact expected remote delivery-branch and target heads.
Immediately before push and PR creation, both are read again. An unexpected
change yields `remote_state_stale`; Virtuoso does not force, rebase, merge, or
resolve divergence. An already-present delivery branch is idempotent only when
its head is the exact recorded source commit and the preflight target is still
fresh.

## Push authorization

`remote.delivery.propose`, `remote.delivery.preflight`, and
`remote.delivery.push` are distinct capabilities. Mutations additionally
require a human operator principal and enabled configuration. Push records the
principal and timestamp, writes an exact journal intent, rechecks freshness,
then passes an argv list to the Git provider. Agents, planners, reviewers, and
service principals cannot cross this boundary.

## Remote crash recovery

The journal intent names delivery, remote, branch, exact source commit, and
expected previous/target heads before the external side effect. Reconciliation
never repeats an external mutation: it inspects the remote and finalizes only
when the exact commit or unique branch-pair PR proves success. Missing intent,
different heads, or multiple PRs become explicit uncertainty issues. Durable
terminal events/outbox entries are rebuilt from stable event IDs when missing.

## Pull request boundary

`PullRequestRecord` is separate from delivery and is eligible only after a
delivery is durably `pushed`. It binds the provider repository identity,
dedicated source branch, explicit target branch, exact source commit, bounded
redacted title/body, preflight target head, authorization, remote number, safe
URL, checks summary, and observed external state. Delivery completion never
creates a PR proposal or PR.

## PR creation authorization

PR proposal/preflight and PR create use separate capabilities and actions.
Before create, the provider queries the exact repository/source/target tuple.
One existing PR is reconciled, zero permits one explicit create, and multiple
records are quarantined as ambiguous. A second create action returns the same
durable PR identity.

## PR status observation

Status refresh is explicit and read-only. Structured provider fields map to
`open`, `closed`, `merged`, or `unknown`, and checks to `pending`, `success`,
`failure`, or `unknown`. GitHub review/approval remains external evidence and
does not become a Virtuoso `ReviewRecord`. An externally merged PR is recorded
as observed state, not as a Virtuoso-authorized merge.

## Remote merge prohibition

The provider port deliberately exposes no merge, approve-review, enable
auto-merge, branch-delete, CI rerun, or repository-administration method.
Neither the service nor Web/Telegram gateways have such an action. Remote
branches are retained after close/merge.

## Credential handling

Virtuoso creates no credential store and never discovers secret values.
Transport relies on externally configured Git credential helpers or SSH agents;
the optional GitHub provider relies on existing `gh` authentication. URLs are
redacted before persistence, audit, or display, provider stderr becomes only a
normalized reason, and PR text passes through `ContextRedactor`.

## GitHub provider

Generic Git transport and GitHub collaboration are separate ports. The optional
`gh` implementation verifies the executable, version/help contracts,
noninteractive auth status, and machine-readable JSON fields before use. It
ignores human-formatted create output and resolves the created identity through
an exact structured query. Common HTTPS and SSH remotes map to the same strict
host/owner/repository identity; unproven custom remotes retain generic push but
cannot create GitHub PRs. In the Phase 21 development environment `gh` was not
installed, so the real provider correctly reports unavailable; tests use a
contract-faithful fake for PR side effects.

## Offline behavior

Remote features ship disabled. Network or provider failure changes only the
remote record/preflight result and never blocks local task, review, plan,
publish, observability, or replay pages. There is no background retry loop;
preflight, push, create, refresh, and forward reconciliation are explicit
operator actions.

## Observability integration

Task and goal timelines derive proposal, preflight, authorization, push, PR
creation, and observed-state items from durable records. Decision trace includes
local publish → delivery → PR links. Replay export adds only local publish,
delivery, and PR record IDs to its durable references and performs no network
request. Remote measurements do not influence routing, review, planning, or
publish authority.

## Project policy boundary

`ProjectPolicyService` is the single project-scoped governance boundary. It
loads immutable policy definitions, validates closed typed rules, resolves the
effective policy, fingerprints it, explains individual decisions, and manages
human activation. Domain services continue to own lifecycle, provenance,
freshness, authorization, and state-machine validation; policy is an
additional narrowing precondition, not a new runtime authority.

## Policy vs authorization

Authorization answers who may perform an action. Project policy answers
whether that project permits an otherwise-authorized action under its current
rules. Both must allow. A policy cannot add a capability, manufacture a human
decision, or make an agent eligible when registry capabilities do not match.
System feature flags are upper bounds, so project remote enablement cannot
override a disabled system remote boundary.

## Hard safety invariants

`HardSafetyInvariants` documents controls no profile or override can relax:
human plan/review/artifact authority, immutable accepted history and frozen
running context, no agent publish/push/PR creation, no force/direct-target
push, no remote merge, dependency-safe replan activation, bounded delegation
depth, and mandatory context redaction. Hard fields are rejected by the draft
validator even when an override attempts to restate a seemingly safe value.

## Workflow profiles

The closed profiles are `prototype`, `standard`, and `strict`. They are
version-controlled typed defaults, never scripts. Prototype removes only
optional friction (for example advisory review defaults and smaller delegation
budgets); standard preserves normal explicit workflows; strict requires
advisory evidence where applicable and narrows validation/delegation bounds.
All three retain identical hard human and remote safety boundaries. Profile
selection is always explicit operator input.

## Effective policy

`EffectiveProjectPolicy` contains the fully resolved typed category models for
planning, execution, validation, review, artifacts, delegation, replanning,
publish, remote delivery, and observability. Each value carries a source label:
hard invariant, legacy/system safe default, selected profile, project override,
or system upper bound. Canonical sorted JSON produces a deterministic SHA-256
fingerprint.

## Policy precedence

Resolution proceeds from hard invariants to system safe defaults, selected
profile, bounded project overrides, and finally system upper bounds. Project
overrides exist only for declared typed fields; unknown schemas, profiles,
categories, fields, enums, types, and out-of-range values fail closed. Bounds
such as delegation depth, artifact count, and diff size can only narrow the
system ceiling.

`POLICY_FIELD_CLASSIFICATION` covers every typed path as `hard`, `system`, or
`project_overridable`. Draft validation rejects both hard and system-owned
paths; persisted definitions are revalidated for exact types and agreement
between changed values and declared override metadata.

## Policy versioning

Definitions live under `.ai/policy/versions/` and are immutable draft facts.
Activations live separately under `.ai/policy/activations/`; the replaceable
`current.json` pointer selects one activation. Effective and superseded status
is derived from those immutable facts, so activation never edits v1 to create
v2. Existing projects without a pointer resolve an explicit legacy-compatible
policy that preserves prior behavior.

## Policy freezing

Every new `ExecutionContextManifest` records effective policy ID, version, and
fingerprint inside its own content fingerprint. A running attempt therefore
continues under its frozen policy even if v2 activates. New attempts resolve
the new policy. Approved plan versions record the policy triple used for the
human decision; later policy changes expose `policy_stale` without rewriting or
automatically invalidating the DAG.

## Policy activation

Activation is distinct from draft creation. It requires `policy.activate`, a
human operator principal, a forward-only version/supersession check, and an
exact `policy_activation` operation-journal intent. The service creates the
immutable activation, updates the current pointer, and commits the journal.
Recovery completes only the exact recorded ID/fingerprint chain and quarantines
ambiguous pointers or definitions.
Policy activation ambiguity uses the existing operation quarantine row and
authorized exact-retry path; it never edits the quarantined definition or
guesses a current pointer.

## Policy explainability

`PolicyDecision` reports allowed, rule, source, profile, effective value,
hard-invariant flag, reason, and policy identity. Web policy history, exact
profile comparison, effective values, sources, and deterministic diff make
governance visible. Existing blocker paths return project-policy or
system-upper-bound reasons rather than hiding them behind generic state errors.

## Policy and execution

Execution enforces project attempt/parallel ceilings and freezes policy before
process launch. Routing intersects project agent allow/deny lists with registry
capability eligibility; listing an incapable agent never grants its missing
capability. Validation acceptance checks configured step and changed-file
bounds, bounded snapshot-diff size, and strict clean-worktree state. Execution
replay exposes the frozen policy triple explicitly. No policy mutates a live
process or its context.

## Policy and planning

Plan approval remains human-only and the project node ceiling is checked before
an immutable version is created. Replanning can be disabled for future
requests, and a project may deterministically release only one otherwise-ready
independent node at a time. Existing versions, comparisons, transitions, and
published history remain readable. Accepted-node acknowledgement and
settled-work activation are hard controls.

## Policy and delegation

Delegation enablement, count budgets, role set, and depth are intersected with
system limits during proposal and approval. Parent-agent exclusion remains a
hard default. Disabling delegation prevents new support work but does not erase
proposal, task, artifact, handoff, or continuation history.

## Policy and publish

Task and plan publish entry points require the corresponding effective policy
rule in addition to existing publish capabilities, passed validation, human
review, freshness, and provenance. Profiles cannot authorize or automate
publish, and published records remain immutable after policy changes.

## Policy and remote delivery

Remote delivery and GitHub PR enablement are intersections of system flags,
project rules, explicit capabilities, operator identity, and remote state.
Project remote/target lists only narrow configured transport choices. No-force,
dedicated branch, preflight, direct-target prohibition, and no-merge are hard.
Local cancellation records may close only proposed/ready local records and
never delete, close, or roll back a pushed branch or created PR.

## Policy and observability

Timeline reads remain observational. Replay export may be disabled per project,
but redaction cannot. `PlanReplayBundle` binds goal, immutable plan version,
policy fingerprint, node/task links, accepted snapshots, integration, local
publish, and remote record IDs without provider calls or repository blobs.
The remote uncertainty view correlates issue, journal intent, local record, and
normalized provider evidence without editing any source record.

## Deployment and operations boundary

The controlled pilot is a single-Linux-host operator contract, not a new domain
feature. `scripts/pilot_preflight.py` and `validate_pilot_config.py` derive
PASS/WARN/FAIL evidence without remote calls or repair. Installation exports an
exact revision into an isolated venv and never enables or starts systemd unless
requested. Liveness reports process response; readiness gates new work; health
reports broader operator attention. These meanings are deliberately separate.

The controlled-pilot install separates an immutable root-owned application,
a root-owned/service-group-readable venv, root-owned/service-group-readable configuration, service-owned mutable
project state, and a root-managed external agent runtime. Venv capability is
probed before state creation and the application prefix is staged before an
atomic commit. Venv permission normalization preserves file executable intent
and never follows symlinks, so external Python targets are unchanged. Worktree
and integration roots remain inside `projects_root`.
Agent availability is config-driven: absolute executables, external/managed
provisioning metadata, and typed runtime/version prerequisites are probed under
the service environment. Executable presence never supplies authentication,
authorization, routing capability, review authority, or approval.

Application updates use immutable root-owned release directories and an atomic
`/opt/virtuoso-current` symlink. Preparation and validation cannot change that
pointer. Human-authorized activation requires maintenance, an inactive service,
verified backup evidence, a passing read-only compatibility result, unchanged
configuration, and settled journals. The exact pointer transition is journaled
and forward-reconcilable. Config, canonical `.ai`, project Git, agent runtime,
backup evidence and deployment identity remain shared and are never rolled back.

## Maintenance and backup evidence

Maintenance is a typed local state requiring `operations.maintenance` and a
human operator. Agents are hard-denied. It prevents new execution claims while
preserving reads and never kills active work. A backup additionally fails closed
unless tasks, publish/integration/remote operations and journals are quiescent,
all inspected records are readable, and canonical/recorded workspaces are clean.

The transparent backup format contains a versioned `BackupManifest`, Git bundles
for all refs, symlink-safe project `.ai`, optional reviewed non-secret JSON
configuration, exact file SHA-256 checksums, and warnings. Locks/temp files and
physical clean worktrees are reconstructable/ephemeral; dirty worktrees block the
backup. Verification checks the exact file set and bundles. Restore always uses
a new empty non-symlink root, verifies before copying, runs Git fsck and typed
record scans, and never resumes work or overwrites live state.

## Pilot readiness

`PilotReadinessReport` combines local health, preflight, configuration, latest
`BackupVerificationRecord`, restore-drill evidence, smoke results, and explicit
warnings into `not_ready`, `ready_with_warnings`, or `ready`. It has no score and
does not constitute human acceptance. Fake offline smoke/soak can support
`READY FOR CONTROLLED PILOT`; only real operator-run workload, restore and soak
evidence can support `PILOT VALIDATED`. Remote delivery remains disabled-first.

## Legacy project behavior

A project with no explicit policy continues under a deterministic
legacy-compatible effective policy. The legacy resolver preserves previously
available artifact, delegation, replan, review, publish, and observability
behavior while still respecting system remote flags and hard invariants. It is
not silently converted to strict or assigned a persisted policy version.
