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
- Only the routed Primary/Helper directories are bound (`--ro-bind`) at
  `.claude/skills/<name>` (Claude) or `.codex/skills/<name>` and
  `.agents/skills/<name>` (Codex) inside the run home. `agy` has no skill
  path and is refused when a route selects skills.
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
