# PLAN LEVEL PUBLISH IMPLEMENTATION REPORT

## 1. Summary

Round 15 adds exact DAG snapshot composition, plan-level validation, explicit
plan publish proposal/preflight/operator merge, crash reconciliation,
preserve-first retention, safe plan cancellation, and corruption visibility.
Plan completion never publishes, and successful publish never pushes remote.

## 2. Files added

- `virtuoso/core/plan_publish.py`
- `tests/test_plan_publish.py`
- `docs/decisions/0019-plan-level-integration-publish.md`
- `PLAN_LEVEL_PUBLISH_IMPLEMENTATION_REPORT.md`

## 3. Files modified

- `ARCHITECTURE.md`, `config/authorization.json`, `config/retention.json`
- Core planning, plan service, task service, authorization, validation, cleanup,
  outbox, Web, and Telegram modules
- Plan store, retention policy, VCS base, and Git publish manager

## 4. Plan integration architecture

`PlanPublishService` is separate from node `PublishService`. It verifies a
review-complete latest plan, freezes accepted node snapshots, delegates Git
composition to the VCS port, validates the result, and orchestrates the plan
publish lifecycle without changing task publish semantics.

## 5. Integration record schema

`PlanIntegrationRecord` stores integration/goal/version/project identity,
immutable node snapshot set and order, target branch/head, workspace,
integration commit/fingerprint, validation ID, status, diff summary, timestamps,
failure reason, and stable event ID.

## 6. Accepted snapshot set

Each `PlanNodeSnapshot` stores node, task, workspace, human review, exact
snapshot, recorded base parent, and bounded contribution summary. Missing,
pending, rework, rejected, conflicting, inconsistent, or superseded inputs fail
before Git mutation.

## 7. Composition algorithm

Start a detached worktree at target HEAD; traverse nodes topologically with
stable node-ID ties; verify each snapshot's exact single parent; apply each
snapshot delta using `cherry-pick --no-commit`; create one synthetic integration
commit after every delta succeeds.

## 8. Duplicate dependency handling

Only the node snapshot commit delta relative to its recorded parent is applied.
Composed-base ancestry embedded in downstream snapshots is not traversed, so
upstream changes are present exactly once.

## 9. Integration workspace

Plan integration lives beneath the configured local integration root in a
detached worktree. Clean, conflict, failed, and published workspaces are
preserved. Canonical files and refs are untouched during composition/validation.

## 10. Integration commit

The synthetic commit has target HEAD as its only parent and represents the exact
accepted DAG state. Repeated integration with the same version, snapshot set,
target branch, and target head returns the existing durable record.

## 11. Plan validation

Existing `ValidationPipeline` runs with `purpose=plan_integration` and a committed
workspace fingerprint. Required failure or workspace mutation prevents Ready.
Optional `.ai/plan-validation.json` selects a named existing profile; missing
policy uses the default profile.

## 12. Plan publish architecture

A ready integration becomes a distinct immutable `PlanPublishRecord`. Proposal,
isolated preflight, authorization, merge, completion, and reconciliation reuse
the task publish Git safety machinery while keeping plan subject semantics.

## 13. Publish record schema

The record stores publish/goal/version/integration/project identity, source
integration commit, target, expected head, status, preflight workspace and
fingerprint, authorization identity/time, merge/target provenance, terminal
timestamps/event, and bounded failure reason.

## 14. Target policy

The existing strict branch ref validation, canonical current-branch default,
allowlist, clean canonical policy, checked-out-worktree check, and repository
lock are reused. Main/master are not hard-coded.

## 15. Freshness

Target HEAD is frozen during integration and checked at proposal, preflight, and
the locked merge operation. Advance produces `plan_publish_target_stale`; no
rebase or automatic recomposition occurs.

## 16. Conflict handling

Node delta composition and plan publish preflight are isolated. Conflict records
bounded filenames, preserves the worktree, blocks progression, and never
modifies target or resolves automatically.

## 17. Authorization

Added project-scoped `plan.publish.propose`, `plan.publish.preflight`, and
`plan.publish.execute`. Service enforcement is authoritative. Agent principals
are hard-denied all three; Web visibility is not a security boundary.

## 18. Merge strategy

The final local no-fast-forward merge commit has exactly target-before as parent
1 and plan integration commit as parent 2. Target moves atomically under the
repository lock. No force/reset/clean/stash/prune/push is used.

## 19. Crash recovery

