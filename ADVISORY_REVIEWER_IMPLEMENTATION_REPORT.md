# ADVISORY REVIEWER IMPLEMENTATION REPORT

## 1. Summary

Virtuoso now supports opt-in, snapshot-bound, cross-agent advisory review with
strict structured findings. AI output is immutable evidence only: human
Accept/Rework/Reject and publish authorization remain separate service-enforced
actions. Shared subprocess output is streamed into bounded captures.

## 2. Files added

- `virtuoso/core/advisory_review.py`
- `virtuoso/core/redaction.py`
- `virtuoso/reviewers/__init__.py`
- `virtuoso/reviewers/registry.py`
- `virtuoso/reviewers/cli.py`
- `virtuoso/storage/advisory_review_store.py`
- `config/reviewers.json`
- `tests/test_advisory_reviewer.py`
- `docs/decisions/0017-advisory-reviewer.md`
- `ADVISORY_REVIEWER_IMPLEMENTATION_REPORT.md`

## 3. Files modified

`ARCHITECTURE.md`, agent/authorization configuration, bootstrap/settings,
authorization/events/models/task service/workspace boundary, review storage,
Git worktree inspection, ProcessRunner, analyzer CLI, Web/Telegram gateways, and
process tests were extended without changing existing business lifecycles.

## 4. Reviewer architecture

The flow is snapshot → bounded evidence → explicit advisory reviewer → immutable
suggestion → human decision. Reviewer configuration/adapter/storage are separate
from coding-agent execution and human `ReviewStore` authority.

## 5. Reviewer port

`AdvisoryReviewer.review(AdvisoryReviewContext) -> ReviewSuggestion` is a
vendor-neutral core port. Infrastructure builds argv; core contains no vendor
CLI/API details.

## 6. Review suggestion schema

Schema v1 records suggestion/task/workspace IDs, exact snapshot, reviewer and
version, generated/failed status, advisory verdict/confidence/summary/findings,
creation time, source fingerprint, event ID, and bounded failure reason.

## 7. Suggestion lifecycle

Source records are append-created as `generated` or `failed`. Fresh/stale is a
derived view based on current review generation and snapshot. Multiple records
remain chronological; no suggestion is overwritten or voted on.

## 8. Verdict model

Closed values are `looks_good`, `needs_changes`, `high_risk`, and `uncertain`.
Human lifecycle terms such as accepted/rejected are intentionally absent.

## 9. Finding schema

Findings carry unique ID, closed severity/category, optional safe relative file
and complete line range, bounded title/message, and bounded suggested action.

## 10. Structured output contract

One schema-v1 JSON object is accepted. Unknown fields/taxonomy, duplicate IDs,
unsafe paths, invalid ranges/confidence, excessive finding count, oversized
content, and invalid JSON fail the advisory record without human state mutation.

## 11. Reviewer configuration

`config/reviewers.json` is independent, strict, empty, and disabled by default.
Definitions include reviewer/agent identities, adapter, argv placeholder,
timeout/version, and finding/summary/patch bounds. Environment override:
`VIRTUOSO_REVIEWER_CONFIG`.

## 12. Reviewer adapter model

The generic CLI adapter uses one explicit `{prompt}` argument, `ProcessRunner`,
no shell, configured timeout, bounded stdout/stderr, strict parser, and the
redaction port. No vendor command is hard-coded or enabled.

## 13. Review input/evidence

Input is bounded task Markdown, exact base-to-snapshot patch, changed files,
validation status/check summaries, and bounded conventions. It excludes live
dirty state, unrelated repository content/history, authorization config, env,
credentials, and tokens.

## 14. Snapshot binding

Advisory execution requires snapshot metadata, review linkage, and workspace HEAD
equal to the snapshot. Source fingerprints and human decision link checks prevent
old evidence from being treated as current.

## 15. Validation context

Validation ID, status, summary, checks, and diff-truncation state are visible to
the reviewer. Advisory output cannot change validation status. Failed validation
does not conceptually grant or remove human review authority.

## 16. Context redaction

`ContextRedactor` is shared by analyzer/reviewer adapters. The conservative
implementation redacts common API-key/token/password/secret fields and bounds
text/mappings. Structured known-source exclusion remains the primary defense.

## 17. Self-review policy

Implementing agent key equal to reviewer agent key yields
`self_review_forbidden` before process invocation. There is no override.

## 18. Cross-agent review

An explicit operator-selected reviewer must be enabled, available, declare agent
task capability `review.suggest`, and differ from the implementer. Automatic
reviewer routing is absent.

## 19. Human decision boundary

Only existing human ReviewStore actions produce Accept/Rework/Reject. A current
suggestion ID may be linked as evidence, but reviewer principal, capability,
event, lifecycle mutation, and reason remain human-controlled.

## 20. Accept semantics

Human Accept retains validation/fingerprint/snapshot preconditions. It may accept
an AI `needs_changes` verdict and does not automatically create a publish
proposal. AI `looks_good` never accepts by itself.

## 21. Rework semantics

