# ADR 0030: Read-only, version-pinned skill bundle for agent runs

Status: **Accepted (conditional)** — Phase 24E, 2026-11-27.
Implemented in `virtuoso/skill_bundle.py` behind
`VIRTUOSO_AGENT_SKILL_BUNDLE=off` (default; behaviour unchanged).

Conditions of the acceptance:

1. **Codex skill runs are accepted** (live: Phase 24D.5 L3/L4). They may be
   switched on only by an operator, through the Codex-only procedure in
   [`docs/pilot/SKILL_BUNDLE_ACTIVATION.md`](../pilot/SKILL_BUNDLE_ACTIVATION.md);
   nothing activates them automatically.
2. **Claude skill runs stay refused** (`ClaudeAdapter.skill_enforcement_verified
   = False`, reason `enforcement_unverified`). Lifting the gate is a separate
   change: a tested CLI version in `CLAUDE_SKILL_TESTED_VERSIONS`, a live L2
   run on that version, a review of this ADR and operator approval.
3. **Residual risks below are accepted for a single-operator host** only
   (O2 in particular); a multi-user host needs a dedicated service user first.
4. Evidence is read within the limits stated under "Evidence boundaries".

## Implementation notes

- Builder: `build_bundle(store, {name: dir}, provenance)`; operator CLI
  `scripts/build_skill_bundle.py`. Verifier: `verify_bundle` (descriptor
  walk without following links; owner, no write/exec bits, exact file set,
  per-file SHA-256, manifest hash = directory name).
- Configuration: `VIRTUOSO_AGENT_SKILL_CONFIG` (absolute path; shape in
  `config/skills.example.json`), store `VIRTUOSO_AGENT_SKILL_BUNDLE_ROOT`
  (default `<projects root>/.virtuoso/skill-bundles`). `required` needs
  `VIRTUOSO_AGENT_BOX=required`. Routes are keyed by task capability
  (ADR 0014/0015): the first route whose capability the task requires
  applies; no match = zero skills.
- Each CLI skill root in the run home (`.claude/skills` for Claude;
  `.codex/skills` and `.agents/skills` for Codex) is an empty read-only tmpfs
  in the box, and only the routed Primary/Helper directories are bound inside
  it. A task with no route gets the sealed, empty roots: zero skills, and
  nothing the CLI would install there itself (Codex `.system`). `agy` has no
  skill path and is refused when a route selects skills.
- The bound directories are the verified ones: `verify_bundle(hold=…)` opens
  them before hashing them through their own descriptors, and the box binds
  those descriptors (`--ro-bind-fd`, bwrap ≥ 0.5). A directory renamed into
  place afterwards is not what the box sees; a mapped source that is or lies
  below a link refuses the run.
- Claude runs with the bundle required get a run-home `settings.json` with
  `disableSkillShellExecution`, `disableBundledSkills` and
  `disableDirectMcpSkills` set. Bundle markdown is refused at build and at
  every verification if it carries `allowed-tools`/`hooks` frontmatter or
  inline shell (`` !`…` ``).
- The workspace's own `.claude/skills`, `.agents/skills` and `.codex/skills`,
  when present, are hidden under an empty read-only tmpfs; a link there
  refuses the run.
- Refusal evidence carries a fixed reason code (`skill_bundle.REASON_CODES`),
  never an error message.
- Observed use is recorded apart from delivery: `box_evidence.skill_use`
  (`trust: agent_output`). Claude runs that received skills stream JSON
  (`--output-format stream-json --verbose`); only `Skill` tool calls are
  counted (names of delivered skills, others as a number) and the stream is
  replaced by its final result text, so no transcript is stored. Codex skill
  runs add `exec --json` (see Runtime compatibility). The observation is
  untrusted agent output; it is used only to reject a run
  (`skill_policy_violation`), never to accept one.
- Activation and rollback: `scripts/skill_bundle_admin.py`
  (`status | activate | rollback | journal`). Activation verifies the bundle
  and that it holds every allowed skill, rewrites the configuration
  atomically (0600) and appends to `<store>/activations.jsonl` (time,
  action, previous, active, uid, label; no paths). Rollback re-activates the
  journal's previous bundle after verifying it again. The service reads the
  configuration at start; a change takes effect on the next restart, which
  stays an operator step.
- Configuration safety: the configuration and journal must be regular files
  reached without a link, owned by the service user, not writable by group or
  others, in a directory others cannot write (refused with `config_invalid`).
- Preflight: `pilot_operations._skill_bundle_check` (host preflight) FAILs a
  required bundle that does not verify and WARNs on an active bundle that the
  journal does not record; the service refuses to start with a required
  bundle that fails its preflight.

## Runtime compatibility (Phase 24D.2/24D.4/24D.6 live runs, 24D.3/24D.5/24E fixes)

