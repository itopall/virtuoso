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
- **Daemon-side enforcement.** The Python gate does not stop a client that can read `server-<port>.token`. The token is now memory-only (section 5), which closes the token-file route for daemon children, but an unsandboxed same-UID child can still rewrite the settings, session and gate files, and the bypass remains for any process that obtains the token. `test_python_gate_does_not_stop_a_direct_token_holding_client` and `test_known_bypass_reproduced_when_token_file_is_left_on_disk` demonstrate the bypass on the real daemon. There is also a window between the settings read-back and the dispatch in which a direct client could change settings; the post-terminal read-back narrows it but cannot close it.

## 5. Daemon token / agent OS isolation (`BLOCKED_EVIDENCE`)

Question: can the daemon's HTTP bearer token and control API be separated at OS level from task agents and everything they spawn, so the Python gate cannot be bypassed? All evidence below is from the real daemon, model-free (`RealOrdewellAgentIsolationTests`, `test_upstream_sealed_read_only_child_…`).

**How 0.13.1 launches children (pinned source + observed):**

- Runner CLIs are spawned *by name* (`codex`, `claude`, `opencode`, `gemini`) through an augmented PATH (process PATH, then a login shell's PATH, then well-known bin dirs). The first PATH entry wins, so a benchmark-controlled directory can intercept every runner launch. A previous claim that no agent CLI was reachable was wrong on a host with `/usr/local/bin/codex`; the launcher now installs fail-closed stubs and a test proves the daemon's lookups land on them.
- Runner children inherit the daemon environment minus a few host-only variables, plus `ORDEWELL_MCP_TOKEN_<n>`: a per-grant token for a **separate** loopback MCP listener. That token is refused (401) by the control API.
- Non read-only `type: script` tasks run through `/bin/sh` in the workspace root, unsandboxed, and cannot be intercepted (`SHELL` is only used to read the login PATH).
- Read-only tasks run in Ordewell's own bwrap seal.

| Child kind | Token file | `/proc` of daemon | Control API on loopback | `settings.json` / session / gate file | Result |
| --- | --- | --- | --- | --- | --- |
| Unsandboxed child, token file on disk (old behaviour) | read | environ readable (no token in it), memory not readable (Yama 1) | 200 on GET/PATCH/`approve_review` | writable | **Task 2 ran without ACCEPT** (bypass reproduced) |
| Unsandboxed child, memory-only token (now default) | none exists | same | reachable, every call 401 / no token | **still writable** | API closed, filesystem not |
| Ordewell sealed read-only child | not visible | own PID namespace | own network namespace, nothing listening | not visible | closed at file, process and network level |
| Runner process forced through `bwrap_wrapper.sh` by a PATH shim (POC, fake runner) | not visible | own PID namespace, cleared env | own network namespace, connect fails | not visible | closed at file, process and network level |

**What was implemented (narrow, provable):** memory-only token (file unlinked after one read, never in env/argv/logs), fail-closed agent CLI stubs in the model-free daemon, and the tests above. No live sandbox component was added.

**Why this is not `OS_ISOLATION_VERIFIED`:**

1. Isolation only holds if *every* agent process is sandboxed. Unsandboxed script tasks cannot be intercepted, and a same-UID unsandboxed child rewrites `settings.json`, session state and the Python gate file without any token.
2. A sandboxed AI runner needs three channels punched back in — the MCP back-channel to the daemon, model egress, and git/worktree access — plus credentials. None of that can be exercised without a model call, and the fake runner cannot complete the Codex app-server handshake, so the MCP task grant (which exposes daemon-executed tools such as `run_command`) could not be probed at all.
3. The daemon lands and merges agent-written work outside any sandbox; a workspace-writable agent that can reach `.git/config` or hooks gets code execution in the daemon or controller.
4. Same-UID processes that are not daemon children (other tools on the host) are outside what a repo-only, no-sudo design can stop: without a second UID they can enter the namespaces.

**Smallest daemon-side change that would close it** (upstream `@ordewell/core`):

- A per-session *review hold*: once set, `prepareStart` refuses to start any task whose predecessor has no recorded operator acceptance, and `approveReview` / `run_plan` / supervisor / autorun paths honour the same check. The decision must live in the daemon's start path, not in a client.
- The hold and acceptance may only be changed with a controller credential that is distinct from the bearer token, passed over an inherited file descriptor or stdin at launch, and never written to disk or to any child environment. Settings writes (`supervisorLevel`, `autorun`, `mergeAtGatesAutomatically`, autonomy) must require it too.
- Optionally, a launch wrapper hook so every runner and script child starts through a caller-supplied sandbox command.

## 5b. Operator key isolation for the review-hold POC (`BLOCKED_EVIDENCE`)

Tests: `tests/test_benchmark_ordewell_operator_key_isolation.py` (real patched daemon, synthetic keys, script tasks only, 0 model calls).

| Option | Can a same-UID agent sign? | Proven on this host |
| --- | --- | --- |
| D. Same UID, TTY + `getpass` | Yes: rewrites the operator tool, PATH shim, opens the operator TTY, uses a same-UID ssh-agent as an oracle; Task 2 ran on a forged ACCEPT | Attack reproduced (real daemon) |
| A. Separate Linux UID | No, if the signer's key, code and socket are owned by that UID | Not provable: no second account, no `newuidmap`, no sudo. `unshare -r` / `bwrap --uid` keep the agent's kernel UID (a 0600 key made there is readable by the agent) |
| B. Offline / separate device | No: key never on the host; only the reviewed digest crosses | Not provable without a device |
| C. Hardware non-exportable key | Key cannot be copied, but a same-UID agent can still ask the token to sign unless each signature needs physical presence; the host display can still be spoofed | `/dev/tpmrm0` is `tss`-only, HID devices root-only |

What the POC now enforces (both fail closed on this host):

- Daemon: `signerUid` (an integer other than the daemon UID) is required, or the test-only `simulateSameUidSigner: true`. An ACCEPT counts only if the kernel says `signerUid` owns it: regular file opened `O_NOFOLLOW`, `nlink == 1`, not group/other-writable, same device and hold-directory inode as at launch (so symlinks, hardlinks, a swapped directory or a FUSE mount are refused). A validly signed ACCEPT written by the daemon UID (stolen key) is refused. Requests are written `0644` so a separate signer UID can read them.
- Operator CLI: refuses before any seed prompt when its UID owns the request / hold directory (also inside user namespaces) or when its code path is writable by that UID; `accept` needs `--expect-digest` from `show` and signs only the single in-memory copy that matches it.

Not verified: an ACCEPT written by a real second UID being honoured; any of A/B/C end to end; MCP / AI runner paths (need a model). The daemon-side check only helps if the operator key is outside the daemon UID; a setup that needs a second account or device must be created by the operator.

## 6. Remaining live blockers

`git >= 2.38` on the host (an isolated binary can be passed with `--git-bin`), `@ordewell/cli@0.13.1` on `PATH` or via `--ordewell-bin`, isolated auth files, live AF_UNIX egress sockets, and the gate itself (`BLOCKED_UNSAFE_AUTOPROGRESSION`). `--run --confirm-live` stays fail-closed. No live run has been executed: `executed_runs` is `[]`.
