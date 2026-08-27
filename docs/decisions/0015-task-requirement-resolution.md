# ADR 0015: Task requirement resolution and project routing policy

## Context

ADR 0014 introduced typed agent capabilities and deterministic automatic
routing. Required and preferred capabilities were still copied directly from
task state into the router, leaving no boundary for project-wide constraints,
source traceability, or later requirement producers. Routing also had a narrow
append-record-to-task-link crash window.

## Decision

Introduce a typed `TaskRequirementResolver` port and an immutable
`ResolvedTaskRequirements` record. The active composite implementation merges
explicit task metadata, an optional strict project-local routing policy, and a
safe system default. The supervisor persists the resolution before constructing
the router request. The router consumes resolved values and remains unaware of
their sources.

Each resolution and routing decision is append-only and linked from task state.
Conservative reconciliation can repair a missing link only for one exact
task/outer-attempt match. Ambiguity remains an operator-visible issue.

## Why a resolver port

Requirement production and agent selection answer different questions. A
stable port lets metadata, policy, or a future analyzer produce the same typed
output without teaching `AgentRouter` about policy files, prompts, vendors, or
provenance.

## Why deterministic first

Scheduling should be reproducible from durable input. The current resolver has
no prompt-text branch, network access, model call, embeddings, or randomness.
This keeps failure before workspace creation bounded and makes tests exact.

## Why project policy

Some requirements and preferences apply to every task in a repository. An
optional `<project>/.ai/routing.json` makes those expectations reviewable and
project-local without building a policy language. A missing file means no
project additions. A malformed file blocks only that project's task and does
not prevent other projects from running.

## Why required requirements use union

Project-required capabilities are minimum invariants. Task-required
capabilities add task-specific needs; they cannot remove project minima. If the
union is empty, `code.modify` preserves the conservative legacy default.

## Explicit overrides

Task metadata remains the explicit user input and contributes capabilities and
exclusions. An explicit requested agent must satisfy every required capability,
exist, be enabled, be available, support the required workspace access, and not
be excluded by project policy. Explicit selection does not grant capabilities
and cannot bypass a safety restriction or project exclusion. A mismatch fails
before workspace creation with an operator-readable routing decision.

## Excluded agents

Project and task exclusions are unioned. Exclusion is evaluated during
eligibility, before scoring, and never converts an unavailable or incompatible
agent into a fallback candidate.

## Preferred agents

Project policy may prefer configured agent keys. Eligible preferred agents
receive 101 points. This beats priority's bounded 0–100 range but remains below
one preferred-capability match at 1000 points. Preferences cannot bypass
required capabilities, availability, enabled state, or exclusion.

## Policy fingerprint

Every present policy is normalized to its schema fields and persisted as a
SHA-256 fingerprint on the resolution. This records which policy content
influenced an attempt without copying the policy or task prompt into audit
payloads.

## Retry and rework

Every newly claimed outer attempt resolves again. A policy change may therefore
affect retry or rework, while old resolutions, decisions, workspaces,
validations, and reviews remain immutable. Explicit tasks retain their requested
agent but still receive new resolution and decision records.

## Why no keyword heuristics

Prompt keywords and regular expressions are implicit, language-dependent, and
easy to misclassify. Task prose is not examined by the current resolver. Only
typed metadata, strict policy, and the default affect capabilities.

## Future LLM resolver

A future analyzer can implement the same port and emit source records, subject
to separate safety and authorization decisions. No LLM analyzer, planner,
decomposition, DAG, reviewer invocation, or learned router is enabled by this
ADR.

## Routing preview

Preview runs current resolution and routing against current availability but
persists nothing and creates no task or workspace. It is advisory: later
availability or policy changes can produce a different actual decision.

## Storage and amendment boundary

`TaskStore` validates capability and agent metadata even when called directly,
closing the programmatic bypass around service validation. Explicit requirement
metadata may be amended only while a task is queued and has never been claimed;
the existing `task.submit` authorization is sufficient for that narrow action.

## Rejected alternatives

- Reading raw task fields in the router: mixes requirement production with
  selection and loses origin.
- Project policy overriding or subtracting required capabilities: permits a
  task to weaken project minima.
- Preferred agent bypassing eligibility: turns preference into an unsafe
  override.
- Global startup failure for one invalid project policy: reduces isolation.
- Mutable current-only resolution state: loses retry/rework provenance.
- Guessing among records during crash recovery: risks linking the wrong
  attempt.
- Keyword, regex, LLM, or embedding inference: nondeterministic or brittle and
  explicitly outside this phase.

## Consequences

The task-to-agent chain is now traceable through resolution and routing IDs,
and project policy can constrain or rank automatic selection without changing
the router boundary. Resolution adds one small append-only record and a policy
read per attempt. Policy edits take effect on later attempts rather than
mutating in-flight decisions. Preview is intentionally non-authoritative.
Operator authorization and agent task capabilities remain separate systems.
