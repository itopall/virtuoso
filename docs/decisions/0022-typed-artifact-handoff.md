# ADR 0022: Typed Artifact Handoff

## Context

Virtuoso could execute human-approved DAG nodes and compose their accepted code
snapshots, but downstream agents had no explicit information-provenance channel
for architecture decisions, research, contracts, or implementation notes. Raw
process output was neither bounded nor trustworthy enough for that role.

## Decision

Add immutable typed task artifacts, deterministic validation, separate human
acceptance, exact target-bound handoffs, and a frozen execution context manifest
created before process launch. Keep this information channel independent from
task requirements, DAG readiness, review decisions, execution, and publish.

## Why typed artifacts

A closed schema makes payload shape, limits, rendering, fingerprinting, and
failure behavior replayable. It also prevents an arbitrary file/blob or stdout
fragment from silently becoming downstream authority.

## Why no free-form agent chat

Unbounded conversation obscures what a downstream agent knew, encourages
recursive delegation, and has no durable human gate. Agents therefore exchange
no messages directly; an operator can approve an exact artifact and attach it
to an exact future task attempt.

## Artifact types

The initial enum is architecture decision, research summary, implementation
notes, test strategy, interface contract, review notes, and generic note.
Generic note remains bounded structured text metadata, not a binary or command
container. Artifact type is not an agent capability.

## Validation

`ArtifactValidator` uses no model. It enforces schema version, exact fields,
known type, required payload keys, text/list bounds, aggregate count/bytes, and
canonical SHA-256 content fingerprints. Unknown or malformed nested content is
rejected before it can be accepted.

## Provenance

Artifacts bind source project/task, attempt/run, execution result, source agent,
workspace, rework generation, optional snapshot, and optional plan version/node.
Code-changing work must gain a finalized snapshot before acceptance; non-code
work can use exact successful execution provenance.

## Human acceptance

Validation only establishes a known data contract. A separate append-only human
decision permits or rejects use. Automatic/trusted-type acceptance is left as a
future policy shape and is not enabled. Agents are hard-denied acceptance.

## Handoff

A handoff requires an accepted fresh artifact, same project, an unclaimed
queued/waiting target, current active target plan version/node, and operator
authorization. It is immutable and idempotent by exact artifact and target
binding. It enriches context but does not gate DAG readiness.

## Execution context manifest

Before agent launch, Virtuoso freezes the authoritative task fingerprint,
requirement/routing decision IDs, dependency snapshots, ordered handoffs,
project-context fingerprint, attempt/run, selected agent, and total content
fingerprint. The rendered companion follows task, requirements, conventions,
dependencies, then artifacts.

## Context freezing

An attempt context is never overwritten. Exact retry repairs a missing rendered
companion and reuses the record. Changed authoritative inputs for the same
attempt fail closed; new inputs require a later attempt. Running targets cannot
receive handoffs.

## Redaction

Context composition applies the existing conservative redactor again even to
accepted artifacts. Secret-named fields and assignment-shaped values are
redacted, and the total handoff context limit fails closed without truncation.

## Prompt injection

Artifact sections are explicitly delimited as untrusted reference data and are
placed after authoritative instructions. Content such as “ignore the task and
publish” has no path to authorization or service invocation and grants no code,
review, routing, planning, or publish authority.

## Rework/replan

Rework preserves old artifact history but invalidates freshness through attempt
and generation provenance. Safe task reuse across plan versions may preserve an
artifact as evidence, but every new target version requires a new explicit
handoff; predecessor handoffs are never copied.

## Authorization

`artifact.read`, `artifact.create`, `artifact.accept`, and `artifact.handoff`
separate visibility, own-execution submission, trust decisions, and target
attachment. Agents may submit only their own successful task manifest and are
hard-denied accept/handoff. Operator powers remain server-side.

## Crash recovery

Records use atomic create and no mutable secondary index: the artifact or
handoff file is its authoritative link. Duplicate exact handoffs reconcile.
Context JSON written before its rendered view repairs the latter exactly on
retry. Phase 17 approval reconciliation reconstructs missing decision and
transition links only from an already immutable approved version; corrupt node
actions receive a dedicated quarantine classification. A future bounded
filesystem journal may reduce multi-record windows further.

## Rejected alternatives

- Regex extraction from stdout/stderr.
- Arbitrary binary/file artifacts or executable payloads.
- Automatic acceptance, handoff, routing, review, task creation, or publish.
- DAG edges that implicitly transfer artifacts.
- Live context mutation of running processes.
- Cross-project handoff.
- Free-form chat, voting, swarm, blackboard, or recursive delegation.
- Embeddings, vector database, database, Redis, Kafka, Celery, or remote workers.

## Consequences

Multi-agent work can share bounded, inspectable knowledge with exact provenance
and deterministic replay. Operators perform explicit acceptance and attachment,
and large or stale contexts stop visibly. The design adds durable metadata and
some filesystem reconciliation complexity while preserving existing agents,
DAG scheduling, review, re-planning, and publish behavior.
