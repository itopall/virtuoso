# REVIEWER ROUTING IMPLEMENTATION REPORT

## 1. Summary

Virtuoso now supports `reviewer=auto` through a deterministic, capability-aware,
project-scoped, snapshot-bound reviewer-selection boundary. Selection remains
advisory: it cannot decide human review, publish, merge, or push.

## 2. Files added

- `virtuoso/core/reviewer_routing.py`
- `virtuoso/storage/reviewer_routing_policy.py`
- `virtuoso/storage/reviewer_routing_store.py`
- `docs/decisions/0020-deterministic-reviewer-selection.md`
- `REVIEWER_ROUTING_IMPLEMENTATION_REPORT.md`

## 3. Files modified

- `virtuoso/core/advisory_review.py`
- `virtuoso/core/events.py`
- `virtuoso/core/models.py`
- `virtuoso/core/task_service.py`
- `virtuoso/gateways/web.py`
- `virtuoso/gateways/telegram.py`
- `virtuoso/reviewers/registry.py`
- `virtuoso/storage/advisory_review_store.py`
- `virtuoso/storage/task_store.py`
- `tests/test_advisory_reviewer.py`
- `tests/test_planner_dag.py`
- `ARCHITECTURE.md`

## 4. Reviewer routing architecture

`CoordinationService` validates snapshot/review preconditions, loads project
policy, asks `ReviewerRouter`, persists the decision, then invokes the existing
`AdvisoryReviewer`. Coding `AgentRouter` is not used or mutated.

## 5. Selection request schema

`ReviewerSelectionRequest` carries task/project/workspace, exact snapshot,
actual implementing agent, requested reviewer, preferences, and exclusions.

## 6. Selection decision schema

Schema-v1 `ReviewerSelectionDecision` records selection ID, mode, selected
reviewer, implementer, candidates, bounded reason, policy fingerprint, context
version, timestamp, and stable event ID.

## 7. Reviewer eligibility

Enabled reviewer config, valid provider contract, enabled/available mapped
agent, `review.suggest`, separation, and absence from exclusions are mandatory.
Uncertainty fails closed.

## 8. Self-review policy

The reviewer definition's `agent_key` must differ from durable
`TaskState.completed_by`. There is no explicit-mode override.

## 9. Agent review capability

Eligibility reuses `AgentTaskCapability.REVIEW_SUGGEST`; it does not duplicate
agent capabilities in reviewer configuration and grants no operator capability.

## 10. Reviewer availability

Selection reuses `AgentRegistry.detect()` and requires both `available` and
`supported`, plus reviewer provider-contract availability.

## 11. Reviewer project policy

Optional `.ai/review-routing.json` schema v1 supports only preferred and
excluded reviewer names. It is strict, project-local, and fingerprinted.

## 12. Preferred reviewers

Preferences add a fixed 1000-point score bonus only after eligibility.

## 13. Excluded reviewers

Project and per-request exclusions are unioned and block both automatic and
explicit selection.

## 14. Scoring

Score is `preferred_bonus + reviewer_priority`, where priority is 0–100. No
historical quality, confidence, task prose, cost, or learned signal participates.

## 15. Deterministic tie-break

Candidates sort by descending score then ascending reviewer key. Repeated runs
under identical inputs select the same reviewer.

## 16. Explicit reviewer

Explicit names bypass preference ranking but still require every eligibility
and separation rule. Failed explicit decisions are persisted before a controlled
lifecycle conflict is returned.

## 17. Automatic reviewer

`auto` is a mode rather than a registry item. No eligible reviewer produces a
durable `no_eligible_reviewer` advisory failure without blocking human review.

## 18. Actual implementer identity

Successful run finalization stores `completed_by=execution.agent`. Fallback
tests prove selection excludes the actual completing agent, not the request.
Legacy tasks fall back conservatively to their stored current/selected agent.

## 19. Selection persistence/history

Immutable records append at
`.ai/tasks/<task-id>/reviewer-routing/reviewer_routing_<uuid>.json`; no record is
overwritten.

## 20. Snapshot binding

Requests, decisions, and suggestions carry the same exact snapshot commit and
workspace identity. A new snapshot requires a new decision.

## 21. Retry/rerun behavior

Every explicit rerun re-evaluates current availability/policy and appends a new
decision. Previous decisions and suggestions remain intact.

## 22. Second-opinion behavior

An operator may exclude the first reviewer on a rerun. Another eligible reviewer
is selected; both suggestions remain evidence with no voting or aggregation.

