# Security model

## Scope and trust boundaries

Virtuoso's evidenced boundary is one trusted host with trusted human operators,
controlled repositories and local filesystem state. Web/Telegram/CLI inputs,
agent/provider output, repository contents and artifact text are untrusted data.
The host account, local configuration and operator identities are trusted. This
is not a multi-tenant sandbox or a containment boundary against a hostile host
user.

```text
untrusted input/provider output
        -> strict schema, size, path/ref and redaction checks
        -> typed application service
        -> authorization AND project policy AND invariant AND domain state
        -> explicit human action where required
        -> bounded local/provider side effect + durable evidence
```

## Principals and authority

Principals are server-resolved and typed as operator, service, agent or system.
Capabilities and project scopes come from the authorization policy. Agents have
hard denials for review decisions, publish, cleanup execution, artifact trust,
delegation approval/continuation, replay/support export, remote mutations and
policy mutation even if a role is misconfigured.

Project policy is a second, narrowing decision. A profile is neither a role nor
approval. System feature gates and hard invariants are upper bounds. Domain
services remain authoritative for state, freshness, identity and provenance.

## Human authority

Humans explicitly decide plan approval/activation, review acceptance/rework/
rejection, artifact acceptance/handoff, delegation approval/continuation,
publish, remote push, PR creation, policy activation and destructive cleanup.
There is no confidence threshold or automatic conversion from AI output.

## Git and filesystem safety

- Project names, asset names, internal IDs, paths and refs are validated and
  resolved under configured roots. Symlink/common-directory checks protect
  worktree and repository boundaries.
- User/provider-controlled commands are never passed through `shell=True`.
  `ProcessRunner` uses argv arrays, explicit CWD, timeouts and output bounds.
- Remote push uses an exact commit to a dedicated branch, without force, delete
  or target-branch refspec. Virtuoso has no remote merge operation.
- Local publish checks clean/stable target state and exact provenance before an
  atomic ref advance or fast-forward under repository locking.

## Agent containment (Agent Box)

> [!WARNING]
> **VIRTUOSO_AGENT_BOX=off → ajan dosya sistemi ve ağ izolasyonu yok**

When containment is enabled (`VIRTUOSO_AGENT_BOX=required`), agents, validation checks,
plugin scripts, and advisory CLIs execute inside a lightweight unprivileged `bubblewrap`
(`bwrap`) container with `slirp4netns` user-mode networking.

Key containment invariants:
- **Agent cannot view other projects, daemon state, or host home**: The container view
  is strictly restricted to the assigned workspace and an ephemeral per-execution run home.
  The host `$HOME` (including `.ssh` keys and daemon tokens), `/run/virtuoso`, other project
  directories under the projects root, and daemon internal state are completely hidden and
  unreadable (`DENIED:OSError`).
  *(Tests: `test_agent_box_runs.py::RealBoxedAgentTests.test_the_agent_sees_only_its_workspace_and_run_home`,
  `test_agent_box.py::RealBoxTests.test_only_the_workspace_and_home_are_visible`)*
- **Virtuoso git never executes repository hooks or drivers**: Git commands executed by
  Virtuoso enforce `GIT_CONFIG_NOSYSTEM=1` and `GIT_CONFIG_GLOBAL=/dev/null`. Inside the
  box, agents can stage in the task worktree, but repository configuration, hooks, and refs
  are read-only; snapshotting always re-hashes staged files with clean Git commands without
  triggering repo hooks or custom smudge/clean filters.
  *(Tests: `test_git_hardening.py::GitHardeningTests.test_git_invocation_ignores_user_and_system_config`,
  `test_agent_box_git.py::RealGitInTheBoxTests.test_the_agent_stages_but_moves_no_ref_and_leaves_no_object`,
  `test_agent_box_git.py::RealGitInTheBoxTests.test_virtuoso_snapshot_rehashes_what_the_agent_staged`)*
