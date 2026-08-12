# ADR 0009: Git worktree isolation and bounded parallel execution

## Context

Virtuoso already has durable tasks/runs, an independent leased supervisor,
recovery, deterministic finalization, and a reconciled event outbox. Agent
execution was still serialized by a project lock and used the canonical project
directory as CWD. Two same-project tasks therefore could not run concurrently,
and an agent could mutate the operator's canonical working tree directly.

The reliability requirement is isolation and preservation, not automatic review
or integration. Existing shared-mode projects and entrypoints must remain usable.

## Decision

Add the VCS-neutral `TaskWorkspaceManager` boundary and a filesystem-persisted
`WorkspaceState`. `GitWorktreeManager` creates one linked Git worktree and one
branch per outer task attempt. `CoordinationService` claims the task before
workspace creation and passes only the validated workspace path as agent CWD.

The feature is controlled by `VIRTUOSO_WORKSPACE_MODE=shared|worktree`.
`shared` remains the compatibility default for this first release. Worktree mode
has no automatic fallback: unsafe or unavailable isolation blocks the task.

The supervisor uses a bounded thread pool controlled by
`VIRTUOSO_MAX_PARALLEL_TASKS`, default `1`. Same-project candidates may overlap
only in worktree mode. Durable filesystem claim/state remains authoritative.

## Why Git worktree

Git worktrees provide separate filesystem roots and branches while sharing the
existing object database. They require no new dependency, database, daemon, or
copy protocol and preserve normal Git inspection tools. A core abstraction keeps
Git commands out of orchestration and leaves room for another workspace backend.

## Why canonical repository remains untouched

The canonical checkout is the source-of-truth repository and operator workspace.
Agent CWD is always the task worktree in worktree mode. Task completion neither
commits nor merges. Tests verify that concurrent agents can create different
changes while the canonical working tree stays byte-for-byte unchanged.

Before worktree creation, staged, unstaged, and untracked paths outside `.ai`
must be clean. Otherwise creation fails with `workspace_dirty_repository`.
Uncommitted changes are not guessed, copied, stashed, reset, or discarded.

## Workspace location

Worktrees live under:

```text
<projects-root>/.virtuoso/worktrees/<project>/<task-id>/attempt-<n>-<suffix>
```

This runtime root is ignored by Git and separate from project-local `.ai`
coordination state. Stored repository/worktree paths are projects-root-relative.
Realpath containment, task/workspace ID validation, expected Git common
directory, worktree root, and expected branch are checked before execution.

Tracked `.ai` paths are excluded with per-worktree sparse checkout. Agents read
the canonical task and coordination paths supplied in their prompt; a second
independent `.ai` source of truth is not checked out in the execution workspace.

## Branch model

Branches use only internal identifiers:

```text
virtuoso/task/<task-id-prefix>/attempt-<attempt>-<workspace-id-suffix>
```

User task titles never enter branch or path names. `HEAD` is resolved and stored
as `base_revision` before `git worktree add -b`. Branches are not automatically
deleted.

## Parallel execution

Atomic task claiming prevents duplicate execution. Workspace-mode supervisor
workers execute `claim -> workspace -> orchestrator -> finalize -> outbox`.
The global supervisor lease selects one active local supervisor but does not
serialize that supervisor's bounded workers.

Worktree/branch creation and sparse setup share Git common metadata, so those
short operations are protected by `<git-common-dir>/virtuoso-worktrees.lock`.
Normal agent file editing holds no repository-global lock. Shared mode continues
to serialize same-project execution under the existing project lock.

## Retry workspace policy

Each supervisor/manual retry gets a new clean workspace generation and unique
branch/path. Prior workspaces and attempts are preserved. Reusing uncertain dirty
state could duplicate or compound source edits; preservation plus a clean retry
is safer.

## Fallback workspace policy

Orchestrator fallback inside one outer task attempt reuses that attempt's
workspace. This lets the fallback agent inspect or continue the first agent's
changes. The tradeoff is that fallback is not clean-room isolation; this is
explicitly different from supervisor-level retry.

## Preserve-first cleanup

Succeeded, failed, blocked, and cancelled workspaces are finalized for diff/stat
visibility and retained. Supervisor crash/takeover validates linked workspace
metadata but never deletes or recreates missing/invalid workspaces. There is no
automatic prune, worktree removal, branch deletion, or reset.

## Why no automatic merge

Execution success means the agent process completed the task contract. It does
not prove the changes are correct, reviewed, conflict-free, or suitable for the
canonical branch. This phase intentionally ends at isolated, preserved,
reviewable changes.

## Rejected alternatives

- Keep the project lock: safe but prevents required same-project parallelism.
- Copy the repository directory: duplicates Git data and loses native branch and
  common-directory semantics.
- Run on canonical and rely on agents not to conflict: no enforceable isolation.
- Automatically stash/copy dirty changes: guesses operator intent and risks loss.
- Silently fall back to shared mode: violates the requested safety boundary.
- Reuse one workspace across retries: compounds uncertain prior edits.
- Create a new workspace for same-attempt fallback: hides edits the fallback may
  need to inspect and changes existing fallback semantics.
- Auto-commit or merge: combines execution with an unimplemented review policy.
- Auto-clean/prune: can delete valuable or partially recovered source changes.

## Consequences

- Worktree mode requires Git, a usable committed `HEAD`, a clean canonical code
  tree, and sparse-checkout support.
- Every outer attempt consumes a local worktree and branch until an operator
  performs future explicit cleanup.
- Git common metadata operations are briefly serialized; agent editing is not.
- Task/run/outbox records carry additive optional workspace metadata and remain
  backward-compatible with existing v0/v1 data.
- Web, Telegram, task details, and supervisor health expose workspace/parallel
  state without adding mutation or merge controls.
- Review, validation gates, commit policy, cleanup, and merge remain future work.
