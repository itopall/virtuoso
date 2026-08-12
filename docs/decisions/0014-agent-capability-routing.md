# ADR 0014: Agent capability registry and deterministic routing

## Context

Virtuoso already selected and executed configured coding adapters, but task
submission normally fixed one adapter before the supervisor could consider
task requirements or current executable availability. Fallback existed only as
an execution-failure mechanism. A safe automatic mode needed to remain local,
explainable, deterministic, and separate from operator authorization.

## Decision

Add a closed agent task-capability registry, capability and priority metadata to
agent definitions, typed routing request/decision records, and an `AgentRouter`.
`auto` is a routing mode. The supervisor path atomically claims, routes, then
creates a workspace and invokes the existing orchestrator. Every decision is
append-only project-local history.

## Why declarative capabilities

Configuration can be reviewed, tested, and validated at startup. A small
taxonomy prevents vendor-specific strings and typo-driven silent behavior.
Missing legacy capability metadata maps only to `code.modify`, avoiding broad
claims about an adapter.

## Why no LLM router yet

An LLM would add nondeterminism, prompt disclosure, latency, cost, and an
additional failure mode at the scheduling boundary. Reliability and auditability
currently matter more than semantic convenience. No internet or model call is
made during routing.

## Why required capabilities are explicit

Requirements come from durable task metadata, Web/CLI fields, or the generic
default. Prompt keyword matching would be brittle and language-dependent. Task
text is deliberately absent from routing and audit payloads.

## Scoring model

Enabled, available, non-excluded candidates must contain every required
capability. Eligible candidates receive `1000` points per matched preferred
capability plus configured priority from 0 to 100. This makes preference count
lexicographically stronger than priority and keeps the explanation simple.

## Tie breaking

Equal scores sort by stable ascending agent key. No random value, host order, or
historical metric can change the result.

## Explicit override

An explicit agent is never replaced by a higher-scoring adapter. Existence,
enabled state, and availability remain mandatory. A required-capability mismatch
is allowed as a visible user override; automatic mode never allows it.

## Availability

Routing reuses each adapter's executable/version probe. Disabled and unavailable
adapters are ineligible, and reasons are normalized. No authoritative cache is
introduced in this release.

## Retry and rework

Each new claimed outer attempt creates a new routing decision for an automatic
task. Thus current availability can change the selection without rewriting old
history. Explicit tasks keep their requested key.

## Fallback distinction

Routing is initial selection before workspace creation. Fallback remains an
intra-attempt reaction to a normalized execution failure and shares that
workspace. It now filters configured alternates by task-required capabilities
and availability, but it does not create another routing decision.

## Authorization separation

Agent task capabilities and principal authorization capabilities are distinct
types and services. Coding capability never grants review acceptance, publish,
or cleanup permission. Agent principals retain the high-risk deny invariant.

## Rejected alternatives

- Prompt keyword rules: implicit, brittle, and difficult to audit.
- LLM/embedding selection: nondeterministic and outside this reliability phase.
- Random or round-robin ties: not reproducible from durable inputs.
- Learned quality/cost scores and live pricing: require history, network data,
  and policy not yet present.
- Treating fallback as routing: loses the distinction between initial planning
  and recovery within a mutated workspace.
- Reusing authorization capability strings as routing grants: creates a
  confused-deputy path from code execution to operator mutations.

## Consequences

Operators can choose `auto`, inspect exact candidate reasons, and reproduce a
decision from registry configuration and availability. Failed routing blocks
before worktree or agent process creation. Retry/rework preserve history and may
select a different adapter. Availability probes add bounded local subprocess
work. Capability declarations remain human-maintained and do not measure actual
quality. No planner, multi-agent collaboration, reviewer invocation, remote
worker, or distributed scheduler is introduced.
