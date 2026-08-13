# ADR 0023: Controlled delegation

## Context

Virtuoso can execute human-approved DAGs, route work by capability, preserve
typed artifacts, and attach accepted artifacts to frozen downstream execution
contexts. An executing agent may discover that bounded specialist work would
help, but allowing that observation to create tasks or start another agent would
collapse proposal, authority, routing, execution, and trust into one unsafe
action.

## Decision

Agents may emit strict, versioned delegation proposals after a successful task
attempt. A deterministic validator persists only a proposal. An authorized
human may reject it or approve an original/modified immutable specification.
Approval materializes one deterministic support task; the normal resolver,
router, execution, validation, review, artifact, and handoff boundaries apply.
Returning specialist evidence to the parent requires an explicit fresh parent
continuation.

## Roles vs capabilities

Roles are a closed, human-readable specialization taxonomy. Capabilities remain
the mandatory eligibility test and authorization remains unrelated. A preferred
role contributes a small deterministic routing bonus only among already
eligible candidates.

## Proposal model

`DelegationProposal` records project, parent task/attempt, actual proposing
agent, title, description, reason, capability and role preferences, expected
artifact types, depth, exact source context ID/fingerprint, status, timestamp,
and event ID. The schema rejects unknown fields and unbounded values. The
reserved manifest is consumed outside the source diff and stdout is never
parsed.

## Human approval

`DelegationDecision` and `ApprovedDelegationSpec` are separate immutable
records. Modify & Approve produces an approved specification without rewriting
the proposal. Agent principals cannot decide, materialize, or continue work.
Approval does not select an agent, start execution, accept artifacts, hand off
data, review work, change a plan, or publish.

## Budget/depth

Configuration bounds proposals per manifest, materializations per parent, and
support tasks per plan. Delegation depth defaults to one: a delegated task
cannot delegate again. These are count/depth safety limits, not a cost model.

## Routing

Approved required and preferred capabilities flow through the existing
requirement resolver and router. Preferred roles affect score after capability
eligibility. Selection and its durable explanation remain independent from the
proposal and approval.

## Parent-agent separation

The parent's completing agent is excluded by default. If no eligible alternative
exists, routing fails closed. An operator may make same-agent use explicit in
the approved specification; it is never a silent fallback. Reviewer
self-separation rules remain unchanged.

## Support tasks

A support task has a deterministic ID derived from its delegation and a durable
link to parent and approved spec. It follows the normal task lifecycle, but is
not inserted into the approved DAG, does not add a dependency edge, and does not
by itself affect plan completion.

## Artifact relationship

Expected artifact types are an expectation, not an automatic gate. Specialist
output uses the existing typed artifact contract and remains draft until human
acceptance. No handoff is implicit. Accepted parent artifacts selected for a
specialist likewise require explicit Phase 18 handoffs.

## Continuation

The parent attempt is never paused or resumed. After specialist task and
artifact acceptance, an operator selects exact artifacts and creates an
immutable `TaskContinuationRequest`. The parent becomes a fresh rework
generation, routes normally, and receives a new frozen execution context with
the exact artifact fingerprints.

## Plan/replan interaction

Delegation binds the parent's exact plan version/node but does not mutate the
DAG. Superseded and published historical versions cannot release new support
work. Replanning does not copy old delegations or handoffs; version changes use
the controlled plan-evolution boundary.

## Journal/recovery

A small append-only `FilesystemOperationJournal` covers delegation
approval/materialization and parent continuation. Each intent contains exact
deterministic records. Recovery forward-completes provable missing records and
commits once; conflicting task/link/handoff state is quarantined. There is no
rollback engine or generic filesystem transaction language.

## Authorization

Viewer authority is read-only. Operators need explicit delegation decision or
continuation capabilities. Agents may propose only through their own successful
attempt and matching execution context and are hard-denied decisions. Existing
artifact, review, plan, execution, and publish capabilities remain
authoritative.

## Rejected alternatives

- Autonomous task creation or agent spawning: bypasses human scope control.
- Recursive delegation, swarms, voting, or free-form chat: unbounded and hard to
  attribute.
- Treating roles as capabilities: makes descriptive metadata authoritative.
- Resuming the old agent process: violates immutable context and attempt
  provenance.
- Automatically accepting or handing off specialist output: conflates output
  with trust and authorization.
- Adding support work to the DAG silently: mutates an approved plan.
- Generic database/distributed queue/rollback transaction engine: outside the
  local bounded architecture and unnecessary for exact forward reconciliation.

## Consequences

Specialist collaboration is slower because each authority boundary is explicit,
but every transition is reviewable, capability-gated, bounded, version-aware,
and recoverable. Operators can trace why help was requested, what they approved,
who executed it, which evidence was trusted, and exactly what a fresh parent
attempt received. The design remains local-filesystem based and deliberately
non-autonomous.
