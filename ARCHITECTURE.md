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
    └── attempts/attempt_001.json
```

`meta.json` contains `schema_version`, stable `project_id`, `created_at`, and
`coordination_version`. Missing metadata means v0. Opening a v0 project may add
`meta.json`, but existing Markdown and JSONL records are not rewritten.

Uploads stay in `.ai/assets/`. Runtime locks stay in `.ai/locks/` and are ignored
by Git. VCS snapshots deliberately exclude assets and locks.

## Task lifecycle

Supported states are `queued`, `running`, `succeeded`, `failed`, and `blocked`.

```text
queued ──► running ──► succeeded
   │           ├────► failed
   │           └────► blocked
   └────────────────► blocked
```

Invalid transitions raise `InvalidTaskTransition`. Each agent attempt increments
`attempt` and writes a separate immutable attempt JSON. UUID-based task IDs avoid
the old one-second filename collision. Legacy flat Markdown tasks remain
discoverable and can still be passed to the compatibility CLI.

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
- No remote orchestrator, broker, database, Redis, Celery, or Kubernetes.
- Plugin permission declarations are not yet enforced.
- Plugin idempotence is declared but does not yet have an execution ledger.
- Agent-generated source code is intentionally not auto-committed.
- Web has no multi-user authentication; safety currently relies on loopback bind.