Human Rework may link advisory evidence and explicitly confirm reason. It requeues
through the existing flow, creates a new generation/worktree on execution, and
leaves old suggestions stale and durable. AI output never requeues automatically.

## 22. Reject semantics

Human Reject remains an explicit authorized action. `high_risk` never rejects
automatically, and reviewer records remain inspectable history.

## 23. Failure isolation

Unavailable, timeout, nonzero exit, output overflow, invalid JSON, and schema
errors produce durable failed suggestions/events. Human review remains usable;
there is no automatic retry.

## 24. Process output bounding

`ProcessRunner` now concurrently drains both pipes, retains only optional byte
limits, terminates on overflow, and returns `output_limit`. Timeout, cancel,
tracking, unavailable, and unlimited legacy semantics remain covered. Huge
stdout/stderr and no-deadlock behavior are tested.

## 25. Orphan decision reconciliation

Append-before-link requirement decisions with exact non-authoritative metadata
are exposed as `advisory_orphan_decision`. Human reviews linking a missing
suggestion become `advisory_review_link`. Neither path guesses, repairs, deletes,
or rewrites history.

## 26. Authorization

New project-scoped capabilities are `review.advisory.read` and
`review.advisory.run`. Service enforcement is authoritative. Agent principals
are hard-denied run/decide/publish/cleanup boundaries; agent task capability
`review.suggest` is only reviewer eligibility.

## 27. Audit/events

`review.advisory_started`, `.generated`, and `.failed` carry bounded identities,
snapshot, verdict/count/status, principal, and stable terminal suggestion event
ID. Durable suggestion state plus audit is used; no authoritative-business
outbox semantics are claimed.

## 28. Web changes

Dashboard adds registry-driven Run Advisory Review controls and escaped AI Review
Suggestions with verdict/confidence/findings/freshness. Human decision forms may
link the latest fresh evidence and still require separate buttons/confirmation.
Crafted POSTs receive service-level authorization.

## 29. Telegram/CLI changes

Telegram remains read-only for AI review and shows the latest authorized summary
in status/review output. No advisory mutation command or new CLI command was
added.

## 30. Tests added

Eleven reviewer-boundary tests cover schema/config, advisory-only verdicts,
self/cross review, snapshot/freshness, multiple suggestions, failure isolation,
redaction/output limits, human authority, rework generation, authorization,
routing isolation, Web escaping, Telegram visibility, and orphan issues. Three
ProcessRunner tests cover bounded streaming, dual-pipe drain, and invalid limits.

## 31. Full test results

`python3 -m unittest discover -s tests -v`: **238 run, 237 passed, 1 skipped**.
The single skip is the pre-existing loopback socket smoke unavailable in the
sandbox; all other tests passed.

## 32. Rework smoke

Real temporary Git repo: Codex implementation → validation → snapshot → Claude
structured `looks_good` → human Rework → queued generation → second isolated
worktree. Old suggestion/history preserved and stale. **PASS**.

## 33. Accept smoke

Real temporary Git repo: Codex implementation → validation → snapshot → Claude
advisory → human Accept. Review is accepted by operator identity, suggestion is
linked as evidence, and publish proposal remains absent. **PASS**.

## 34. Git commits

- `4c55ad9 fix: bound advisory process output and context`
- `79e196a feat: add structured advisory reviewer contract`
- `ebf3475 feat: enforce human-authoritative advisory review`
- `b6c1ffb test: verify human authority over advisory findings`
- `docs: define advisory reviewer boundary` (this documentation commit)

## 35. Backward compatibility

Reviewer config is opt-in; existing projects/tasks have no required directory or
migration. Missing new ReviewRecord link reads as `None`. Existing analyzer,
worktree, validation, review, publish, authorization, cleanup, routing,
supervisor, outbox, and gateway tests pass.

## 36. Remaining risks

The conservative redactor is not a comprehensive secret scanner. Generic CLI
reviewers depend on operator-verified local noninteractive argv. Advisory records
have no dedicated cleanup/retention category. Audit append can still fail as a
noncritical handler even though the suggestion record is durable.

## 37. Deliberately not implemented

No auto review invocation, auto Accept/Rework/Reject, publish/merge/push,
self-review override, reviewer routing/fallback/voting, code execution by
reviewer, planner/DAG/decomposition, collaboration, remote/distributed workers,
database/broker, embeddings, learned score, or reviewer cleanup scheduler.

## 38. NEXT_FIXES

- Add a provider-contract verification harness for each configured reviewer argv.
- Add durable audit-delivery outbox only if advisory audit becomes operationally critical.
- Improve read APIs with pagination for large advisory histories.

## 39. NEXT_ARCHITECTURE

- Define optional deterministic reviewer-selection policy with separation constraints.
- Version reviewer context composition independently from output schema.
- Integrate advisory evidence into explicit retention planning without auto-delete.

## 40. NEXT_FEATURES

- Side-by-side comparison for multiple reviewer suggestions.
- Read-only file/line navigation into commit-based diff evidence.
- Operator-selectable finding inclusion when composing rework feedback.
