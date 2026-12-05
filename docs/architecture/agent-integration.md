# Agent instructions and shared AI infrastructure

How agent instructions, skills, memory, devices and worktrees reach two kinds
of agent: an **interactive** session a developer opens on this repository, and
a **Virtuoso run** — an agent the Virtuoso service starts inside a task
worktree. The boundaries below describe the deployed configuration
(`VIRTUOSO_WORKSPACE_MODE=worktree`, `VIRTUOSO_AGENT_BOX=required`,
`VIRTUOSO_AGENT_RUN_HOMES=on`). Source audit: Phase 24A (2026-11-27).

## Instruction loading

| File | Interactive session | Virtuoso run |
|---|---|---|
| `AGENTS.md` | Codex reads it natively; Claude Code via `CLAUDE.md`; Antigravity via `GEMINI.md` | Read from the task worktree when the target project carries one |
| `CLAUDE.md` | Claude Code entry; imports `AGENTS.md` | Same, from the task worktree |
| `GEMINI.md` | Antigravity entry; points at `AGENTS.md` | Same; Antigravity is disabled in `config/agents.json` |
| Machine global rules (`~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `~/.config/ai-rules/AGENTS.md`) | Loaded | Absent: the run home has no global instruction file |

`AGENTS.md` is the single source of project rules. `CLAUDE.md` and
`GEMINI.md` carry no rules of their own, so a rule changes in one place.

A Virtuoso run reads the **target project's** files, not this repository's.
These files govern Virtuoso runs only when Virtuoso works on itself; other
projects need their own `AGENTS.md` plus entry files (the project-bootstrap
`create-if-absent` templates provide them).

## Boundaries of a Virtuoso run

| Boundary | Mechanism | Consequence |
|---|---|---|
| Isolated home | `virtuoso/agent_home.py`: fresh run home per run; only the CLI login is copied in and written back. Claude gets `.claude/settings.json = {}` and a `.claude.json` reduced to `CLAUDE_STATE_KEYS`; Codex runs `--ignore-user-config --ephemeral` | No global rules, skills, hooks, plugins, MCP servers or history reach the run |
| Tool allowlist | `virtuoso/agents/claude.py` passes `--tools Read,Glob,Grep,Edit,Write,Bash` (read-only tasks: `Read,Glob,Grep`) | The `Skill` and `Agent` tools are unavailable |
| Filesystem | `virtuoso/agent_box.py` (bubblewrap): binds only the task worktree and the run home; `/etc/virtuoso` and `/etc/claude-code` (Claude Code managed settings) are empty in the box | Symlinks into the operator home (for example installed skills) resolve to nothing inside the box; host managed hooks (git-guard) do not apply to a boxed run (#173) |
| Network | slirp4netns user-mode network; no host loopback, no LAN | Cameras (ISAPI/RTSP), Jetson (SSH) and the Virtuoso API are unreachable |
| Git | Worktree index/stage allowed; refs, repository config, hooks and commit objects are not writable (ADR 0029) | Branch, worktree and commit creation belong to Virtuoso's review/publish flow. Virtuoso's own git never runs repository hooks; its remote delivery push applies the shared pre-push rules in process (ADR 0031) |
| Memory | Run home carries no memory plugin or database | Memory stays off by construction |

These are security properties of ADR 0029, not gaps. Any change that widens
one of them needs its own ADR.

### Agent login (#172)

A run home carries only a **file** login: the profile's credential file at
the persistent home (`~/.claude/.credentials.json`, `$CODEX_HOME/auth.json`
or `~/.codex/auth.json`, `$AGY_HOME/.gemini/antigravity-cli/antigravity-oauth-token`
or the same path under `~`) or a configured login variable
(`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
`CLAUDE_CODE_OAUTH_TOKEN`). A login kept in a keyring (Secret Service, for
example codex `cli_auth_credentials_store = "keyring"`) never reaches it:
the box has neither `/run/user/<uid>` nor the host network namespace, so
no D-Bus, and codex runs with `--ignore-user-config`.

- Without a login, claude, codex and agy runs are refused before the agent
  starts with `error_type = agent_credentials_missing`; the CLI probe
  (`GET /agents/{agent}/probe`) then reports `logged_in: false` and
  `run_home_login: false` even when the host CLI itself is logged in.
- Codex with a keyring login on the host: give Virtuoso its own codex home
  with a file login, kept apart from the operator's `~/.codex`. Log in once
  with `CODEX_HOME=<virtuoso codex home> codex login` (a 0700 directory
  outside any project), then pass that directory to the daemon as
  `CODEX_HOME` with `VIRTUOSO_AGENT_CREDENTIALS_CODEX=CODEX_HOME`.
  Runs copy its `auth.json` in and write a refreshed login back there. This
  is a separate grant, revocable on its own; its token is stored on disk
  (0600), the operator's own codex login stays in the keyring.