- Claude Code 2.1.332 keeps skills of its built-in plugins (`cc-plugin-*`:
  `design`, `doctor`, `plugin-authoring`) available; `disableBundledSkills`
  does not remove them. Pre-approving only the routed skills
  (`Skill(<name>)` in `--allowedTools`) does **not** deny the others: the
  24D.4 live run loaded `plugin-authoring` with no rule. The CLI's Skill
  permission check (installed binary's strings) auto-allows a prompt skill
  that declares nothing beyond its text; deny rules are checked before that
  and before allow rules, so "deny all but the routed skills" cannot be
  written as rules.
- Claude enforcement (Phase 24D.5), evaluated in two parts:
  - *Prevention* (known names only): `--disallowedTools` denies every name
    in `CLAUDE_DENIED_SKILLS` that was not delivered, and the run home
    switches off `cc-plugin-plugin-authoring@builtin` (`enabledPlugins`).
    Security and privacy plugins (`sec-default`, `privacy`,
    `hipaa-default`, `telemetry`) are never switched off. A skill the next
    CLI version adds is not covered. Not verified live.
  - *Detection*: any run whose observed use shows a call to an undelivered
    skill (`skill_use.unexpected > 0`, Claude or Codex) is rejected: output
    dropped, `error_type=skill_policy_violation`, which the orchestrator never
    falls back on whatever `fallback_on` lists, and which no quota match can
    replace.
  - *Gate*: without a strict, verified permission policy Claude skill runs
    stay fail-closed: `ClaudeAdapter.skill_enforcement_verified = False`
    refuses a Claude run that would receive skills before its process starts
    (`skill_agent_unverified`, reason `enforcement_unverified`). Zero-skill
    and bundle-`off` Claude runs are unchanged.
  - *Live check (24D.6, gate lifted inside the harness only)*: the
    out-of-bundle `plugin-authoring` call failed (`Unknown skill`: the plugin
    switch removed it), the routed canary skill worked, `privacy`,
    `telemetry` and `agents-md` stayed loaded. The deny-rule path itself
    (`design`, `doctor`) was not exercised live.
- Claude CLI version allowlist (Phase 24E): the deny list and plugin switch
  hold for the tested CLI only, and the CLI updates itself. A Claude run that
  would receive skills on a version not in `CLAUDE_SKILL_TESTED_VERSIONS`
  (`2.1.332`) is refused before its process starts (`skill_agent_unverified`,
  reason `cli_version_untested`); an unparsable version line is untested.
  Zero-skill runs are unaffected.
- Init skill-list guard (Phase 24E): a Claude skill run's stream init event
  lists the skills the CLI offers. Each one that is neither delivered nor in
  `CLAUDE_DENIED_SKILLS` counts as `unexpected`, called or not, so a CLI that
  starts offering a new skill is rejected instead of trusted. A stream
  without an init skill list adds nothing (calls are still counted).
- Routing with Claude as the default agent (Phase 24E): refusals that mean
  "this agent cannot take skills" (`enforcement_unverified`,
  `cli_version_untested`) fail as `skill_agent_unverified`, before any
  process starts; `config/agents.json` lets Claude Code fall back to Codex on
  it, so a task that needs skills runs on Codex with them. A task with no
  route stays on Claude. A broken bundle (`skill_bundle_unavailable`) and a
  policy violation (`skill_policy_violation`) never fall back.
- Codex 0.172.0 discovers the bound skills (its rendered prompt input lists
  only the routed skill; checked offline with `codex debug prompt-input` in
  the box). Its own Linux sandbox refuses to set up its helper when its home
  lies under the temporary directory (`/tmp`) and then runs no command, so a
  listed skill can never be read: the 24D.2 live run failed for that reason
  (its project root was under `/tmp`). A Codex run that receives skills with
  its run home under `/tmp` is refused (`runtime_unsupported`); the
  preflight warns (`codex_runtime_tmp`). Elsewhere Codex reads the
  read-only, descriptor-bound `SKILL.md` through its own sandbox.
- Codex observed use: skill runs add `exec --json`; a completed
  `command_execution` naming `skills/<delivered>/SKILL.md` counts as use,
  any other `skills/<name>/SKILL.md` as unexpected; events are reduced to
  the final agent message (commands, output and reasoning are not kept).
  With the bundle required, the detect contract also requires `--json`.
- Bundle `off` is unchanged: a Codex run then still sees the workspace's
  `.agents/skills` and its own `.system` skills (pre-existing behaviour).

## Residual risks and open findings (Phase 24E)

| Id | Severity | State |
|---|---|---|
| O2 | Medium (residual, **accepted for a single-operator host**) | A process with the service's own UID can change bundle files in place after verification: mode bits do not stop an owner, and binding the verified descriptor stops path swaps, not in-place writes. The boxed agent cannot (read-only binds and tmpfs roots; live runs left the bundle unchanged). On this host the service, the operator and interactive agents share one UID, which can already change the service's environment, code and credentials, so the bundle adds no new authority. Not acceptable on a shared or multi-user host, or where interactive agents are untrusted: there a dedicated service user owning the store (operator read-only) or a per-run sealed copy comes first (ADR 0029/0030 revision). |
| O5 | Closed (live, 24D.5) | Codex, root under `/var/tmp`: read the delivered `SKILL.md` (exit 0, canary in its output and in the answer), `skill_use` observed via `codex-json`, no other skill read; the zero-skill run saw no skill. Runs under `/tmp` refuse. |
| E1 | Medium, contained | Claude built-in plugin skills are reachable on an unprotected run (24D.4). Contained: Claude skill runs are refused; plugin switch verified live (24D.6); deny rules for `design`/`doctor` not exercised live; a violation is rejected without fallback. |
| V1 | Medium, contained | The deny list and plugin switch are per Claude CLI version and the CLI auto-updates. Contained by the version allowlist (untested versions get no skills) and the init guard. Each new CLI version needs a live L2 run before it joins the allowlist. |
| R1 | Low | Detection counts attempts: a model that tries an undelivered skill on its own fails the task even when the call was refused. Fail-closed by design; the rate is to be watched once Claude skill runs are allowed. |
| — | Low | With the bundle off, Codex still sees workspace `.agents/skills` and `.system` skills (unchanged default). |
| D2 | Low | Build-time race between `stat` and `open` of a source file; sources are operator-controlled. |
| D3 | Closed | Run-home skill roots are read-only tmpfs; the agent cannot add skills there. |
| D5 | Low | `DENIED_SKILLS` is a name list; the allowlist, content check, pinning and review are the controls. |
| D6 | Low (inherent) | Skill text is a prompt-injection surface and the box keeps internet through slirp (ADR 0029). |
| — | Low | Activation needs a service restart; nothing restarts the service automatically. |

## Evidence boundaries

- `box_evidence.skill_bundle` records **delivery** (bundle id, route,
  primary, helper, names) as decided before the run. The bundle id proves
  the content at verification, not at the moment the agent read it (O2).
- `box_evidence.skill_use` records **observed use** from the agent's own
  output (`trust: agent_output`). It is untrusted: it can only reject a run,
  never prove that a skill was followed. `invoked` lists delivered skills
  whose call/read appeared; `unexpected` is a count of anything else
  (undelivered calls or reads, unexpected offered skills) without names.
- Codex use is inferred from a completed command naming
  `skills/<name>/SKILL.md`; reading by other means would not be seen.
- No transcript, command, command output or reasoning is stored; a rejected
  run's output is dropped.
- Live evidence (Phases 24D.2–24D.6) covers Claude Code 2.1.332 and
  codex-cli 0.172.0 on this host only, with synthetic canary skills and
  read-only tasks; mutating tasks with skills were covered by synthetic tests.

## Backup scope

- `VIRTUOSO_AGENT_SKILL_CONFIG` (`skills.json`): non-secret JSON; include it
  with `backup_pilot.py create --include-config <path>` (it passes the
  backup's secret filter).
- Bundle store and activation journal
  (`<projects root>/.virtuoso/skill-bundles/`, `activations.jsonl`): **not**
  in the pilot backup (it copies `.virtuoso/projects/<project>` only).
  Preserve them separately (copy, then `verify_bundle` on restore), or
  rebuild from the pinned sources: a bundle is content-addressed, so the same
  sources give the same id. Keep the journal; without it the preflight WARNs
  (`activation_unjournaled`).
- Run homes are ephemeral and never backed up; credentials stay excluded.

## Context

The machine has a shared skill infrastructure (own skills from
`engineering-skills`, third-party skills pinned in
`engineering-infrastructure/external-skills.json`, installed under
`~/.agents/skills` with symlinks from each CLI home). Interactive sessions use
it with global Primary/Helper routing.

Virtuoso runs receive none of it, by design:

- `virtuoso/agent_home.py` gives every run a fresh home and copies only the
  login ("no hook, MCP server, skill or history reaches the run").
- `virtuoso/agents/claude.py` allowlists `Read,Glob,Grep,Edit,Write,Bash`;
  the `Skill` tool is not available.
- `virtuoso/agent_box.py` binds only the worktree and the run home, so the
  installed skill symlinks point at nothing inside the box.
- The installed own-skills copy contains project-specific anchors (other
  projects' data) that the sanitized packaged copy omits.

We want selected skills inside runs without weakening ADR 0029: no operator
home exposure, no mutable shared state between runs, no hooks, plugins, MCP
servers or memory, and no cross-project leakage.

## Decision (proposed)

### 1. Bundle = immutable, content-addressed directory

An operator command builds a bundle from explicitly listed skill sources into
`<state root>/skill-bundles/<bundle-id>/`:

- Real bytes are copied; every symlink is resolved at build time and rejected
  if it leaves the skill's source directory.
- Files are written `0444`, directories `0555`; executable bits are stripped.
  Skill scripts are readable reference, never run by Virtuoso.
- `manifest.json` records, per skill: name, source (repository URL or local
  package), source commit or version, relative path and SHA-256 of every
  file. `bundle-id` = SHA-256 of the canonical manifest without its own id.
- Own skills come from the sanitized `engineering-infrastructure` package, not
  the installed private copy, so another project's anchors never enter a
  bundle.

A bundle never changes after build. A new skill version is a new bundle.

### 2. Selection and routing

Configuration `config/skills.json` (schema-versioned, validated like
`config/agents.json`):

- `active_bundle`: one `bundle-id`.
- `allow`: skills from the bundle that runs may see. Excluded by default:
  skills that need subagents, the network or GitHub (for example
  `research`, `code-review`, `chief-of-staff`, `dispatching-parallel-agents`),
  and skills that create branches or worktrees (`using-git-worktrees`).
- `routing`: task kind → `{primary, helper?}` mirroring the global
  Task-to-Skill map. The validator rejects more than one Primary and one
  Helper per kind and rejects pairs the global rules mark as overlapping.
  A task kind with no entry runs with zero skills, matching the global
  "simple task = 0 skills" rule.

Project policy (ADR 0026) may narrow `allow` and `routing` for a project; it
can never widen them.

### 3. Delivery into a run

New setting `VIRTUOSO_AGENT_SKILL_BUNDLE=off|required` (default `off`).

With `required`:

1. Before the agent starts, Virtuoso re-hashes the active bundle against its
   manifest. Any mismatch, missing bundle or invalid configuration blocks the
   run (fail closed, no fallback to a run without skills).
2. Only allowed skills are bound into the box, read-only, at the CLI's skill
   path inside the run home (`.claude/skills/<name>` for Claude; for Codex
   the path its pinned CLI version reads, verified at implementation).
   Nothing else from the bundle and
   nothing from the operator home is bound.
3. The Claude adapter adds `Skill` to `--tools` and `--allowedTools`; no
   other tool is added.
4. The routing entry for the task kind is passed in the task prompt as a
   one-line instruction naming the Primary (and Helper).
5. Attempt/run/audit records gain a path-free `skill_evidence` field
   (`bundle-id`, allowed skill names) beside `box_evidence` (issue #51).

With `off`, behaviour is exactly today's.

### 4. Activation and rollback

Changing `active_bundle` is an explicit operator action, recorded like a
release activation (ADR 0028). Rollback re-points to a previous bundle. Old
bundles are kept until preserve-first cleanup (ADR 0013) removes them.

## Never included

Hooks, plugins (superpowers, claude-mem, task-observer), MCP servers,
`settings.json`, memory databases, global `AGENTS.md`/`CLAUDE.md`, and any
credential. Project rules reach runs through the project's own `AGENTS.md`.

## Threats

| Threat | Mitigation |
|---|---|
| Malicious or changed upstream skill (prompt injection, supply chain) | Pinned commit per source; bundle diff reviewed before activation; content hash verified at every run |
| Run modifies a skill for later runs | Read-only bind; immutable `0444` files; new run re-verifies hashes |
| Time-of-check/time-of-use swap of bundle files | Bundle directory owned by the service user, not writable by runs; verification and bind use descriptors without following symlinks, as `agent_home.py` does |
| Cross-project data leakage | Sanitized sources only; per-project narrowing |
| Skill tells the agent to reach the network, devices or create worktrees | Excluded by allowlist; box still enforces ADR 0029 regardless of skill text |
| Routing drift from global rules | Validator enforces Primary/Helper limits; routing table reviewed with each bundle |

## Alternatives considered

- **Read-only bind of `~/.agents/skills`:** rejected — symlinks into the
  operator home, mutable between runs, private project anchors.
- **Inline skill text into the task prompt:** no new mount; costs prompt
  tokens and loses progressive disclosure. Acceptable for a single short
  skill if this ADR is not accepted.
- **Commit skills into each project repository:** duplicates and drifts;
  contradicts keeping shared skills outside project repositories.

## Implementation outline (later change)

1. Bundle builder and manifest validator (stdlib), with tests for symlink
   escape, hash mismatch, executable stripping.
2. `config/skills.json` schema and validator, including routing limits.
3. `agent_home.py`/`agent_box.py`: read-only skill binds; tests that the run
   cannot write the bundle and sees only allowed skills.
4. Claude adapter `Skill` tool gated on the setting; Codex skill path.
5. `skill_evidence` in run records; host preflight check
   (`pilot_operations.py`) for `required`.
6. One live boxed run (pattern of issue #47) before status moves to Accepted.
