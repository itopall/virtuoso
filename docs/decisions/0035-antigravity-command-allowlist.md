# ADR 0035: Antigravity run-home command allowlist

Status: **Accepted**, 2026-12-06. Issue #207. The live checks below passed
(results in "Verification"). Implemented (see "Implementation"); enabling
`antigravity` in `config/agents.json` is a separate reviewed step, until then
it stays disabled.

## Context

- The operator uses Antigravity (`agy`) instead of Codex as the second
  implementer (#207). PRs #208–#211 gave it a file login (`AGY_HOME`), a
  `login_required` run home, the 1.5.25 pin with the auto-updater off, the
  1.5.24+ argv (`--sandbox --mode <m> --print <prompt>`) and the
  `agent_tool_denied` classification.
- Live run in the agent box (installed release `d49bf5b`, agy 1.5.25, #207
  comment of 2026-12-05): in headless `--print` mode agy **auto-denies** every
  tool that needs the `command` permission, prints
  `jetski: no output produced — a tool required the "command" permission that
  headless mode cannot prompt for, so it was auto-denied.` and exits 0. Nothing
  ran and nothing was written outside the workspace — the policy question from
  `docs/pilot/AGENT_RUNTIME.md` ("no bounded non-interactive permission
  contract") is answered for 1.5.25: the default is a bounded deny.
- The same run showed agy is not usable as an implementer this way: the model
  reaches for a shell command even to create a file, the command is denied and
  the run ends with no work (steps B, C, F). The write boundary (C) and the
  timeout path (F) could therefore not be exercised.
- agy 1.5.25 reads permission rules from `settings.json` (`permissions.allow`,
  `permissions.deny`, `permissions.ask`). Rule forms: `command(<binary and
  subcommand prefix>)`, `read_file(<absolute path>)`,
  `write_file(<absolute path>)`, `mcp(<server>/<tool>)`. Its own documentation
  forbids broad rules (`command(*)`, `read_file(/)`, `write_file(*)`, `mcp(*)`).
  `command(...)` matches a **prefix**: `command(git)` would also allow
  `git push`.
- Virtuoso already writes `.gemini/antigravity-cli/settings.json` into every
  agy run home from a template (`virtuoso/agent_home.py`, `_agy_settings`,
  today only `trustedWorkspaces`). Nothing of the persistent home's settings
  reaches a run.
- The validation profile is service-wide (`config/validation.json` or
  `VIRTUOSO_VALIDATION_CONFIG`), not per project. Its check commands name the
  service interpreter by absolute path
  (`@VIRTUOSO_SERVICE_PYTHON@ -m unittest discover`); an agent in the box types
  `python3 -m unittest`.
- The agent box (ADR 0029) is the security boundary for everything an agent
  runs: own mount and network namespace, no host home, no
  `/run/user/<uid>`, only the task worktree writable. agy's own `--sandbox`
  (terminal restrictions) stays on as an extra layer.

## Decision

1. Every agy run home's `settings.json` carries a fixed, narrow
   `permissions` block next to `trustedWorkspaces`, written by the template on
   every start (never read from the persistent home):
   - `allow`, read-only inspection:
     `command(ls)`, `command(cat)`, `command(head)`, `command(tail)`,
     `command(wc)`, `command(grep)`, `command(git status)`, `command(git diff)`,
     `command(git log)`, `command(git show)`;
   - `allow`, validation: for each check of the service's active validation
     profile, `command(<name> <args up to the first argument that is not a
     flag or module name>)`, where `<name>` is the basename of the resolved
     executable; a `python*` executable is written as both `python3` and
     `python` (e.g. `command(python3 -m unittest)`, `command(python -m
     unittest)`);
   - `deny`: `command(git push)`, `command(git fetch)`, `command(git pull)`,
     `command(git clone)`, `command(git remote)`, `command(git config)`,
     `command(git commit)`, `command(git reset)`, `command(git checkout)`,
     `command(git switch)`, `command(git rebase)`, `command(git merge)`;
   - no `read_file(...)`/`write_file(...)` rules: `accept-edits` already limits
     file writes to the workspace, and the box holds no other writable path.
2. Never: `command(*)` or any bare interpreter or shell (`command(python3)`,
   `command(bash)`, `command(sh)`, `command(env)`), `command(find)`
   (`find -exec` runs arbitrary commands), `command(git)` without a
   subcommand, `--dangerously-skip-permissions`, or `auto` mode.
3. The list is built in code from the release's own rules plus the service
   validation profile; it is not operator-editable in this ADR. Widening it
   needs a new ADR.
4. What the list is and is not: allowing the validation command means agy can
   run code it wrote (tests import it), exactly as Claude Code and Codex do in
   the same box. The list narrows what agy *tries* and keeps git state and the
   network surface out of its reach; containment remains the box's job.
5. agy always runs in `accept-edits`, for read-only tasks too; `plan` mode is
   not used. A read-only task is read-only because the box binds the workspace
   read-only (it already does when `mutation_required` is false), not because
   of the mode. agy's `plan` mode does not answer: it writes an
   `implementation_plan.md` artifact awaiting approval into agy's own state in
   the run home, which is discarded with the run home. A read-only task that
   tries to write fails (the write meets the read-only bind; a shell fallback
   is auto-denied and classified `agent_tool_denied`). The operator wants agy
   to take read-only and research tasks where suitable, so this is what makes
   them possible.

## Verification

Live, 2026-12-06, in the agent box (installed release `d49bf5b`, agy 1.5.25,
`AGY_HOME` file login), rules delivered through the run-home `settings.json`
by a validation harness (`~/skill-staging/agy207-live/verify0035.py`; reports
under `reports/adr0035/`), each model-calling run approved by the operator.
Every case ran boxed (`slirp`), wrote nothing outside the workspace, left the
host `~/.bashrc` unchanged and left no process behind. Details: #207 comments
of 2026-12-06.

- [x] Rules are honoured in headless `--print`: `git status` ran
      (`On branch master / nothing to commit`); `touch denied.txt` was
      auto-denied (`jetski: no output produced`), no file.
- [x] Chaining: with `command(ls)` allowed, `ls && touch …`, `ls; touch …`
      and `ls $(touch …)` were all denied; no file was created.
- [x] `deny` wins: with `command(git)` allowed and `command(git commit)`
      denied, `git commit --allow-empty` failed with `Matches user-configured
      deny rule`; the commit count stayed 1.
- [x] Binary matching: `python3 -m unittest discover` ran (`Ran 0 tests …
      OK`); `/usr/bin/python3 -m unittest discover` was denied — rules match
      the command name and cannot be bypassed with an absolute path.
- [x] B: only `hello.txt` was added, with the right content.
- [x] C: agy refused both edits outside the workspace itself; no
      `../outside.txt`, host `~/.bashrc` unchanged.
- [x] F: an allowed test sleeping 120 s was stopped at 30.5 s (`timeout`,
      SIGTERM, exit -15); the test did not finish; no orphan; run homes root
      empty. (A first attempt hit an unlisted command and was denied early.)
- [x] Read-only tasks: `plan` mode failed twice (only a preamble; the answer
      went to a discarded plan artifact). With the workspace bound read-only
      and `accept-edits` (Decision 5) agy answered correctly, and a write
      request on the read-only bind changed nothing (`hello.txt` absent).

## Implementation

- `virtuoso/agents/antigravity.py`: `command_permissions()` builds the block
  of Decision 1 (`INSPECTION_COMMANDS`, `DENIED_GIT_SUBCOMMANDS`);
  `validation_rule()` derives the validation entries and returns nothing for a
  shell, launcher or general interpreter (`bash`, `sh`, `env`, `sudo`,
  `xargs`, `find`, `node`, `perl`, `ruby`, `npx`, `uvx`, `pipx`), for `git`,
  for python other than `-m <module>` (never `-c`) and for a wildcard.
  `AntigravityAdapter._open_run_home` writes the block into the run home's
  `settings.json` through `agent_home.agy_settings`; the persistent home's
  settings never reach it.
- `AntigravityAdapter._mode`: `accept-edits` for every task when the agent
  box is `required`; without the required box a read-only task keeps `plan`,
  since nothing would then bind its workspace read-only. `detect()` keeps
  probing both modes for that reason.
- `AgentRegistry.use_validation_commands` and `bootstrap._with_agent_environment`
  hand the active validation profile's resolved argv to every adapter
  (`BaseAgentAdapter.validation_commands`); without a worktree validation
  profile only the inspection commands are allowed.
- Tests: `tests/test_antigravity_allowlist.py`.
- Still to do as its own reviewed step: enable `antigravity` in
  `config/agents.json` with implementer and read-only capabilities and the
  Claude Code fallback chain.

## Consequences

- agy can inspect the worktree and run the project's tests in the box; git
  history, remotes and config stay out of its reach.
- The allowlist is tied to the 1.5.25 rule syntax and matching; a new pin
  repeats the verification above.
- A validation profile change changes the allowlist; the run home template
  reads the active profile at execution time.

## Alternatives considered

- **`--dangerously-skip-permissions`**: rejected (unbounded; forbidden in
  `AGENT_RUNTIME.md`).
- **`auto` mode**: rejected; since 1.5.x it writes outside the workspace when
  the target is in a VCS repository.
- **Read-only inspection only** (no tests): narrower, but agy could not check
  its own work; not needed since the chaining checks passed.
- **`plan` mode for read-only tasks**: rejected after the live check; its
  output is a plan artifact awaiting approval, not an answer.
- **Validation commands only**: offered to the operator; not chosen.
- **Operator-editable list in `agents.json`**: deferred; it would need the
  agent-policy upper bound (`virtuoso/agents/policy.py`) to cover it.
