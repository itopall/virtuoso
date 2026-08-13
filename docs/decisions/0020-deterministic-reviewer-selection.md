# ADR 0020: Deterministic Reviewer Selection

## Context

Virtuoso already produced structured, snapshot-bound advisory review findings,
but operators had to name one configured reviewer. Self-review was checked only
immediately before execution, selection had no durable explanation, and project
preferences could not be expressed. Reviewer selection must remain separate
from human review and publish authorization.

## Decision

Add a vendor-neutral `ReviewerRouter`, typed selection request/decision records,
append-only project-local history, and optional schema-v1 project policy. Support
explicit reviewer names and the special `auto` mode. Persist a selection before
invoking the existing `AdvisoryReviewer` port.

## Why deterministic

Routing uses declared configuration and current normalized availability only.
An eligible preferred reviewer receives a fixed 1000-point bonus plus priority
0–100; equal scores use ascending reviewer key. This is reproducible, bounded,
and explainable in audit and UI.

## Why no LLM reviewer router

Task prose, findings, confidence, and historical outcomes do not participate in
selection. An LLM router would make separation and replay harder to prove and is
unnecessary for the small declarative policy.

## Why self-review is hard blocked

The reviewer agent key must differ from durable `completed_by`. The actual
fallback implementer—not merely the requested agent—is authoritative. Explicit
selection cannot override this invariant.

## Project policy

`.ai/review-routing.json` contains only preferred and excluded reviewer names.
Exclusion is an eligibility rule in both modes; preference is only a score
bonus. Strict validation rejects unknown names, duplicates, overlap, and `auto`.
The normalized policy fingerprint is recorded with every decision.

## Scoring

Enabled reviewer configuration, valid provider contract, enabled/available
mapped agent, `review.suggest`, separation, and exclusions are mandatory.
Scoring happens only after those gates. No quality, cost, acceptance-rate, or
learned signal is used.

## Explicit selection

Explicit selection is authoritative only among eligible reviewers. Failed
explicit selection is durably explained and stops before process invocation; it
does not create or fail a human review decision.

## Auto selection

`auto` is an application mode rather than a configured reviewer. No eligible
candidate yields `no_eligible_reviewer` advisory failure visibility while manual
human review remains available.

## Availability

The router reuses `AgentRegistry.detect()` and agent capability declarations.
Reviewer-specific argv configuration is separately checked for one prompt
placeholder, a usable executable or injected provider, bounded timeout, and no
shell semantics.

## Second opinion

Reruns append new selection and suggestion records. Operators may exclude a
previous reviewer to obtain another opinion. Results are never voted, combined,
or converted into a decision automatically.

## Provider verification

Configuration validation is strict and startup-loaded. Runtime contract probing
does not execute a review: it verifies the argv template and executable
presence. Missing providers are ineligible with bounded diagnostics.

## Context version

Selection and suggestion records carry `reviewer_context_version=1`, preserving
which evidence composition contract produced historical advice.

## Authorization separation

`review.advisory.run` permits selection and advisory execution only. Agent
principals cannot gain human review, publish, cleanup, plan approval, or plan
publish capabilities through reviewer eligibility.

## Rejected alternatives

- LLM or keyword-based reviewer routing.
- Self-review override.
- Random selection or forced reviewer rotation.
- Historical quality/acceptance scoring.
- Voting, consensus, and automatic human decisions.
- Automatic publish or remote execution.

## Consequences

Reviewer choice is deterministic, snapshot-bound, project-aware, auditable, and
safe across fallback execution. Selection records add small indefinite metadata
history. Availability is evaluated at request time, so identical policy may
produce a different eligible set when local executables change; each decision
records the observed explanation. Human review and publish remain explicit and
unchanged.
