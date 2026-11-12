# Ordewell `0.13.1` Task 1 -> Task 2 Gate & Daemon Contract Decision Note

- **Gate decision:** `BLOCKED_UNSAFE_AUTOPROGRESSION`. The stage gate is **driver-side only**; `@ordewell/web@0.13.1` has no daemon-side per-task review hook, so a client that holds the daemon bearer token can start Task 2 without operator ACCEPT. This repository does **not** claim `ORDEWELL_GATE_VERIFIED`.
- **Real-daemon evidence:** `REAL_DAEMON_SCRIPT_SMOKE_VERIFIED` — model-free `type: script` tasks and the HTTP contract only (`model_calls = 0`).
- **Live prerequisite status:** `BLOCKED` on the current host (`git 2.34.1 < 2.38`, `@ordewell/cli@0.13.1` not on host `PATH`, isolated auth files and live egress sockets unprovisioned).

This note replaces the earlier `ORDEWELL_GATE_VERIFIED` wording, which overstated what a script/HTTP smoke and an in-process Python mock could prove (PR #17 security rework: 3 HIGH + 2 MEDIUM findings).

## 1. What the pinned upstream code does

Pinned artifacts (SHA256 checked before any real-daemon run, see `PINNED_CORE_INDEX_SHA256` / `PINNED_WEB_MAIN_SHA256`):

| Artifact | SHA256 |
| --- | --- |
| `@ordewell/core@0.13.1` `dist/index.js` | `e06b72b8263aa741158a5b0e473d5eb1a4f6741d14121524ad9312c281fd1712` |
| `@ordewell/web@0.13.1` `dist/server/main.js` | `cb396605cb2c39f52cdc4f918205f079a133570a8b633430dae16b81540c03b9` |

1. **`run_task` is a spawn acknowledgement.** `POST /api/plans/:id/execute-command {"command":"run_task","task":"<id>"}` -> `Session.startOneTask` -> `TaskOrchestrator.forceStartTask` -> `Attempts.start` returns `"Started <label>."` as soon as the attempt is live. The task is `in_progress` when the HTTP call returns.
2. **A single `run_task` does not schedule the plan**, but Task 2 can still start without a human through other upstream paths: supervisor level `act`, `ORDEWELL_AUTONOMOUS_MODE=true` (Full), `autorun`, `run_plan` / `POST /execute`, `approve_review`, `force_start`, `retry_task`, `run_script`, `answer_approval`, `answer_checkpoint`, `merge_all`, and any direct API/UI/CLI client.
3. **`reviewDiff` is `git diff <baseRef> <integrationBranch>`** for an isolated run; the root checkout stays clean until an explicit merge. A plain (non read-only) `type: script` task is an *ops* task and runs in the workspace root; a `readOnly` script runs sealed in a throwaway worktree and lands nothing.
4. **Settings:** `GET /api/settings` reports the *effective* values (`ORDEWELL_AUTONOMOUS_MODE` overrides the file; an open session reports what it runs with). `RUN_SETTINGS_DEFAULTS.supervisorLevel` is `"watch"`. `PATCH /api/settings` accepts `supervisorLevel: "act"`, `autorun: true`, `mergeAtGatesAutomatically: true` from any token holder.
5. **Stop:** `POST /api/plans/:id/stop` kills a running script and puts its task back to `pending`.

## 2. Findings and what changed

| Finding | Before | After |
| --- | --- | --- |
| **HIGH-1** premature `PASS_PENDING_REVIEW` | One `get_session` right after `run_task`, then review-pending + lock release while the task was still running. | `execute_bounded_stage` polls (bounded by `timeout_seconds`) until the task is `completed` with a passing verdict **and** the run is quiescent. `failed` / `skipped` / unknown / timeout fail closed with a best-effort stop and an explicit `background_state` (`not_running:<status>`, `still_running:<status>`, `unknown_daemon_unreachable`). Diff/review and the review-pending mark happen only after that. |
| **HIGH-2** unauthorized auto-progression | `ordewell_env_contract()` injected `ORDEWELL_AUTONOMOUS_MODE=true` / `ORDEWELL_APPROVAL_MODE=auto`; no settings or HOME isolation; only `plan.autorun` was inspected. | `IsolatedOrdewellDaemon`: private `HOME` + `ORDEWELL_SETTINGS_PATH`, `ORDEWELL_AUTONOMOUS_MODE=false`, `ORDEWELL_APPROVAL_MODE=deny`, settings pre-seeded and PATCHed to `supervisorLevel=off`, `autorun=false`, `mergeAtGatesAutomatically=false`, `delegationTokens=0`. The boundary reads the effective settings back before dispatch and after the task settles and refuses anything else with `BLOCKED_UNSAFE_AUTOPROGRESSION`. The client is an allowlist: only `run_task`, only eight routes. |
| **HIGH-3** worktree diff vs root `git status` | Required daemon diff == root `git status`, so every valid isolated stage would have been rejected. | Isolated runs are checked through an independent `git diff --name-status --no-renames <baseRef> refs/heads/<integrationBranch>` that must equal the daemon diff's path set. Root cleanliness and an unmoved root `HEAD` are separate checks. Symbolic/short/unknown refs, non-`ordewell/*/integration` branches, detached root, renames out of scope, quoted/unsafe paths and any mismatch fail closed. |
| **MEDIUM-1** guard / client / runner gaps | Task 2 could be authorized without Task 1 being accepted; no context binding; lock/temp files followed symlinks; denylist of four commands; `ordewell run --stage` (does not exist). | `StageGateGuard` schema 3: `authorized -> in_flight -> pending_review -> accepted`. `accept_review` is explicit; Task N needs Task N-1 accepted and must start from the accepted commit; workspace + session + HEAD binding; fresh token per operator decision (replay refused); `O_NOFOLLOW`, owner/mode/hard-link checks, owner-only directory, atomic durable writes; corrupt or old state fails closed. Verify + consume is atomic (`begin_stage_execution`) and shares one lock scope with the review-pending mark. `OrdewellStageRunner.execute_stage` is disabled fail-closed. UUID/slug task ids are mapped from the plan's `order` + dependency chain; anything else is refused. |
| **MEDIUM-2** over-claiming | `ORDEWELL_GATE_VERIFIED` hard-coded; `/tmp` auto-discovery counted as READY. | Gate status is computed and is `BLOCKED_UNSAFE_AUTOPROGRESSION`; smoke status is `REAL_DAEMON_SCRIPT_SMOKE_VERIFIED`; artifacts must be explicit and hash-pinned; `readiness_report.py` exits non-zero unless every check is READY (`LIVE_PREREQUISITES_READY`). |

## 3. Lock scope and crash recovery

- `execute_bounded_stage` holds the gate's exclusive lock (thread `RLock` + `flock` on an `O_NOFOLLOW`, owner-checked lock file) for the whole stage: entry check -> dispatch -> terminal poll -> diff -> review-pending mark. Other threads and OS processes wait and then see a non-authorized gate.
- The one-shot authorization is consumed and written to disk as `in_flight` **before** `run_task` is sent. If the driver crashes, the kernel drops the `flock`, but the durable `in_flight` record keeps Task 1 re-entry, Task 2 authorization and ACCEPT all refused until the operator re-authorizes the same stage with a fresh token (`recovered_in_flight` is recorded).
- After a crash the daemon task may still be running. The driver refuses to dispatch when the task is not in a startable state or the run is not idle, and never infers success from a previous run.

## 4. Verified scope vs. not verified

**Real `@ordewell/web@0.13.1` daemon process, model-free (`tests/test_benchmark_ordewell_real_daemon.py`, `ordewell_driver.py --daemon-smoke`):**

- HTTP admission (401 without bearer, 403 on `Origin`), version, session get/load, `task` vs `taskRef` payload.
- A script that keeps running for seconds after `run_task` returned is polled to terminal; mid-run the gate is `in_flight`, not review-pending.
- Failing script, timeout (the real process is gone after stop), and a daemon killed after spawn (`unknown_daemon_unreachable`) are all `BLOCKED`.
- Task 1 terminal -> review pending -> Task 2 spawn count 0; after explicit ACCEPT + authorization Task 2 starts exactly once and Task 3 stays `pending`.
- Adversarial settings (`act`, `watch`, `autorun`, merge-at-gates via direct PATCH; Full autonomy via environment; unsafe settings file) are refused before any dispatch.
- Real OS processes racing through the driver: one Task 1 spawn, zero Task 2. Sixteen direct concurrent HTTP starts: the daemon accepts exactly one `task-1` and refuses every dependent `task-2`.
- Real isolated worktree (git >= 2.38, read-only script task): the daemon mints `ordewell/<run>/integration`; the daemon's real `reviewDiff` equals the independent git diff, root stays clean, out-of-scope landed files and a dirtied root are refused. The landed commit is **synthetic** (written by the test harness with git plumbing), because a model-free script cannot land work through Ordewell's merge gate.

**In-process Python mock only (`tests/test_benchmark_ordewell_gate_stress.py`):** the 12-thread barrier test, unknown/renamed/quoted diff shapes, UUID/slug mappings, guard storage attacks. These prove driver behaviour, not daemon behaviour.

**NOT verified / BLOCKED:**

- `type: ai` tasks, `StructuredRunner`, `codex app-server`, MCP `task_complete` (need a model call).
- An AI change task landing on the integration branch through Ordewell's merge gate.
- Supervisor `watch`/`act` wake-up turns (planner model calls); only the `off` setting is enforced and read back.
- **Daemon-side enforcement.** The Python gate does not stop a client that can read `server-<port>.token`. The token is `0600` in a `0700` private HOME, which protects it from other users, not from same-UID processes or from agent children of the daemon. `test_python_gate_does_not_stop_a_direct_token_holding_client` demonstrates the bypass on the real daemon. There is also a window between the settings read-back and the dispatch in which a direct client could change settings; the post-terminal read-back narrows it but cannot close it.

## 5. Remaining live blockers

`git >= 2.38` on the host (an isolated binary can be passed with `--git-bin`), `@ordewell/cli@0.13.1` on `PATH` or via `--ordewell-bin`, isolated auth files, live AF_UNIX egress sockets, and the gate itself (`BLOCKED_UNSAFE_AUTOPROGRESSION`). `--run --confirm-live` stays fail-closed. No live run has been executed: `executed_runs` is `[]`.
