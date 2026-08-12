# ADR 0013: Preserve-first retention and safe workspace cleanup

## Context

Virtuoso intentionally preserved task/retry/rework worktrees, rejected and
failed work, integration worktrees, and task branches through execution, review,
and publish development. That avoided data loss but allowed local artifacts to
accumulate. Cleanup is destructive Git/filesystem work and cannot be inferred
from task success, review rejection, or publish completion.

## Decision

Add a separate retention and cleanup boundary:

```text
preserve → inspect → candidate → durable plan → authorize → revalidate → remove
```

Retention policy determines possible candidacy. `CleanupService` creates
immutable project-local plans, requires capability authorization, revalidates
all pending actions, and delegates exact removal to typed VCS ports. Only task
and integration worktree removal is implemented. Durable records and task
branches survive physical removal.

## Why preserve-first

Unknown, dirty, active, corrupt, missing, too-young, or policy-disabled artifacts
may contain the only inspectable evidence of work or failure. Preservation is
recoverable; mistaken deletion is not. Therefore uncertainty always produces a
visible not-eligible reason.

## Why no automatic scheduler

Age and terminal state do not prove operator intent. A scheduler would turn a
configuration mistake, clock issue, or incomplete recovery into unattended data
loss. Retention only generates candidates; no startup hook, timer, background
garbage collector, or post-publish path performs cleanup.

## Why plan before execute

The plan gives the operator a durable dry run containing exact actions,
warnings, expected state, and estimated reclaim. Its action set is immutable.
Execution compares every pending action with current metadata and Git state,
failing the plan before new deletion on any mismatch. Creation and authorization
are distinct durable facts.

## Why branch preserved by default

Task branches are inexpensive provenance anchors and may contain reviewed
snapshots or operator commits. Worktree removal does not require branch deletion.
This release never generates a branch-delete action; a reserved higher-risk
capability prevents later deletion from being folded into normal cleanup.

## Why dirty means block

Edits after execution or planning can be operator work. Virtuoso cannot know
whether they should be committed or discarded. Exact `git status` cleanliness
is required immediately before non-force worktree removal. No stash, reset,
clean, commit, conflict resolution, or force option is attempted.

## Why durable records survive physical cleanup

Workspace, validation, snapshot, review, publish, merge, branch-name, and cleanup
records provide audit and provenance after disk reclamation. Metadata is marked
`removed` with plan ID and timestamp rather than deleted. Missing physical paths
are controlled only when that durable cleanup marker exists.

## Crash windows

A crash can occur after Git removes a worktree but before action metadata is
updated. Restart reconciliation is read-only: it may complete the exact pending
action only when the planned path is absent and the repository no longer
registers it. It never starts the next removal. Ambiguous paths or registrations
remain authorized/preserved for operator inspection. Multi-action execution
stops on the first uncertain failure and does not pretend prior deletions can be
rolled back.

## Authorization

`cleanup.read`, `cleanup.plan`, and `cleanup.execute` separate inspection,
planning, and destructive authority. `cleanup.delete_branch` is reserved.
Service-level enforcement prevents gateway bypass, and agent principals cannot
plan or execute cleanup. Plans store creator and authorizer principal IDs;
terminal events carry bounded counts, result, reason, and reclaim totals rather
than raw paths or file lists.

## Rejected alternatives

- Delete immediately after publish/reject: removes operator inspection and
  conflates lifecycle outcome with destructive permission.
- Scheduled age-based collection: unattended deletion under uncertainty.
- Blind `git worktree prune`: no exact Virtuoso ownership proof.
- Filesystem recursive delete: bypasses Git worktree metadata and path safety.
- Forced worktree or branch deletion: can discard uncommitted/user commits.
- Delete task branches with worktrees: unnecessary provenance loss.
- Delete durable metadata: destroys audit and traceability.
- Continue after an uncertain action failure: compounds partial destructive
  state.

## Consequences

Cleanup is explicit, dry-runnable, project-scoped, freshness-checked, auditable,
idempotent, and conservatively recoverable. The shipped config deletes nothing,
so disk use remains until an operator enables categories and executes a plan.
Size estimates are bounded approximations. Branch cleanup, automatic scheduling,
retention enforcement, and filesystem compaction remain future decisions.
