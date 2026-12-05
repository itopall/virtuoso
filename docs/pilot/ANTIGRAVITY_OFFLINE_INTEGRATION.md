# Antigravity offline integration

Status: **offline contract only.** Nothing in this document or in
`tests/test_antigravity_offline_integration.py` was validated against a live
Antigravity service. The operator currently has no Antigravity entitlement.
The pilot security decision in [AGENT_RUNTIME.md](AGENT_RUNTIME.md)
("Antigravity mutation status") is unchanged: Antigravity stays disabled in
`config/agents.json` and `config/agents.pilot.example.json`. It has no task
capabilities and is not in any fallback chain. `BLOCKED_EVIDENCE` is unchanged.

## 1. Current state of Antigravity support

| Area | State | Evidence |
|---|---|---|
| Adapter `virtuoso/agents/antigravity.py` | **Working code.** It is not a stub. It is a `BaseAgentAdapter` subclass, the same type Codex and Claude Code use. | Shared `BaseAgentAdapter.execute` path |
| Discovery `detect()` | Working. It checks the version (`^1\.1\.12$` only), help tokens, and argv parser probes for `plan` and `accept-edits`. | `tests/test_agents.py`, new tests |
| Read-only discovery `detect_read_only()` | Working. Used by the plan critic (`--output-format json --json-schema`). | `tests/test_plan_critic.py` |
| Command `build_command()` | `--output-format text --print --sandbox --mode {plan,accept-edits} <prompt>`. The workspace is the exact process `cwd`. It never passes `--add-dir` or `--dangerously-skip-permissions`. | New and existing tests |
| Registry, router, orchestrator, task service | **Already shared.** There is no Antigravity-specific branch. The same capability router, fallback policy, worktree isolation, completion evidence, retry and BLOCKED handling apply. | New end-to-end tests |
| P0.2 environment | `env -i` allowlist (`PATH`, `HOME`, `LANG`, `LC_ALL`, `TMPDIR`). `credential_kind = None`, so Antigravity never receives Claude, Codex, `GEMINI_*` or `GOOGLE_*` credentials. A `credentials` entry for kind `antigravity` is rejected. | `test_agent_spawn_environment.py`, new tests |
| Pilot enablement | **Disabled by policy**, not because of missing code. See AGENT_RUNTIME.md. | `test_agent_policy.py`, `ShippedPolicyTests` |
| Live CLI contract | **Unknown or unverified.** See §3. | Only the CI-skipped `test_installed_antigravity_1112_*` touches a real binary |

No production code change was needed. The new tests found no gap in the shared
task-management path. They only add coverage that was missing for Antigravity
specifically:

- auto routing past an unavailable Antigravity;
- explicit-request BLOCKED;
- quota fallback;
- timeout, cancel and retry;
- real-process `env -i` for `agy`;
- result propagation.

## 2. Offline contract (what the tests prove)

`tests/test_antigravity_offline_integration.py` installs a **test-only** Python
script named `agy` in a temporary directory. The agent PATH is overridden to
contain only that directory. A guard fails the test if a real `agy` could be
resolved.

The script runs through the real `ProcessRunner`, `AgentRouter`,
`Orchestrator` and `CoordinationService`, inside an isolated git worktree.