## 23. Provider contract verification

Definitions require exactly one `{prompt}`, argv-only adapter semantics, bounded
timeout/limits, priority 0–100, and an existing executable or injected provider
instance. Missing executables are visible and never invoked.

## 24. Context versioning

Selection and linked suggestion persist `reviewer_context_version=1` for future
evidence-composition evolution.

## 25. Authorization separation

`review.advisory.run` is service-enforced. Agent principals remain hard-denied
human review, publish, cleanup, plan decision, and plan publish capabilities.

## 26. Audit/events

`review.routing_selected` and `review.routing_failed` carry bounded decision
identity, mode, selected reviewer, implementer, reason, policy fingerprint, and
operator principal. Selection remains non-authoritative and uses audit rather
than terminal outbox.

## 27. Web changes

The reviewer dropdown is registry-driven and includes Auto. Optional exclusions
support second opinions. The dashboard shows reviewer/agent, availability,
capability, priority, project preference/exclusion, diagnostics, and selection
reason. Server-side authorization remains authoritative.

## 28. Telegram/CLI changes

Telegram task status adds read-only reviewer mode, selected reviewer, and reason.
No destructive/mutation Telegram command or new CLI surface was added.

## 29. Retention behavior

Reviewer routing and suggestion records are small durable metadata and remain
preserved indefinitely. No cleanup category, scheduler, or automatic deletion
was introduced.

## 30. Tests added

Coverage includes auto selection, hard self-review exclusion, fallback
implementer identity, project preference/exclusion, 100-run tie stability,
second opinion, no-eligible failure isolation, provider diagnostics, snapshot
history, human authority, coding-router isolation, and a real DAG-node review.

## 31. Full test results

`python3 -m unittest discover -s tests -v`: **296 run; 295 passed, 1 skipped**.
The skip is the existing loopback-socket smoke blocked by this sandbox.

## 32. Auto reviewer smoke

PASS: a real temporary Git task is implemented by Codex, validated, snapshotted,
and auto-reviewed by the separate Claude reviewer. Human review remains pending
and no publish proposal appears.

## 33. Second-opinion smoke

PASS: first auto review selects the preferred Claude reviewer; a rerun excluding
Claude selects Gemini. Both immutable decisions/suggestions remain, with no vote.

## 34. DAG reviewer smoke

PASS: a human-approved DAG node is implemented by `worker`, auto-reviewed by the
separate `reviewer` agent, and remains review-pending at confidence 1.0 until the
human Accept. Plan completion creates no publish.

## 35. Git commits

- `9fb84f9 feat: add deterministic reviewer selection`
- `b2a3f8b test: verify reviewer separation and second opinions`
- `d20ed97 docs: define reviewer selection boundary`
- `5323e4f test: verify DAG reviewer separation`
- Final report commit records this document.

## 36. Backward compatibility

Missing reviewer policy and routing directories are normal and lazy. Existing
explicit reviewer calls retain default-reviewer semantics. Legacy task and
suggestion JSON remains readable through optional/default fields.

## 37. Remaining risks

- Legacy fallback tasks created before `completed_by` may not prove the historical
  completing agent beyond their stored current agent.
- Executable presence and argv shape are verified, but no enabled real provider
  ships by default, so vendor-specific live CLI review remains operator config.
- Availability is a local request-time observation and may change between runs;
  each immutable decision records the observed outcome.
- There is no read-only reviewer-routing preview endpoint; the dashboard and
  persisted decision explain actual selection.

## 38. Deliberately not implemented

No automatic human decision, voting, consensus, learned scoring, LLM/keyword
reviewer router, forced rotation, automatic publish/merge, remote execution,
database, Redis, Kafka, or Celery.

## 39. NEXT_FIXES

- Add an operator-visible filter for quarantined reviewer-routing records.
- Add an optional trusted provider `--help` probe adapter where a vendor contract
  has a stable machine-readable version command.

## 40. NEXT_ARCHITECTURE

- Define a versioned reviewer evidence-input manifest so larger project context
  can be added without weakening redaction or historical traceability.
- Consider a generic non-authoritative selection-record envelope shared by
  coding and reviewer routers while keeping their capability namespaces separate.

## 41. NEXT_FEATURES

- Read-only reviewer routing preview.
- Operator comparison view for multiple advisory suggestions without aggregation.
- Explicit policy tooling with validation, still requiring human review decisions.