- **If the box cannot be built, the agent does not run (fail-closed, no fallback)**:
  When `VIRTUOSO_AGENT_BOX=required`, any failure to construct the container (e.g. missing
  `bwrap`, disabled unprivileged user namespaces, or failing `slirp4netns` network attachment)
  immediately aborts the execution with `agent_box_unavailable`. Execution never falls back
  to running unboxed.
  *(Tests: `test_agent_box_runs.py::BoxedSpawnUnitTests.test_required_but_unavailable_starts_nothing_and_cleans_up`,
  `test_agent_box_tools.py::BoxedRunnerUnitTests.test_required_but_unavailable_runs_nothing`,
  `test_agent_network.py::StartBoxedTests.test_a_network_that_cannot_attach_kills_the_box_before_the_command`)*

## Secrets and redaction

Tokens/passwords remain configuration inputs and are not intended durable data.
Replay and support projections recursively remove secret-named fields and
redact assignments, bearer tokens, URL userinfo and common GitHub token forms.
Remote URLs are stored only in redacted form. Provider failures are normalized
before persistence. Operators must still avoid placing novel secret formats in
task/artifact/free-text fields; pattern redaction is defense in depth, not a
secret manager.

## Prompt injection and artifact trust

Repository/task/artifact text may contain adversarial instructions. It is
bounded context, not authority. Agent/analyzer/reviewer/planner outputs use
closed schemas. Advisory output cannot mutate human decisions. Artifacts remain
draft/untrusted until authorized acceptance and exact handoff.

## Recovery security

Recovery is forward-only, exact-ID based and idempotent. Ambiguity is
quarantined. Remote push/PR reconciliation observes and binds exact state rather
than repeating the side effect. Read-only inspection never repairs. Operator
retry is capability-gated and does not edit source records.

## Data classification

| Class | Examples | Handling |
|---|---|---|
| Source code | canonical repository, worktrees | Back up canonical repo; exclude from support bundle |
| Operator metadata | goals, policies, decisions, reasons | Authoritative `.ai`; access controlled; backed up |
| AI outputs | planner/advisory output, task results | Untrusted, bounded, durable where part of provenance |
| Artifacts | typed artifact manifests and handoffs | Untrusted until accepted; size/schema bounded |
| Audit/recovery | JSONL, outbox, journal, issues | Append/preserve; sanitize exports; back up |
| Remote identifiers | repository identity, branch, PR number/URL | Validated/redacted; no credentials |
| Secrets-not-stored | tokens, passwords, private keys | Environment/config only; never intentionally persisted |

## Threat model

| Threat | Boundary | Mitigation | Residual risk |
|---|---|---|---|
| Malicious task text | Gateway/agent prompt | Size bounds, text-as-data, isolated worktree, no authority from output | Agent may still produce harmful code requiring validation/review |
| Malicious artifact | Artifact service/handoff | Closed schema, bounds, untrusted status, explicit acceptance | Human may accept misleading content |
| Agent overreach | Authorization/application services, Agent Box | Hard agent denials plus service checks; bubblewrap container and slirp4netns network isolation when VIRTUOSO_AGENT_BOX=required | Unboxed execution when VIRTUOSO_AGENT_BOX=off (warning issued); residual user-namespace risks |
| Reviewer self-approval | Reviewer/human review | Implementer exclusion; agent cannot decide | Misidentified external operator configuration |
| Path traversal/symlink escape | Project/store/VCS | basename/internal IDs, resolve/containment, Git common-dir validation | Host filesystem compromise outside model |
| Git ref injection | VCS/remote providers | strict branch/commit/remote validation; argv arrays | Git implementation vulnerabilities |
| Secret leakage | Logs/replay/support/provider errors | normalized errors, recursive redaction, bounded summaries | Unknown secret formats in free text |
| Remote collision | Remote preflight/push | dedicated branch, expected heads, exact commit, no force | Provider race after preflight becomes uncertainty/failure |
| Provider compromise | Provider port | advisory/no merge authority, normalized evidence, system gates | Authorized PR/push endpoint can still misbehave |
| Filesystem corruption | Store readers | atomic writes, strict readers where available, scan isolation/quarantine | No transactional database or automatic repair |
| Stale policy | Attempts/plans | frozen fingerprints, stale warning, explicit activation | Operator may intentionally continue old approved work |

## Known limitations

Local role configuration and some legacy embedding methods assume trusted
in-process callers. Filesystem records are not cryptographically signed. Pattern
redaction cannot prove removal of every possible secret. Windows is not claimed
as a tested production platform; POSIX process signals and Git behavior are part
of the current Linux evidence.