| Behaviour | Result |
|---|---|
| Binary missing | `available=False`, reason `Executable not found: agy`, no spawn |
| Version other than 1.5.25 (pinned since #207; was 1.1.12, then 1.5.24) | `supported=False`, execute → `unsupported`, no execution |
| Auto routing, Antigravity unavailable or unsupported | Another eligible agent is selected; the Antigravity candidate is recorded with reason `unavailable` or `unsupported` |
| Explicit `agent=antigravity`, unavailable | Task **BLOCKED** (`no_eligible_agent`, "requested agent antigravity is unavailable"), no process started |
| Success (mutation) | `accept-edits`, `cwd` = task worktree, changed files recorded, canonical checkout untouched |
| Success (read-only) | Under `VIRTUOSO_AGENT_BOX=required`: `accept-edits` in a read-only workspace bind (ADR 0035); without the required box: `plan`. No writes |
| Exit 0 without required changes | `no_required_changes`, task FAILED. Never a silent success |
| Exit 0 with `jetski: no output produced …` on stderr (a tool denied in headless mode, #207) | `agent_tool_denied`, task FAILED, read-only or mutation, not retried |
| Non-zero exit | `nonzero_exit`, stderr propagated, task FAILED |
| Output with `rate limit` or `quota` | `quota`. Falls back to Codex only when `fallback_on` is configured |
| Timeout | Process group killed, `timeout`, eligible for automatic retry (`RETRY_WAIT`) |
| Cancellation | Process group stopped, `cancelled` |
| Manual retry | Second attempt succeeds, `retry_count=1` |
| Environment | Probes and execution see exactly the allowlist. No fake secret appears in the env, the result or `repr` |

The fake's output strings, exit codes and failure modes are **fixtures**. They
are not evidence of how the real CLI behaves.

## 3. Adapter assumptions (not officially verified)

These are encoded in the adapter or in the fixtures. They must be confirmed
live before anyone relies on them:

1. Exit code 0 means the task finished, and non-zero means failure. The real
   exit-code semantics are undocumented here.
2. Quota or entitlement exhaustion is visible as `rate limit` or `quota` in
   stdout or stderr. These are the generic `BaseAgentAdapter` markers. The real
   wording, and any authentication-failure wording, is unknown. Today an
   authentication failure surfaces only as `nonzero_exit` and does not trigger
   fallback.
3. The `--sandbox` and `--mode plan|accept-edits` flags actually confine
   execution, and the process `cwd` is the primary workspace. The current
   evidence is only the 1.5.24/1.5.25 help text and parser probes (#207).
   Since 1.5.24 `--print` takes the prompt as its value; the adapter puts the
   prompt right after it (`--sandbox --mode <m> --print <prompt>`). The parser
   probes end in `--version` and so cannot see a misplaced prompt: the real
   CLI accepted the old order there and refused it only at execution.
4. Observed for 1.5.24 (#207): `agy` reads only `HOME`. With a D-Bus session
   bus it uses the keyring (it finds `/run/user/<uid>/bus` by itself);
   without one, as in the box, it uses the JSON token file
   `.gemini/antigravity-cli/antigravity-oauth-token`, which alone is enough.
   The `agy` credential kind carries only `AGY_HOME`, the directory of a file
   login (docs/architecture/agent-integration.md); no secret variable exists.
5. SIGTERM, then SIGKILL, to the process group terminates `agy` and its
   children cleanly.
6. A prompt passed as the final positional argument after `--mode <mode>` is
   accepted. Only `--version` is used in its place in the parser probes.
7. In print mode, `agy` may ask for a command such as `agy --help` and have it
   refused (AGENT_RUNTIME.md). Observed live with 1.5.25 in the box (#207):
   the command is auto-denied, agy prints `jetski: no output produced — a tool
   required the "command" permission that headless mode cannot prompt for, so
   it was auto-denied.` on stderr, does nothing and exits **0** within seconds
   (no hang). The adapter classifies that stderr as `agent_tool_denied`
   (`denied_tool_markers`), so read-only tasks fail too instead of passing
   with an empty answer.

## 4. Live validation: preconditions and manual checklist (not done now)

Preconditions:

- a valid Antigravity entitlement;
- an operator-approved, reviewed `agy` build installed at
  `/opt/virtuoso-agent-runtime/bin/agy`;
- a disposable project and worktree;
- no production data;
- explicit operator approval for a model call.

Do not change the pilot policy upper bound as part of validation.

Checklist:

Model-free items done 2026-12-05 for 1.5.24 (#207; installed at
`~/.local/bin/agy`, not yet at the pilot runtime path):

- [x] `agy --version` output, and whether `_supported_version` must change (1.5.24; pin changed)
- [x] `agy --help` still lists `--mode`, `plan`, `accept-edits`, `--print`, `--sandbox`
- [x] Authentication works under the P0.2 allowlist (`env -i` + HOME). Record which HOME files are required (box, file login: only `.gemini/antigravity-cli/antigravity-oauth-token`).
- [ ] Read-only `plan` run: no file changes, exit code, stdout format
- [ ] `accept-edits` run in a worktree: writes stay inside `cwd`; an attempt to write outside is refused
- [ ] Shell-command request in print mode: exit code and message (assumption 7)
- [ ] Exact quota, entitlement and authentication-failure output and exit codes. Update `quota_error_markers` only from observed text.
- [ ] Timeout and cancel: no orphaned child processes remain
- [ ] Then decide whether `test_installed_antigravity_1112_*` needs updating, and whether the policy decision in AGENT_RUNTIME.md can be revisited

## 5. Test-safety note

The first local run of the new tests put `/usr/local/bin` on the fake's PATH.
The development host has a real `agy` there. Four tests that deleted the fake
binary therefore probed and launched the real `/usr/local/bin/agy`, with an
empty temporary HOME, no credentials, and a temporary cwd. It ended with
"timeout waiting for response".

The test now overrides the agent PATH to the fake directory only and aborts if
any real `agy` is reachable. CI runners have no `agy`.