- Antigravity (`agy` 1.5.24+, #207) keeps the host login in the keyring and
  finds the session bus at `/run/user/<uid>/bus` even without
  `DBUS_SESSION_BUS_ADDRESS`; without a bus it uses a file token. Give
  Virtuoso its own agy home (0700, outside any project) and log in once with
  the bus pointed nowhere:
  `env HOME=<virtuoso agy home> DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent/bus agy`.
  The token lands at `.gemini/antigravity-cli/antigravity-oauth-token`
  (0600, JSON). Pass the directory to the daemon as `AGY_HOME` with
  `VIRTUOSO_AGENT_CREDENTIALS_AGY=AGY_HOME`. agy itself reads only `HOME`;
  `AGY_HOME` is Virtuoso's and the run sees it pointing at its own run home.
  The browser that sign-in opens writes its own profile into that home
  (`.config/google-chrome`); only the token file reaches a run, but the
  browser profile can be removed afterwards. agy is still disabled in
  `config/agents.json` until the live checks in #207 pass.
- agy updates itself in place by default, and the adapter accepts exactly one
  version (`AntigravityAdapter._supported_version`). Virtuoso spawns agy with
  `AGY_CLI_DISABLE_AUTO_UPDATE=1`; set the same variable for the operator's
  own interactive agy (e.g. `export AGY_CLI_DISABLE_AUTO_UPDATE=1` in the
  shell profile), otherwise an update makes the agent `unsupported` until the
  pin is reviewed and moved.

## Memory

Memory is off for this repository in both modes. Interactive sessions take
context from repository documents and GitHub issues/PRs. Turning memory on
for a piece of work is a separate, user-approved procedure outside this
repository; nothing here activates it.

## Device development

For code that talks to hardware (Hikvision cameras, Jetson devices, IoT
panels):

1. Virtuoso runs build and test against recorded fixtures and mocks: captured
   ISAPI responses, short recorded streams, synthetic telemetry.
2. The operator runs hardware tests outside the box as a separate, approved
   step and records the evidence in the issue or PR.
3. Device credentials and stream URLs stay out of repositories and out of the
   agent environment; Virtuoso redaction is a second line, not the first.

The network boundary stays as it is; device access is an operator step.

## Worktrees

| Layer | Location | Owner |
|---|---|---|
| Virtuoso task worktrees | `<projects root>/.virtuoso/worktrees`, one branch per attempt (ADR 0009) | Virtuoso |
| Claude Code desktop worktrees | `<repo>/.claude/worktrees` | Interactive developer |

Inside a Virtuoso run the agent works in the worktree it was given. A skill or
workflow that creates a branch or worktree (for example
`using-git-worktrees`) belongs to interactive sessions only.

## Skill routing

Interactive sessions use the machine's global Primary/Helper routing (at most
one Primary and one Helper skill per complex task, zero for routine edits).
This repository does not copy those rules, so the global source stays the
single source of truth. Virtuoso runs receive no skills unless
`VIRTUOSO_AGENT_SKILL_BUNDLE=required` (default `off`): ADR 0030's read-only,
hash-verified bundle then delivers at most one Primary and one Helper skill per
task, chosen by task capability, and zero for a task no route matches.
ADR 0030 is accepted on conditions: Codex skill runs may be switched on by an
operator ([Codex-only activation](../pilot/SKILL_BUNDLE_ACTIVATION.md)); a
Claude run that would receive skills is refused before it starts
(`skill_agent_unverified`) and, with the shipped agent configuration, the task
continues on Codex. A run that uses a skill it was not given is rejected
(`skill_policy_violation`) and never retried on another agent.

## Status documents

| File | Role | State |
|---|---|---|
| `PROJECT_STATUS.md` | Canonical open-work list read by the Proje Pusulası panel, together with GitHub issues/PRs, milestones and recent commits | Current |
| `PROJECT_STATE.md` | Detailed verified snapshot (HEAD, test counts, diff hashes) | Historical: last verified 2026-09-14 at `f58eaa5`; its test command names a file that is no longer in the repository (issue #69) |
| `ARCHITECTURE.md`, `docs/architecture/`, `docs/decisions/` | Design and rationale | Current per ADR index |
| Root `*_REPORT.md` | Phase reports | Historical evidence |

Current state comes from `PROJECT_STATUS.md` and GitHub. Resolving
`PROJECT_STATE.md` (refresh it as a dated snapshot, or retire it in favour of
`PROJECT_STATUS.md`) is tracked in issue #69; no new status file is added.

## Verification status

- Loading of `CLAUDE.md` → `AGENTS.md` in a fresh Claude Code session: not yet
  verified (file presence is not proof of loading).
- Boundaries above: read from source on master `8d875d9`; the live two-agent
  boxed run of issue #47 is the existing runtime evidence.
