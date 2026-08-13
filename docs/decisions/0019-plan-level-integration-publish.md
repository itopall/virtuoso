# ADR 0019: Plan-level integration and publish

## Context

ADR 0018 introduced human-approved DAG execution with accepted dependency
snapshots composed only for downstream workspaces. A completed plan still has
multiple node snapshots, and downstream snapshots contain composed-base history.
Publishing nodes independently cannot prove one coherent final DAG state, while
naively replaying every snapshot history duplicates dependency changes.

## Decision

Add immutable plan integration and plan publish records, a provenance-aware node
delta composition algorithm, isolated plan integration validation, explicit plan
publish proposal/preflight/authorization, two-parent local merge, graph-based
crash recovery, preserve-first retention categories, safe cancellation, and
operator-visible corruption. Task-level publishing remains unchanged.

## Why plan-level publish

A DAG is accepted as a set of related snapshots, not independent changes that
may safely land in arbitrary order. Plan integration creates one exact combined
changeset and validates it as a whole before target mutation. Plan completion
alone therefore never creates a proposal or merge.

## Why node publish is insufficient for a DAG

Downstream snapshots can include accepted upstream state in a synthetic base.
Publishing each full snapshot could replay upstream changes or require target
ordering assumptions. It would also expose intermediate target states not
approved as the final plan. One plan integration commit gives the publish
boundary a single immutable source.

## Accepted snapshot set

Integration freezes node, task, workspace, accepted human review, exact snapshot
commit, and exact snapshot parent/base for every approved node. The set is
ordered topologically with stable node-ID ties. Link corruption, pending/rework/
rejected review, missing snapshot, non-success task, conflict, non-completed
plan, or superseded version fails before composition.

## Composition

An isolated detached worktree begins at the validated target HEAD. Each node's
snapshot commit must have exactly its recorded base revision as parent. Git
applies only that commit delta without committing; it does not traverse or replay
composed-base ancestry. After every delta is applied, one synthetic plan
integration commit is created with target HEAD as its sole parent. Conflicts are
preserved and never resolved automatically.

## Validation

The existing validation pipeline runs against the committed composed workspace
with `purpose=plan_integration`. A committed-head/cleanliness fingerprint detects
unexpected mutation. Required failure or fingerprint change blocks publish.
Projects may choose a named existing profile using strict local schema-v1
configuration; no new subprocess mechanism exists.

## Freshness

Integration, proposal, preflight, authorization/merge all retain or re-read the
target HEAD. The actual merge performs the final check under the existing
repository-scoped lock. Stale target is terminal for that publish attempt; there
is no automatic rebase, recomposition, or retry.

## Authorization

Plan propose, preflight, and execute have distinct project-scoped capabilities.
Agent principals are hard-denied them. A validated integration and ready
preflight are technical evidence only; explicit operator Publish persists the
authorization principal before mutation.

## Merge strategy

The existing deterministic no-fast-forward publish machinery creates a merge
commit whose first parent is target-before and second parent is the synthetic
plan integration commit. This preserves provenance, supports exact graph proof,
and keeps rollback/revert references visible. No force update is used.

## Crash windows

Before merge, restart performs no automatic target mutation. After merge commit
but before ref advancement, a repeated explicit Publish can prove the exact
parents and safely advance a still-fresh target. After target advancement but
before record finalization, reconciliation proves target, message identity, and
exact parents before marking published. Ambiguity becomes failure/issue, never a
second merge.

## Retention

Composed task bases and plan integration/publish worktrees use new conservative
retention categories. Shipped policy preserves all of them. Only terminal,
clean, exactly owned, provenance-backed worktrees can become candidates under a
future operator-enabled rule, and removal still requires a dry-run cleanup plan
and explicit authorization.

## No remote push

Publish advances only a validated local branch. It never contacts origin,
pushes, force-pushes, or creates a pull request. Remote delivery is a separate
future authorization and transport boundary.

## Rejected alternatives

- Automatic publish on plan completion: bypasses integration evidence and operator authority.
- Publish every node independently: exposes partial target states and duplicate ancestry.
- Replay full snapshot histories: duplicates composed dependencies.
- Squash without node provenance: weakens traceability and crash proof.
- Base integration on a stale recorded branch without rechecks: permits lost updates.
- Automatically rebase/recompose on target advance: changes approved source semantics.
- Resolve text conflicts automatically: converts uncertainty into unaudited code.
- Push remote after local merge: exceeds the local authorization boundary.

## Consequences

Completed DAGs can now become one validated, traceable, idempotently published
local merge while preserving all prior task boundaries. The system retains more
integration worktrees and commits, and plan publication requires several
explicit operator actions. Per-node delta composition assumes snapshot commits
retain their recorded single parent; malformed provenance fails closed. Remote
push, plan-level revert, automatic rebase, automatic cleanup, and distributed
publishing remain outside this decision.