Authorized records are reconciled from target HEAD, publish-tagged merge subject,
and exact two-parent graph. A commit-before-ref crash resumes only on explicit
Publish; a ref-before-record crash finalizes safely on restart. Ambiguity fails
visible and never creates a second merge.

## 20. Idempotence

Identical integration input returns one integration record. Repeated Publish
returns one merge commit. Stable terminal event IDs allow outbox reconstruction
without duplicate audit delivery.

## 21. Traceability

Goal → approved version → node link → task → workspace/review/snapshot → plan
integration/validation → plan publish → two-parent merge is durable and
resolvable.

## 22. Plan-level diff

Integration stores aggregate changed files, insertions, deletions, relationship,
and per-node snapshot summaries. The Web view renders bounded summaries rather
than a raw unbounded patch or blame approximation.

## 23. Web changes

Goal/DAG view adds Plan Integration, validation, Plan Publish, preflight, and
confirmed Publish controls. Plan cancellation and corruption visibility are
included. All mutations are POST-only, capability-gated, and escaped.

## 24. Telegram changes

Added read-only `/planpublishstatus <goal-id>` for integration, validation,
conflict, target, expected head, publish, and merge status. No Telegram mutation.

## 25. Retention integration

Added `completed_plan_composed_base`, `blocked_plan_composed_base`,
`plan_integration_workspace`, and `plan_integration_conflict`. Shipped rules are
ineligible/preserve. Plan integration and preflight worktrees join exact,
authorized cleanup planning only when terminal, clean, owned, and policy-aged.

## 26. Plan cancellation/supersession

Cancellation requires `plan.execute`, refuses running/cancel/retry nodes, blocks
future queued/waiting nodes, records principal/time, and retains history. New
versions supersede only settled versions; old integration records remain.

## 27. Corrupt-plan issues

Nested plan proposal/version/decision/link/execution/integration/publish scans
feed the existing quarantine issue store and Web view. Source files are neither
rewritten nor repaired automatically.

## 28. Events/outbox

Stable durable events cover `plan.integration_completed`,
`plan.integration_failed`, `plan.publish_completed`, and `plan.publish_failed`,
plus plan cancellation. Restart reconciliation rebuilds authoritative records.

## 29. Tests added

New tests cover exact composition and no duplicate replay, real conflict,
semantic validation failure, explicit authorization, stale target, idempotence,
crash-after-merge, traceability, retention preservation, cancellation,
agent denial, corruption, Web controls, and Telegram read-only status.

## 30. Full test results

`python3 -m unittest discover -s tests -v`: **288 run, OK, 1 skipped**. The skip
is the existing sandbox loopback-socket smoke.

## 31. Plan publish smoke

Real Git Goal → approved A+B→C DAG → execution/validation/human review → exact
integration → plan validation → proposal → preflight → explicit Publish advanced
target exactly once with correct parents. PASS.

## 32. Conflict smoke

Accepted independent nodes changed the same target content. Plan composition
recorded conflict, preserved the worktree, created no publish, and left canonical
HEAD unchanged. PASS.

## 33. Git commits

Logical Round 15 commits are listed in the final handoff after creation.

## 34. Backward compatibility

Existing projects without plan integrations/publishes require no migration.
Existing 251 tests and task publish, DAG scheduling, authorization, review,
cleanup, supervisor, routing, and outbox contracts remain passing.

## 35. Remaining risks

- Delta composition assumes each accepted snapshot retains its recorded single
  parent; nonstandard manually rewritten commits fail closed.
- Preserve-first integration worktrees consume disk until policy is explicitly
  enabled and cleanup authorized.
- Plan-level revert and remote delivery remain separate missing boundaries.

## 36. Deliberately not implemented

Remote/force push, PR integration, automatic publish/rebase/recomposition,
automatic conflict resolution, automatic cleanup, plan-level revert, databases,
brokers, distributed workers, and destructive Git commands were not added.

## 37. NEXT_FIXES

- Add explicit cancellation for un-authorized plan publish proposals.
- Add richer bounded diff inspection for plan integration commits.
- Normalize compact legacy planning-service formatting.

## 38. NEXT_ARCHITECTURE

- Define separately authorized remote delivery after local plan publish.
- Define plan-level revert proposal using recorded merge provenance.
- Add versioned integration-validation policy metadata/fingerprint to records.

## 39. NEXT_FEATURES

- Graph view with node contribution overlays.
- Operator comparison of integration records across plan versions.
- Read-only commit-based diff after retained worktree cleanup.
