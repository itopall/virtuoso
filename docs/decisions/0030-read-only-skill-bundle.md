# ADR 0030: Read-only, version-pinned skill bundle for agent runs

Status: Proposed — implemented behind `VIRTUOSO_AGENT_SKILL_BUNDLE=off`
(default) in `virtuoso/skill_bundle.py`; verified with synthetic tests only
(`tests/test_skill_bundle.py`, including a real bubblewrap box without a
network). It moves to Accepted after one live boxed run (step 6 below).
Default behaviour is unchanged.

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
  replaced by its final result text, so no transcript is stored. Codex
  records `not_observable`. The observation is untrusted agent output and is
  never a decision input.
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

## Runtime compatibility (Phase 24D.2/24D.4 live runs, 24D.3/24D.5 fixes)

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
    (`skill_bundle_unavailable`, reason `enforcement_unverified`). Zero-skill
    and bundle-`off` Claude runs are unchanged. Lifting the gate needs a live
    run showing the deny rules hold (the 24D.4 L2 scenario) and a review of
    this ADR.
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

## Residual risks and open findings (Phase 24D)

| Id | Severity | State |
|---|---|---|
| O2 | Medium (residual) | A process with the service's own UID can change bundle files in place after verification: mode bits do not stop an owner, and binding the verified descriptor stops path swaps, not in-place writes. On this host the service and interactive agents share the operator UID. Remedy: a dedicated service user owning the store (operator read-only), or a per-run sealed copy outside agent view; both are deployment changes for a later ADR 0029/0030 revision. |
| O5 | Closed (live, 24D.5) | Codex, root under `/var/tmp`: read the delivered `SKILL.md` (exit 0, canary in its output and in the answer), `skill_use` observed via `codex-json`, no other skill read; the zero-skill run saw no skill. Runs under `/tmp` refuse. |
| E1 | Medium, contained | Claude built-in plugin skills are reachable (24D.4 live: `plugin-authoring` loaded). Contained by the gate: Claude skill runs are refused (`enforcement_unverified`); a violation that still occurs is rejected without fallback. Prevention by deny rules and plugin switch not yet verified live. |
| — | Low | With the bundle off, Codex still sees workspace `.agents/skills` and `.system` skills (unchanged default). |
| D2 | Low | Build-time race between `stat` and `open` of a source file; sources are operator-controlled. |
| D3 | Closed | Run-home skill roots are read-only tmpfs; the agent cannot add skills there. |
| D5 | Low | `DENIED_SKILLS` is a name list; the allowlist, content check, pinning and review are the controls. |
| D6 | Low (inherent) | Skill text is a prompt-injection surface and the box keeps internet through slirp (ADR 0029). |
| — | Low | The Claude settings keys and stream-json event shape come from the installed CLI's strings, not from a live run. |
| — | Low | Activation needs a service restart; nothing restarts the service automatically. |
- Evidence: `box_evidence.skill_bundle` (`status` delivered / none_selected /
  refused, bundle id, route, primary, helper, delivered names, whether the
  `Skill` tool was enabled). Whether the agent actually invoked a skill is
  not observable from `claude --print --output-format text`; the record is
  of delivery, not of use.
- Not yet: host preflight check in `pilot_operations.py`; activation journal
  for `active_bundle` changes (today: edit the config, restart the service).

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
