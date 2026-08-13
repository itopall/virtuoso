# ADR 0018: Advisory planner and human-approved task DAG

## Context

Virtuoso can execute, validate, snapshot, review, publish, authorize, retain,
route, resolve requirements, and produce advisory analysis. A large user goal
still has no controlled decomposition boundary. Allowing model output to create
or run tasks directly would collapse advice, authorization, and execution. Git
worktree isolation also means a downstream task cannot see an accepted upstream
snapshot merely because a logical dependency exists.

## Decision

Add a durable `Goal`, vendor-neutral `AdvisoryPlanner`, strict schema-v1
`PlanProposal`, separately recorded human plan decisions, immutable
`ApprovedPlanVersion`, idempotent node-task links, deterministic review-gated
DAG scheduling, and isolated accepted-snapshot composition for downstream task
workspaces. Approval and activation are separate service-enforced operator
actions. Plan completion never publishes.

## Why advisory planner

Task decomposition is fallible. The planner may propose nodes, explicit typed
requirements, agent request, and completion edges, but its confidence does not
make those choices authoritative. The proposal can be approved, edited through
the same strict parser, or rejected without creating any task.

## Why human approval

Human approval establishes the authoritative task scope and graph. It records a
project-scoped principal and reason while preserving original model output.
Activation remains separate so approval can be inspected without immediately
materializing or queueing work. Planner/service/agent identities cannot grant
themselves `plan.decide` or `plan.execute`.

## Why DAG

Completion-only directed edges are sufficient for the first dependency model.
Acyclicity supplies a deterministic readiness order and prevents permanent
scheduler loops. Self-edges, duplicate edges, missing nodes, cycles, unknown
capabilities/agents, and boundedness violations fail before approval.

## Why review acceptance gates dependencies

Execution success says only that an agent process completed; validation says
technical checks passed; snapshot names a changeset. Downstream work should rely
on a changeset only after a human accepts it. Rework therefore keeps dependents
waiting, a later accepted generation replaces the dependency input, and reject
or permanent failure blocks rather than silently skipping work.

## Why dependency snapshot composition

Accepted dependency commits live on isolated task branches and are not
necessarily on canonical main. A downstream worktree based only on canonical
HEAD would omit them. Virtuoso resolves all transitive accepted snapshots,
orders them topologically with a stable node-ID tie break, applies them in a new
isolated worktree, and records one synthetic composed-base commit. Downstream
diff and snapshot then cover its own work relative to that base.

## Why no canonical merge

Dependency composition prepares execution context; it is not publication. The
canonical checkout and target ref remain unchanged. Conflicts block the node and
preserve its isolated worktree for inspection. There is no automatic conflict
resolution, rebase, reset, cleanup, merge, or push.

## Why no automatic re-plan

A blocked plan is operator-visible evidence that its approved assumptions no
longer hold. Automatically replacing it would create a new unapproved scope and
could orphan active work. Re-plan is an explicit new proposal and decision; an
approved/active version must settle before another version is approved.

## Versioning

Proposal history and approved versions are append-only. Approved versions use a
monotonic display version, internal stable ID, parent link, source proposal,
decision identity, and event ID. `planner_context_version: 1` and the goal/policy
fingerprint identify proposal inputs. Task links include goal, plan, version, and
node IDs for end-to-end traceability.

## Crash and reconciliation

Node task IDs are deterministic per approved version/node. If a crash occurs
after task creation but before link persistence, activation can prove the exact
task identity and restore the missing link without creating another task.
Ambiguous records fail closed. Approved/completed/blocked outbox records rebuild
from durable version/execution event IDs, and audit delivery remains idempotent.

## Authorization

`plan.read`, `plan.generate`, `plan.decide`, and `plan.execute` are distinct,
project-scoped capabilities. Human decisions and activation are enforced in the
application service, not only in Web. Agent principals are hard-denied decision
and activation. Telegram remains read-only.

## Future plan-level publish

A downstream snapshot may include composed dependency history, making
independent per-node publication nontrivial. This release performs no automatic
publish. A future plan-level publish proposal should integrate the approved DAG
as one provenance-aware unit while retaining target freshness, conflict
preflight, integration validation, and separate operator authorization.

## Rejected alternatives

- Automatically approve or activate high-confidence plans: conflates advice and authority.
- Create tasks immediately on planner output: permits unreviewed execution scope.
- Treat execution or validation success as dependency completion: bypasses human review.
- Base downstream work only on canonical HEAD: omits accepted upstream changes.
- Publish upstream nodes to satisfy dependencies: mutates canonical state too early.
- Automatically resolve composition conflicts: hides uncertain source integration.
- Automatically re-plan blocked graphs: creates unapproved scope changes.
- Recursive/unbounded planning, planner voting, or learned scheduling: exceeds a deterministic local boundary.
- A distributed scheduler/database/broker: unnecessary for project-local durable execution.

## Consequences

Operators gain traceable decomposition, parallel ready roots, review-gated
dependency execution, deterministic composed bases, and conservative conflict
handling. The design adds durable goal/plan/link records and synthetic local Git
commits/worktrees that retention preserves. Planning remains opt-in and requires
a configured noninteractive adapter. DAG publication, plan editing UX beyond
validated JSON, automatic re-plan, distributed scheduling, and automatic
cleanup remain future work.
