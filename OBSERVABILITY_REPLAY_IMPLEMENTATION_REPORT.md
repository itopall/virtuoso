# OBSERVABILITY REPLAY IMPLEMENTATION REPORT

## 1. Summary

Phase 20 adds local, durable-record-derived task/goal timelines, decision
traces, spans, blocker explanations, usage accounting, operational analytics,
bounded replay exports, and an authorized exact journal reconciliation action.
Observation never starts execution or changes routing policy.

## 2. Files added

- `virtuoso/core/observability.py`
- `virtuoso/core/observability_service.py`
- `tests/test_observability.py`
- `docs/decisions/0024-observability-replay-accounting.md`
- `OBSERVABILITY_REPLAY_IMPLEMENTATION_REPORT.md`

## 3. Files modified

Core composition, models, orchestrator attempt persistence, task/journal
services, task store, settings, authorization policy/config, Web, Telegram, and
`ARCHITECTURE.md` were extended without rewriting prior domain records.

## 4. Observability architecture

`ObservabilityService` scans bounded project stores and creates read-only
projections. Domain stores remain authoritative; observability introduces no
independent mutable state or external backend.

## 5. Trace model

`TraceContext` deterministically correlates existing goal, plan-version, task,
attempt, and run identities. Missing legacy fields remain null.

## 6. Span model

`ExecutionSpan` uses a closed 13-kind enum. Spans are derived from durable
records, retain subject references, and report missing/negative time as unknown.

## 7. Task timeline

Chronological items cover task creation/current state, requirements, routing,
workspace, run, validation, reviewer routing, advisory/human review, artifacts,
delegations, continuations, and task publish.

## 8. Goal timeline

Goal views cover proposals, decisions, approved versions, re-plan records, plan
tasks, transitions, integration, and plan publish.

## 9. Decision trace

One task view resolves the full requirement→route→agent→workspace→context→run
→validation→reviews→artifacts→delegation→continuation→publish chain.

## 10. Agent selection explanation

The view uses the exact persisted routing reason, candidate eligibility,
capability matches, role matches, availability, priority, and exclusions.

## 11. Reviewer selection explanation

Reviewer selection uses the exact durable reviewer-routing reason and stored
candidate evidence. No new AI explanation is generated.

## 12. Blocker explanation

Dependency pending/rejected, human review pending, unavailable route, oversized
context, superseded plan, and other blocked states receive stable operator-facing
codes and reasons.

## 13. Usage record schema

`UsageRecord` contains subject, agent/reviewer, operation, timestamps, duration,
exit/byte/context measurements, optional provider usage/cost, source, accuracy,
and trace ID.

## 14. Provider usage

Only exact structured `input_tokens` and `output_tokens` non-negative integers
are accepted. Provider data absent or malformed is unknown; stdout prose is not
parsed.

## 15. Cost estimation

Optional static input/output token rates and a local currency produce Decimal
estimates. Both rates must be configured; no live pricing lookup exists.

## 16. Accuracy semantics

Measurements are explicitly labeled measured, provider-reported, estimated, or
unknown. Unknown is represented by null and never displayed as zero.

## 17. Task/goal aggregation

Summaries report operation count, success/failure, known durations/tokens, and
known estimated cost. Goal totals cover plan-linked tasks.

## 18. Agent analytics

Per-agent execution count, outcomes, average known duration, known tokens, and
known estimated cost are exposed without leaderboard language.

## 19. Reviewer analytics

Reviewer verdict distributions and subsequent human outcomes are correlation
only. The schema explicitly supplies no quality score.

## 20. Delegation analytics

Proposal, approval, rejection, materialization, continuation, and available
approval/specialist/artifact/continuation latency measurements are read-only.

## 21. Replay bundle schema

`ExecutionReplayBundle` schema v1 binds one task attempt and includes trace,
task, requirements, route, context, dependencies, artifacts, workspace,
validation, review, run, usage, references, and unresolved-link issues.

## 22. Replay composition

The bundle selects attempt-matching records and preserves exact context,
routing, workspace snapshot, artifact fingerprint, review, and run identities.
JSON and Markdown are alternate renderings of the same evidence.

## 23. Replay redaction

