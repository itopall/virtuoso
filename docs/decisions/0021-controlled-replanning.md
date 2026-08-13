# ADR 0021: Controlled Re-planning

## Context

Virtuoso had immutable approved DAG records, review-gated dependency execution,
plan integration, validation, and operator publish. It lacked an explicit model
for evolving a blocked, partially settled, completed, or already published plan
without treating a new planner answer as mutation authority.

## Decision

Introduce typed append-preserving re-plan requests, lineage-based deterministic
comparisons, accepted-work migration decisions, and separately approved and
activated transitions. Reuse existing `plan.generate`, `plan.decide`, and
`plan.execute` capabilities. Keep planner output advisory and keep publish a
later version-bound operator action.

## Why immutable versions

v1 records what was approved and executed under its original graph. Rewriting it
would corrupt review, task, snapshot, integration, audit, and publish provenance.
Approval therefore creates v2 with a parent reference; only activation changes
which execution may release new work.

## Why no automatic replan

A blocked node, changed requirement, or confidence score is evidence only.
Planning starts only from a durable operator request with a bounded reason and
exact source fingerprint. Reconciliation never calls the planner.

## Plan comparison

Comparison normalizes the authoritative node fields and separately diffs node
lineages, edges, required/preferred capabilities, and requested agents. Derived
runtime state is excluded. Impact is deterministic advisory display and has no
decision authority.

## Node lineage

The exact source node key preserves its node and lineage identity. A new key
gets a new identity; an absent old lineage is removed. Fuzzy, semantic, and LLM
matching are rejected because they cannot provide replayable identity.

## Accepted work reuse

Accepted work is reusable only through its exact task, human review, workspace,
snapshot commit, base revision, and source-version provenance. Reuse creates a
new version link to that evidence and never rewrites or re-executes the old task.

## Dependency-aware reuse

The node definition and dependency lineage set must be unchanged, every
dependency must itself reuse the expected accepted snapshot, no later rework or
rejection may exist, and all provenance must be readable. Failure produces a
persisted rerun decision and a new task.

## Running/review-pending activation block

Proposal, comparison, and approval may occur while v1 work is running. v2
activation fails closed until running/retry/cancel-requested work and successful
but human-review-pending work settle. Virtuoso never force-kills the source task.

## Supersession

Approval alone does not supersede v1. Successful activation marks v1 execution
superseded, preserves all history, and blocks its unstarted tasks with a textual
`plan_superseded` reason. Published history is never rewritten.

## Scheduler version scope

Scheduler reconciliation materializes and releases only active/blocked current
executions. Superseded and merely approved versions cannot emit new runnable
work. Reused accepted links satisfy dependencies from exact provenance.

## Publish invalidation

All integration and publish operations re-check the bound plan version.
Activation marks non-published predecessor integrations/proposals superseded;
stale operations are denied. Existing published records and merge provenance
remain valid immutable history.

## Crash recovery

Transition task IDs are deterministic from version and node identity. Task
creation and link creation are independently idempotent, exact existing records
are reconciled, and collisions or changed reuse provenance fail closed. Retrying
activation after a partial materialization does not duplicate work.

## Authorization

`plan.decide` creates the explicit request and approves the final comparison;
`plan.generate` invokes only an advisory planner; `plan.execute` activates.
Agent principals remain hard-denied plan decisions and activation as well as
human review and publish. High-impact accepted-node changes require an explicit
operator acknowledgement.

## Rejected alternatives

- Mutable “current plan” documents.
- Automatic re-planning or confidence-based approval.
- LLM/fuzzy node matching.
- Blind accepted-snapshot reuse after dependency changes.
- Approval that immediately supersedes or activates.
- Force-cancelling running work.
- Automatic conflict resolution, review, integration, or publish.
- Planner/reviewer voting, recursive planner loops, and learned policy.
- Database, broker, remote worker, or distributed scheduler expansion.

## Consequences

Plan evolution becomes inspectable, deterministic, reuse-safe, and recoverable
while adding durable metadata and explicit operator steps. Operators must settle
active/review-pending work and consciously acknowledge accepted-work impact.
The local filesystem model remains sufficient and existing plan/task/publish
records stay readable without migration or rewrite.
