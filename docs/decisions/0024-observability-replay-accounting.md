# ADR 0024: Observability, replay, and usage accounting

## Context

Virtuoso now coordinates plans, routed task execution, isolated workspaces,
validation, reviews, artifacts, delegation, continuation, integration, and
publish. Operators need to correlate these boundaries without making a new
telemetry system authoritative or turning inspection into execution.

## Decision

Build local, read-oriented projections from existing durable stores. Add typed
trace/span, timeline, usage, and replay contracts. Expose bounded task and goal
views, aggregate operational analytics, schema-versioned replay exports, and a
narrow authorized forward-reconciliation action for selected quarantined
filesystem journal operations.

## Why derived observability

Domain stores already represent what actually happened. Deriving spans and
timelines avoids dual writes, drift, and a mutable telemetry truth. Existing
goal, plan-version, task, attempt, run, routing, review, artifact, delegation,
and publish IDs remain authoritative; the deterministic trace ID is correlation
only. Legacy records work without migration, with missing links marked
unresolved.

## Why no external backend

Current filesystem scale is bounded and local. An OpenTelemetry collector,
Prometheus, Elasticsearch, database, queue, or telemetry SaaS would add
deployment, availability, privacy, and authority concerns without improving
the correctness boundary. Stable pagination limits scans; a rebuildable index
may be added later if measured scale requires it.

## Trace model

`TraceContext` correlates goal, plan version, task, attempt, and run.
`ExecutionSpan` has a closed kind enum covering planning, requirement
resolution, routing, workspace, execution, validation, advisory/human review,
artifact, delegation, continuation, integration, and publish. Spans contain
bounded metadata and are derived from durable timestamps and statuses.

## Usage model

`UsageRecord` identifies the subject and agent/reviewer operation, timestamps,
duration, exit and byte counts, input-context bytes, optional provider usage,
optional estimated cost/currency, source, accuracy labels, and trace. Missing
data stays null. Negative or malformed durations become unknown rather than
being coerced.

## Cost accuracy

Provider tokens are accepted only through an exact structured adapter result;
logs are never heuristically parsed. Optional local static rates calculate a
deterministic estimate. Without both rates, cost is unknown. Values are labeled
measured, provider-reported, estimated, or unknown and are never billing
authority. No live pricing service is consulted.

## Replay bundle

`ExecutionReplayBundle` captures bounded evidence for one exact task attempt:
task text, requirements, route, selected agent, frozen context and artifact
handoffs, dependency snapshot identities, workspace base/snapshot metadata,
validation/review summaries, run metadata, usage, and durable references. JSON
and Markdown representations share a versioned schema and canonical SHA-256
fingerprint. Export never invokes the orchestrator, adapter, or process runner.

## Redaction

Replay runs all text through the existing conservative redactor, redacts
secret-shaped keys, limits task and summary text, limits stderr to an excerpt,
and includes only stdout/stderr byte counts. It excludes repositories, binary
content, full diffs, raw token values, and unbounded process output. Export has
a separate capability and emits an audit event.

## No feedback into routing

Usage, latency, failures, estimated cost, delegation turnaround, and reviewer
outcome correlation are descriptive only. They are not inputs to agent or
reviewer routing and do not train or update policy. Capability eligibility,
explicit preferences, roles, availability, priority, and deterministic
tie-breaks remain unchanged.

## Quarantine retry

An operator with `observability.retry` may select one matching quarantined
filesystem journal operation after repairing its underlying records. Virtuoso
attempts only the journal's existing deterministic forward reconciliation.
Invalid or ambiguous state remains quarantined; no source record is edited and
success/failure is audited with principal, issue, and operation IDs. There is
no generic retry, rollback, or automatic remediation engine.

## Rejected alternatives

- Persisting independent mutable spans as truth: creates drift from domain
  records.
- Automatic retry/re-execution from the dashboard: conflates observation and
  authority.
- Full stdout, diffs, repository content, or artifacts in replay: unbounded and
  unsafe.
- Heuristic token parsing or live vendor billing APIs: unverifiable and
  temporally unstable.
- Cost- or success-driven routing: introduces automatic learned policy.
- External telemetry infrastructure, databases, and distributed queues:
  outside the local-first bounded architecture.

## Consequences

Operators can answer what happened, why decisions were made, what an execution
saw, what measured resources it used, and who authorized consequential actions.
Evidence is reproducible and redacted, but it cannot reproduce external tool
behavior by itself. Filesystem scans remain suitable for current scale; large
installations may eventually need a delete-safe derived index. Unknown legacy
measurements remain visibly incomplete rather than falsely precise.
