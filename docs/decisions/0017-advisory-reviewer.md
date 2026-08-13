# ADR 0017: Advisory reviewer agent

## Context

ADR 0010 made technical validation, snapshot, and operator review distinct.
ADR 0016 introduced optional AI advice behind explicit operator acceptance.
Review can benefit from model-assisted risk discovery, but model output must not
become a review decision or publish authorization. Review evidence must also be
bound to an immutable changeset, bounded, secret-conscious, and failure-isolated.

## Decision

Add a vendor-neutral `AdvisoryReviewer` port, separate strict reviewer registry,
snapshot-diff evidence builder, schema-v1 `ReviewSuggestion` and structured
findings, append-only storage, explicit operator-run action, source fingerprint,
self-review prohibition, optional human decision link, context-redaction port,
bounded streaming subprocess capture, and advisory issue visibility.

The human `ReviewRecord` remains authoritative. Reviewer output never invokes or
performs Accept, Rework, Reject, publish proposal, authorization, merge, or push.

## Why advisory only

Model review is fallible evidence. Its confidence is not calibrated operational
policy, and its verdict cannot substitute for a project-scoped human principal.
Even `looks_good` at confidence 1.0 leaves review pending.

## Why structured findings

A strict closed schema makes evidence renderable, bounded, testable, and
auditable. Free-form parsing would allow invented lifecycle words, unsafe paths,
unbounded prose, and ambiguous severity. Findings therefore use closed verdict,
severity, and category enums plus validated optional file/line locations.

## Why snapshot-bound

Live workspace state may change after validation or review. The accepted
snapshot commit and base revision name the exact changeset. Git diff evidence is
constructed from those revisions; workspace HEAD and durable metadata are
verified before invocation. Fingerprinting validation, task source, and
conventions makes later context changes visible as stale advice.

## Why human decision remains authoritative

`review.decide`, `review.rework`, and `review.reject` remain independent
capabilities and service calls. A decision may record which current advisory
suggestion the operator considered, but it records the operator principal as
reviewer. A human may accept `needs_changes` or rework `looks_good`; the model
never changes task state itself.

## Why self-review is prohibited

The same agent that implemented a snapshot cannot provide its advisory review.
This creates a minimum separation-of-evidence boundary and prevents one model
identity from writing and endorsing the same changeset. No override is included.
Cross-agent review remains explicit operator selection in this release.

## Why no voting

Multiple suggestions are preserved independently. Combining scores or majority
votes would imply calibrated, comparable reviewers and could obscure evidence.
Operators see chronological records and findings without automatic aggregation.

## Context and redaction limits

Review context is limited to task text, exact snapshot diff, changed files,
validation summaries/checks, and bounded conventions. Authorization config,
environment, credentials, unrelated files, live dirty state, and full history
are excluded. A `ContextRedactor` removes common secret-bearing keys and bounds
text. This is defense in depth, not a comprehensive secret scanner.

## Process output limits

The shared `ProcessRunner` now drains stdout/stderr concurrently and optionally
retains only configured byte limits. Overflow terminates the process and returns
`output_limit`; timeout/cancel semantics remain controlled. Existing callers
without limits retain compatibility, while analyzer/reviewer adapters always
set bounds.

## Failure isolation

Unavailable reviewers, timeout, nonzero exit, invalid schema/JSON, and excessive
output create durable failed advisory records and audit visibility. Manual human
review remains available. There is no automatic retry. Orphan decision/link
windows become issues without guessing, rewriting, or deleting history.

## Future reviewer routing

The reviewer definition already identifies its agent capability and implementing
agent separation. A future explicit reviewer-routing policy may target eligible
`review.suggest` agents, but this release adds no automatic routing, fallback,
voting, collaboration, planner, or learned scoring.

## Rejected alternatives

- Automatic Accept/Rework/Reject from verdict or confidence: violates human authority.
- Automatic publish after `looks_good`: collapses review and publish boundaries.
- Reviewing live workspace state: evidence could differ from accepted snapshot.
- Same-agent self-review: lacks independent evidence separation.
- Free-form model output extraction: ambiguous and unbounded.
- Reviewer voting/aggregation: introduces uncalibrated decision semantics.
- Reusing coding execution/worktrees: grants unnecessary mutation context.
- Unbounded `communicate()` capture: permits avoidable memory growth.
- Outbox for advisory terminal records: overstates non-authoritative advice.

## Consequences

Operators gain immutable, structured, cross-agent review evidence tied to an
exact snapshot while retaining full decision authority. Failures are visible but
non-blocking. Configuration remains opt-in and vendor-neutral, so deployment
must explicitly configure a compatible noninteractive reviewer command. The
system stores additional append-only evidence and keeps no automatic reviewer
routing or retention policy for that evidence.
