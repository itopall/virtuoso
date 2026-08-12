# ADR 0010: Review, validation, and explicit snapshot commits

## Context

Worktree isolation made each successful task attempt a preserved branch and
workspace, but process exit code zero still said only that the agent process
completed. It did not prove the source passed technical checks, identify an
immutable changeset, or record human acceptance. Treating `TaskStatus.SUCCEEDED`
as approval would collapse execution, quality, and publication into one unsafe
state.

## Decision

Keep task execution status unchanged and add workspace-generation-specific
durable validation and review histories. A successful worktree execution runs a
config-driven validation profile, records a content fingerprint, and creates a
pending operator review. Validation failure does not rewrite task success.

Review decisions are `accepted`, `rework_requested`, or `rejected`. Acceptance
requires passed validation, a matching current fingerprint, and an explicit
snapshot commit on the task branch. Rework queues a new outer task attempt and
clean workspace while preserving history. Reject preserves state and does not
requeue.

Terminal review decisions use stable event IDs and the existing project outbox;
reconciliation can reconstruct a missing outbox record from the terminal review.

## Why separate execution, validation, and review

They answer different questions:

- execution: did the agent process complete its attempt?
- validation: did configured technical checks pass on this exact source state?
- review: does an operator accept, reject, or request rework of that changeset?

Independent durable records retain the truthful combinations: succeeded task
with failed validation, passed validation with rejected review, or accepted
snapshot not yet merged.

## Why operator review is default

Operator review is deterministic, requires no vendor/API call, and fits the
local-first safety model. A vendor-neutral `Reviewer` boundary and review context
exist for future work, but automatic agent review is not enabled or implemented.

## Why snapshot commit is explicit

The snapshot names the exact task-branch changeset under review and gives it a
stable Git hash. Automatic commit at process success would capture changes before
validation or operator intent. Explicit snapshot after fresh validation makes
the boundary visible and idempotent.

Repository-configured author/committer identity is used. Missing identity fails
without fabricating a user. The commit message uses internal task/attempt IDs;
user text cannot inject commit message lines.

## Why no automatic merge

Validation and acceptance do not establish merge conflict policy, target branch,
remote policy, or integration test behavior. Snapshot changes only the task
branch. Canonical/main `HEAD` is invariant. Merge remains a separate architecture
decision and operator action outside this phase.

## Validation freshness

The validator stores a deterministic hash of sorted tracked/untracked paths and
their current bytes, file modes, deletion markers, or symlink targets. Snapshot and accept
recompute it. A mismatch yields `validation_stale`, leaves review pending, and
does not snapshot or accept. This prevents accepting edits made after checks.

The default validation profile is empty rather than assuming Python, Node, or a
specific repository layout. Project operators explicitly configure argv checks.
Required failures block acceptance; optional failures remain warnings.

## Rework semantics

Rework is not retry. It records an immutable review decision and reason, updates
`rework_count`/feedback, and queues a new attempt. Worktree policy then creates a
new clean generation. The previous workspace, branch, validation, snapshot, and
review stay available. Agents receive canonical review-history location in the
prompt; original task Markdown is not modified.

## Review history

Each workspace generation gets new UUID validation and review records under the
task directory. Terminal records are not overwritten. Workspace state stores
only links and snapshot summary. Old records without these directories remain
valid and mean “not reviewed.” Corruption is quarantined for visibility without
auto repair.

## Rejected alternatives

- Add accepted/rejected task statuses: conflates execution with review.
- Accept on process exit zero: no technical or human boundary.
- Hard-code a test command: assumes repository language/tooling.
- Run validation in canonical checkout: violates workspace isolation.
- Allow accept without snapshot: leaves the reviewed changeset ambiguous.
- Allow accept with stale validation: approves untested bytes.
- Automatically snapshot after execution: commits without operator intent.
- Reuse the same workspace for rework: compounds uncertain edits and loses clean
  generation history.
- Automatically merge/rebase: requires a separate integration/conflict policy.
- Invoke an AI reviewer by default: adds vendor availability and nondeterminism.

## Consequences

- Worktree-mode success now creates additive validation/review state; task status
  remains backward-compatible.
- Acceptance is stronger and deterministic but requires Git commit identity and
  explicit snapshot.
- Validation profiles are local JSON argv contracts and can be empty.
- Diff inspection is read-only, bounded, escaped in Web, and does not expose raw
  untracked binary bytes.
- Review decisions survive delivery crashes through outbox reconstruction and
  event-ID audit deduplication.
- Workspaces/branches continue to accumulate because cleanup and merge remain
  deliberately absent.