`ContextRedactor` is reapplied to text and secret-shaped keys. API key, token,
password, credential, secret, and private-key values are removed.

## 24. Replay bounds

No repository, binary, full diff, or raw stdout is embedded. Task/summary text
is bounded, stderr is a 500-character excerpt, and outputs otherwise appear as
measured byte counts and references.

## 25. Replay fingerprint

Canonical sorted JSON is SHA-256 fingerprinted. Identical evidence produces an
identical fingerprint; authoritative attempt evidence changes produce a new one.

## 26. Legacy behavior

Missing usage/source/timestamps and absent newer trace links remain unknown or
unresolved. Existing records are not migrated or mutated.

## 27. Pagination/indexing

Stable offset cursors enforce page bounds up to 100 records. Current scans are
project-local; no index is needed at present. A future index must be rebuildable
and delete-safe.

## 28. Quarantine retry

The journal view derives started/committed/quarantined/reconciled status. An
authorized operator may retry one exact issue/operation using existing
forward-only reconciliation. Invalid state remains quarantined and is audited.

## 29. Authorization

`observability.read`, `observability.export`, and `observability.retry` are
separate. Viewers read; operators export/reconcile; agent principals are
hard-denied export and retry. Project scope is enforced in aggregation.

## 30. Web changes

The Operations dashboard shows active/queued/blocked/review/publish/quarantine
cards, project analytics/journal links, task and goal timelines, decision trace,
usage, and read-only JSON/Markdown replay downloads. All structured content is
HTML-escaped.

## 31. Telegram/CLI changes

Telegram adds bounded, read-only `/observe <task-id>` timeline and usage
summaries. No mutation or large replay export was added. A CLI was deliberately
omitted because Web export covers the required boundary cleanly.

## 32. Tests added

Tests cover timeline sorting/pagination, plan history, durable routing reasons,
blockers, unknown/provider usage, static cost, no router feedback, clock safety,
replay exactness/redaction/bounds/fingerprint/legacy behavior, authorization,
Web escaping/export, Telegram visibility, delegation analytics, and journal
retry.

## 33. Full test results

Final result: 346 tests ran in 155.715 seconds; all passed, with one expected
environment-dependent loopback socket smoke skip. The baseline was 336 passing
tests; Phase 20 adds ten focused tests.

## 34. Full-trace smoke

A real temporary Git project executes a human-approved plan node, proposes a
research delegation, runs the specialist, accepts its review/artifact, creates
an explicit parent continuation, completes human review, integrates the plan,
and publishes only after explicit operator authorization. Goal trace contains
integration and publish.

## 35. Replay smoke

The continuation attempt exports exact requirement/route/context/specialist
artifact/workspace/run/review evidence and a deterministic fingerprint without
launching any process.

## 36. Usage smoke

A fake structured provider reports token usage; task aggregation and static
cost are exact. An ordinary provider remains unknown rather than zero.

## 37. Git commits

Logical commits use these subjects: `feat: add derived observability and usage
accounting`, `feat: expose bounded replay and operations views`, `test: verify
observability replay and accounting boundaries`, and `docs: define local-first
observability boundary`.

## 38. Backward compatibility

Execution artifacts remain optional; default cost rates are absent; existing
agents, tasks, plans, reviews, artifacts, delegation, publish, and scheduler
flows retain their prior contracts. Added execution-result fields default null.

## 39. Remaining risks

Filesystem projection cost grows with project history; provider usage depends
on adapters honoring the structured contract; replay proves stored evidence,
not deterministic behavior of external models or tools.

## 40. Deliberately not implemented

No automatic execution/retry/re-plan/review/publish, vendor billing API,
performance learning, learned routing, external observability backend,
collector/server deployment, database, broker, remote worker control, or full
repository replay was added.

## 41. NEXT_FIXES

Add dedicated trace-link quarantine records only after evidence that unresolved
legacy relationships create operator ambiguity; avoid issue-event explosion.

## 42. NEXT_ARCHITECTURE

If measured histories make scans slow, add a rebuildable per-project derived
index with generation fingerprints and no authority over source stores.

## 43. NEXT_FEATURES

Consider an optional bounded plan replay bundle and cursor links in the Web UI,
while retaining explicit export authority and the non-execution invariant.
