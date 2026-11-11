# Ordewell `0.13.1` Task 1 -> Task 2 Gate & Daemon Contract Decision Note

- **Decision:** `ORDEWELL_GATE_VERIFIED` (single-task `run_task` boundary + atomic `StageGateGuard` + `OrdewellDaemonClient` payload/auth alignment)
- **Live Prerequisite Status:** `BLOCKED` on current host (`git 2.34.1 < 2.38`, `@ordewell/cli@0.13.1` not on host `PATH`, isolated auth env vars & live egress sockets unprovisioned)

## 1. Upstream Source Analysis (`@ordewell/cli@0.13.1` / `@ordewell/core@0.13.1` / `@ordewell/web@0.13.1`)

Inspection of the pinned `0.13.1` bundle shows why multi-task auto-progression happens ONLY on full-plan paths and NOT on single-task `run_task` dispatch:

1. **Full-plan paths (`run_plan`, `approve_review`) enable scheduler auto-progression:**
   - `TaskOrchestrator.approveReview()` (`@ordewell/core/dist/index.js:46028-46038`) and `TaskOrchestrator.beginRun()` (`44788-44796`) set `this.reviewApproved = true` and call `this.start(origin)` -> `runState.kind = "scheduling"`.
   - `TaskOrchestrator.startsOnTick` (`46295-46297`) returns `this.isScheduling || this.carriedOn().length > 0`, so `afterVerdict()` (`45085-45099`) calls `this.tick()` -> `selectReadyTasks()` (`46074-46118`), spawning dependent Task 2 automatically after Task 1 `task_complete`.
2. **Single-task `run_task` path keeps `isScheduling = false`:**
   - `POST /api/plans/:sessionId/execute-command` (`@ordewell/web/dist/server/main.js:1687-1699`) parses commands via `core.parseExecutionCommand(...)` (`@ordewell/core/dist/index.js:63390-63397`) and runs `session.execute(cmd, { kind: "user" })`.
   - For `command: "run_task"`, `ExecutionCommands.prepareStart()` (`59050-59099`) calls `Session.startOneTask()` (`62767-62771`) -> `TaskOrchestrator.forceStartTask()` (`45742-45751`).
   - `forceStartTask()` NEVER enters `"scheduling"`; when Task 1 finishes, `afterVerdict()` (`45091-45098`) sees `startsOnTick === false` and calls `settleRun("verdict")` (`46146-46162`), closing the run (`onExecutionComplete`) without starting Task 2.
   - Downstream `force_start` MUST remain forbidden at the client boundary because `forceStartTask` on a blocked task invokes `queueBehindDependencies()` (`45819-45833`), queuing Task 2 in `queuedStarts` to start on `afterVerdict()`.

## 2. Driver Contract Fixes (`ordewell_driver.py`)

Five concrete wire/protocol defects in PR #16's initial client prevented real `@ordewell/web@0.13.1` interoperability and were resolved:

1. **Bearer Token & Admission (`decideAdmission`, `@ordewell/web/dist/server/main.js:2379-2402`):** Added `bearer_token` / `token_file` (`server-<port>.token` via `core.mintDaemonToken` at `13219`) and loopback `Host` header without `Origin`.
2. **`execute-command` Payload Shape (`@ordewell/core/dist/index.js:63329-63397`):** Replaced invalid `"taskRef"` with required `"task"` field; added `"force_start"` and `"approve_review"` to `FORBIDDEN_COMMANDS`.
3. **Session Load & Task Schema (`sessionsRoute`, `@ordewell/web/dist/server/main.js:1564-1600`):** Added `POST /api/sessions/{id}/load?workspace={ws}` (`load_session`) and `GET /api/server` (`get_server`); updated `_extract_session_tasks` and `_inspect_session_tasks` to handle `run.tasks`, `plan.tasks`, `plan.pendingTasks`, `run.activity.scheduled`, `run.activity.advancesOnItsOwn`, and `plan.autorun`.
4. **Atomic Stage Lock (`StageGateGuard`):** Added thread + `fcntl.flock` serialization (`exclusive_lock`) plus one-shot `mark_stage_pending_review(stage)` revocation so concurrent threads/processes cannot double-dispatch or race Stage 2 before explicit operator acceptance.
5. **Diff Cross-Check:** Supported unified git diff headers (`diff --git a/... b/...`) in addition to mock `changed_files`.

## 3. Model-Free Real Daemon Verification Scope & Remaining Blockers

- **Verified (`REAL_DAEMON_VERIFIED`, `model_calls=0`):** Isolated `@ordewell/web@0.13.1` daemon probe verifies HTTP 401 without token, HTTP 403 on `Origin`, `GET /api/server` (`0.13.1`), `GET /api/sessions/:id`, `POST /api/sessions/:id/load`, HTTP 400 refusal on legacy `taskRef`, `run_task` on `task-1`, HTTP 400 refusal on racing `run_task` for dependent `task-2`, `task-1 -> completed` with `task-2 -> pending` (`scheduled=false`, zero Task 2 execution), and `POST /api/plans/:id/stop`.
- **Host Blockers Remaining (`BLOCKED`):** `git 2.34.1 < 2.38` (Ordewell `canPreflight()` / `git merge-tree --write-tree`), `@ordewell/cli@0.13.1` absent from default `PATH`, and unprovisioned isolated auth files & live AF_UNIX egress sockets (never copied automatically from host credentials).
