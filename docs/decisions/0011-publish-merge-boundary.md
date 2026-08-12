# ADR 0011: Publish and merge boundary

## Context

Virtuoso can execute a task in an isolated worktree, validate it, create an
immutable snapshot commit, and record an operator review. An accepted snapshot
was previously labelled publish-ready, but there was no safe mechanism to apply
it to a canonical target branch. The target can advance after task validation,
the canonical checkout can contain user work, and a merge can conflict or make
the combined repository fail tests.

## Decision

Introduce a separate durable `PublishService` and a typed `PublishVCS` port. The
flow is explicit proposal, isolated preflight, integration validation, operator
authorization, and local merge. Review acceptance never invokes this flow.

Each proposal is an immutable source/target contract stored under its task. The
source is the accepted review's exact snapshot commit. The target defaults to
the canonical attached branch and is restricted by an exact allowlist. State is
`proposed`, `checking`, `ready`, `authorized`, and `published`, plus compact
visible blocked/terminal states.

## Why separate review and publish

Review answers whether a snapshot is accepted. Publish additionally answers
whether that snapshot can be combined with a particular current target and
whether an operator permits mutation of shared repository state. Keeping the
facts separate makes capability and audit boundaries explicit.

## Why explicit operator authorization

`ready` proves technical preconditions, not permission. Only an explicit
operator action persists `authorized` and can enter the Git mutation path.
Reviewer and coding-agent identities have no publish authorization
implementation. A crash before merge therefore leaves an inspectable authorized
record and does not trigger automatic work after restart.

## Why isolated integration workspace

Conflict probing in the canonical checkout risks user files and index state.
Each preflight instead creates a detached worktree at the observed target head,
then merges the exact snapshot with `--no-commit --no-ff`. Task and integration
workspaces are distinct. Worktrees are preserved for operator inspection because
cleanup under uncertainty is riskier than bounded local retention.

## Why integration validation

Passing task-worktree validation does not prove the result against a later
target. The existing validation profile and process runner execute again in the
merged integration worktree. The validation history is append-only and linked
to the publish. A fingerprint also verifies that validation did not unexpectedly
alter the proposed merge result.

## Why target-head freshness

Preflight records the exact target head. Publication holds a repository-scoped
common worktree/publish lock and compares the local target ref to that value
before mutation. A mismatch
fails as `publish_target_stale`; no automatic rebase or preflight retry occurs.
This also serializes two proposals prepared from the same head safely.

## Merge strategy

Always create an explicit two-parent merge commit, including fast-forwardable
snapshots. Parent one is the preflight target and parent two is the accepted
snapshot. This retains provenance and provides a stable commit for a future
operator-driven revert.

The commit is created in the validated integration worktree. A checked-out clean
canonical target advances to that exact commit with `--ff-only`, which updates
its index and files consistently. A non-checked-out target advances through a
compare-and-swap ref update. Directly changing the ref behind a checked-out
worktree was rejected as unsafe.

## Conflict policy

Conflicts are recorded as bounded file names and the integration worktree is
preserved. Virtuoso does not store full conflict bodies, mutate the canonical
target, or attempt resolution. Resolution returns to task rework, validation,
review, snapshot, and a new publish proposal.

## Crash windows

The record becomes authorized before merge. A crash before merge never causes an
automatic retry. A crash after the target moves but before record finalization is
reconciled only when Git proves all of: integration `HEAD` is the expected
Virtuoso publish commit, exact parent order matches target-before and snapshot,
and target currently equals that commit. Ambiguity is a visible issue/failure;
it is never guessed. Repeated publish calls run reconciliation before merging.

## Why no automatic resolution

Resolution changes the reviewed changeset and can introduce behavior that was
neither task-validated nor accepted. It therefore requires the normal rework and
review chain.

## Why no remote push

Local integration and remote publication have different authorization,
credential, branch-protection, and hosted-review concerns. This decision adds no
push, force push, GitHub PR, or remote-ref mutation.

## Rejected alternatives

- Merge immediately after review acceptance: removes operator authorization and
  makes target timing implicit.
- Test-merge in the canonical checkout: risks user index and working files.
- Publish the current task worktree: permits changes after accepted snapshot.
- Squash or fast-forward-only publication: loses the consistent two-parent
  provenance contract.
- Update a checked-out branch ref directly: leaves its ref, index, and files
  inconsistent.
- Auto-rebase, retry, or resolve on stale/conflicted targets: changes the reviewed
  artifact without a new validation and authorization chain.

## Consequences

Publication is local, explicit, conflict-aware, target-fresh, integration-tested,
auditable, and idempotent. It consumes disk because integration worktrees are
preserved. A dirty canonical checkout or advancing target requires operator
intervention and a new preflight. Automatic cleanup, remote push, rollback, and
revert endpoints remain future work.
