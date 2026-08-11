# Virtuoso Architecture

Virtuoso is a local-first coordination platform for multiple coding agents. It
keeps the existing root commands and project-local `.ai` history while moving
reusable behavior behind small standard-library interfaces.

## Dependency direction

```text
Web / Telegram / legacy CLI
              │
              ▼
     CoordinationService
              │
              ▼
        TaskSupervisor
              │
   ┌──────────┼───────────┐
   ▼          ▼           ▼
TaskStore  AgentRegistry  EventDispatcher
   │          │           │
   ▼          ▼           ├── AuditLogger
filesystem  AgentAdapter  ├── ScriptRegistry / ScriptRunner
              │           └── VCSAdapter
              ▼                      │
         ProcessRunner               ▼
                               GitAdapter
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
└── tasks/<unique-task-id>/
    ├── task.md
    ├── state.json
    ├── attempts/attempt_001.json
    └── runs/run_<uuid>.json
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

## Supervisor

`TaskSupervisor` is a single-owner, in-process background worker. The Web
lifespan or Telegram main process may own it, but a projects-root lock prevents
two processes from polling the same root. It discovers durable tasks from the
filesystem, promotes due retries, recovers incomplete state, and calls
`CoordinationService.execute_task()`. The service still constructs the
vendor-neutral `Orchestrator`; the supervisor never knows Claude, Codex,
Antigravity, or vendor argv.

```text
Gateway submit
     │
     ▼
durable queued task
     │
     ▼
TaskSupervisor ──► project lock ──► task claim + run record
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
  "started_at": "2026-08-12T10:00:00+00:00",
  "heartbeat_at": "2026-08-12T10:00:30+00:00",
  "finished_at": null,
  "exit_code": null,
  "error_type": null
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

## Orphan detection

Startup and every supervisor poll inspect `running` tasks conservatively:

1. Resolve `active_run_id`; missing new fields remain readable.
2. If the recorded child PID is alive, do nothing even when heartbeat is old.
3. If the project lock has a live owner PID, do nothing because the owner may be
   persisting the process result.
4. Require the run heartbeat (or safe task/file timestamp fallback) to exceed
   `orphan_after_seconds`.
5. Only dead/missing child + no live project owner + stale heartbeat is orphaned.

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

`<projects-root>/.virtuoso-supervisor.lock` stores owner, PID, timestamp, and a
random token using `FileLock`. A live owner prevents duplicate supervisors; a
dead stale owner can be recovered. The lock order is:

```text
supervisor lock → project lock → task lock → audit lock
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
state-aware POST Cancel/Retry/Resume endpoints. Operator strings are HTML
escaped and arbitrary stdout/stderr is not rendered as HTML. Telegram keeps
`ALLOWED_USER_ID` authorization and adds `/tasks`, `/status <task_id>`,
`/cancel`, `/retry`, and `/resume`.

## Agent adapter contract

`BaseAgentAdapter` owns executable detection, version probing, task-boundary
validation, prompt construction, vendor argv construction, execution, and result
normalization. `ProcessRunner` provides argv execution, cwd, environment overlay,
stdout/stderr capture, and timeout without `shell=True`.

Agents are configured in `config/agents.json` with a dynamic class import path.
The Web agent list, CLI validation, fallback, and Telegram default all use the
same registry.

Verified local non-interactive contracts at implementation time:

- Claude Code 2.1.228: `claude --print --output-format text <prompt>`
- Antigravity 1.1.12: `agy --output-format text --print <prompt>`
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
logged and isolated. Critical failures stop that workflow and are normalized as
`event_handler_failed` rather than leaving a silently successful task.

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
- `working_directory` (`plugin`, `project`, or `repository`)
- `idempotent`

Optional fields are `inputs`, `outputs`, and `permissions`. Permissions and
idempotence are descriptive in v1; enforcement/ledgers are not yet implemented.
The event is passed in `VIRTUOSO_EVENT_JSON` and project path in
`VIRTUOSO_PROJECT_PATH`.

### Add a script

Copy `scripts/plugins/example_plugin/`, choose a unique `name`, update its JSON
manifest, and place the executable files beside it. Restart the gateway so the
registry rediscovers manifests. No core or orchestrator change is required.

`ScriptRunner` uses argv, captures output, and enforces timeout. It never enables
`shell=True`.

## VCS contract

`VCSAdapter` exposes `status`, `snapshot`/`commit`, and future workspace hooks.
`GitAdapter` is the current implementation.

The safe minimum policy is coordination-only:

- Explicit durable `.ai` files are committed.
- `.ai/assets` and `.ai/locks` are excluded.
- Agent-generated source changes are not automatically committed.
- `git commit --only -- <paths>` prevents unrelated pre-staged work from entering
  a coordination commit.
- Branch/worktree isolation is deliberately deferred.

## Locking

`FileLock` uses atomic create and stores owner, PID, UTC timestamp, and a random
token. Release verifies the token. Recovery requires both the stale age threshold
and a dead PID; malformed old locks use file age and unchanged-content checking.
`CoordinationService` holds a project lock across agent execution, so only one
writer operates on a project at a time. Task locks exist for future finer-grained
parallelism.

## Audit logging

`.ai/log.jsonl` stays append-only. V1 records use:

```json
{
  "schema_version": 1,
  "timestamp": "...",
  "event": "task.completed",
  "project": "demo",
  "task_id": "task_...",
  "agent": "codex",
  "status": "succeeded",
  "payload": {}
}
```

Append uses a dedicated audit lock, one `os.write`, and `fsync`. The reader maps
old records to an in-memory v0 representation and never rewrites them.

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
- `VIRTUOSO_SUPERVISOR_ENABLED` defaults to `true`.
- `VIRTUOSO_SUPERVISOR_POLL_SECONDS` defaults to `1`.
- `VIRTUOSO_HEARTBEAT_SECONDS` defaults to `30`.
- `VIRTUOSO_ORPHAN_AFTER_SECONDS` defaults to `120`.
- `VIRTUOSO_ORPHAN_POLICY` defaults to `blocked`; `retry` is explicit opt-in.
- `VIRTUOSO_MAX_RETRIES` defaults to `0` (no automatic retry).
- `VIRTUOSO_RETRY_DELAY_SECONDS` defaults to `30`.
- `VIRTUOSO_CANCEL_GRACE_SECONDS` defaults to `5`.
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

- No branch/worktree parallelism yet; project writes are serialized.
- The supervisor is local/in-process and not a distributed queue.
- Restart-time termination of a surviving arbitrary PID is POSIX-only; Windows
  leaves the durable cancel request visible instead of claiming success.
- No remote orchestrator, broker, database, Redis, Celery, or Kubernetes.
- Plugin permission declarations are not yet enforced.
- Plugin idempotence is declared but does not yet have an execution ledger.
- Agent-generated source code is intentionally not auto-committed.
- Web has no multi-user authentication; safety currently relies on loopback bind.
