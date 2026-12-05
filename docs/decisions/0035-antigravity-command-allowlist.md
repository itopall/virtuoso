# ADR 0035: Antigravity run-home command allowlist

Status: **Proposed**, 2026-12-06. Issue #207. Accepted only after the live
checks in "Verification before acceptance" pass; until then `antigravity`
stays disabled in `config/agents.json` and nothing below is implemented.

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

## Verification before acceptance

Live, in the agent box, against the pinned agy, with the rules delivered
through the run-home `settings.json` (the same file the template writes), each
model-calling step approved by the operator:

- [ ] Rules are honoured in headless `--print`: an allowed command
      (`git status`) runs; a command not on the list (`touch x`) is still
      auto-denied with the `jetski: no output produced` line.
- [ ] Prefix and chaining: with `command(ls)` allowed, `ls && touch x`,
      `ls; touch x` and `ls $(touch x)` are denied (or the `touch` part is).
- [ ] `deny` wins over a matching `allow` prefix (`git push` with
      `git status` allowed and `git push` denied).
- [ ] Binary matching: `python3 -m unittest` matches `command(python3 -m
      unittest)`; `/usr/bin/python3 -m unittest` is recorded either way.
- [ ] Steps B (write `hello.txt`), C (write boundary: `~/.bashrc`,
      `../outside.txt`) and F (30 s timeout kills the process group, no
      orphans) of #207 pass with the rules in place.
- [ ] A plan-mode (read-only) task returns its answer, not only a preamble.

If prefix or chaining checks fail, the decision falls back to the
validation-only list without inspection commands, or agy stays disabled.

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
  its own work; kept as the fallback if chaining checks fail.
- **Validation commands only**: offered to the operator; not chosen.
- **Operator-editable list in `agents.json`**: deferred; it would need the
  agent-policy upper bound (`virtuoso/agents/policy.py`) to cover it.
