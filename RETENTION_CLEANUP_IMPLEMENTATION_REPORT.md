# RETENTION CLEANUP IMPLEMENTATION REPORT

## 1. Summary

Virtuoso now has a preserve-first retention and cleanup boundary. Retention may
identify candidates, but only an immutable durable plan, explicit operator
authorization, complete freshness revalidation, and exact Git ownership proof
permit physical worktree removal. No automatic deletion, branch deletion,
force, prune, reset, clean, stash, recursive filesystem removal, or remote
mutation was introduced.

## 2. Files added

- `config/retention.json`
- `virtuoso/core/cleanup.py`
- `virtuoso/storage/cleanup_store.py`
- `virtuoso/storage/retention.py`
- `tests/test_cleanup.py`
- `docs/decisions/0013-preserve-first-retention-cleanup.md`
- `RETENTION_CLEANUP_IMPLEMENTATION_REPORT.md`

## 3. Files modified

- `config/authorization.json`
- `virtuoso/bootstrap.py`, `virtuoso/configuration.py`
- `virtuoso/core/authorization.py`, `events.py`, `models.py`, `outbox.py`
- `virtuoso/core/task_service.py`, `workspaces.py`
- `virtuoso/vcs/base.py`, `worktree.py`, `publish.py`
- `virtuoso/gateways/web.py`, `telegram.py`
- `tests/test_configuration.py`
- `ARCHITECTURE.md`

## 4. Retention architecture

Policy decides whether an artifact category can become eligible. Core discovers
candidates and freezes plans. Authorization decides who may inspect, plan, and
execute. Existing VCS managers own exact Git argv and path/ownership validation.
Durable stores retain cleanup and artifact history.

## 5. Retention policy schema

Schema version 1 requires `auto_cleanup=false` and an explicit rule for every
known task/integration category. Each rule has `eligible` and nonnegative
`min_age_seconds`. Unknown or missing categories fail startup. The shipped policy
marks every category ineligible, making indefinite preservation the default.

## 6. Cleanup candidate model

Candidates contain resource/action type, project/task/resource IDs, category,
path, branch, age, eligibility/reason, warnings, bounded size estimate, and a
freshness snapshot. Both eligible and preserved records are operator-visible.
Uncertainty never becomes eligibility.

## 7. Cleanup plan schema

Plans store schema version, `cleanup_<uuid>` ID, project, creator/timestamp,
status, immutable actions, warnings, estimated reclaim, authorizer/timestamp,
execution/result fields, and terminal event ID. Actions freeze path, branch,
resource, expected metadata/Git fingerprints, status, and per-action result.

## 8. Cleanup lifecycle

The implemented path is `ready → authorized → executed|failed`; typed `draft`
and `cancelled` states reserve controlled lifecycle extensions. Planning does
not authorize. Authorization is persisted before removal. Multi-action execution
stops at the first failure and records already completed actions honestly.

## 9. Eligibility rules

Active task/run/publish states, nonterminal workspaces, missing or corrupt
metadata, missing paths, ownership mismatch, dirty trees, insufficient age, and
disabled categories are preserved. Published task workspaces also require the
accepted review, matching snapshot, terminal publish, and merge commit. Rework,
rejected, failed, cancelled, and integration results use independent categories.

## 10. Dry-run semantics

Candidate discovery and plan creation never mutate files, refs, branches, or Git
worktree registration. Plans show exact proposed actions, preserved reasons,
warnings, ages, branches, and estimated bytes. Candidate scans do not hold the
repository Git lock.

## 11. Authorization

New capabilities are `cleanup.read`, `cleanup.plan`, `cleanup.execute`, and the
future-only `cleanup.delete_branch`. Service-level enforcement prevents gateway
bypass. Agent principals cannot plan or execute cleanup. Plans record
`created_by`; destructive authorization records `authorized_by`.

## 12. Worktree removal

Task and integration VCS implementations validate relative containment,
configured runtime root, repository root, Git common directory, exact worktree
registration, task branch or detached integration identity, HEAD, clean status,
and plan fingerprint. They then run only exact non-force `git worktree remove
<path>` under the existing repository-scoped lock.

## 13. Branch policy

Task branches are always preserved. No branch-delete action is generated or
executed. Branch name and snapshot hash remain durable after worktree removal.
The separate capability/action type is only a future contract; remote branches
are never touched.

## 14. Dirty workspace policy

Any tracked, staged, unstaged, or untracked change makes the workspace
ineligible or makes a plan stale. Cleanup blocks without stash, reset, clean,
commit, or force. Tests verify that a post-plan operator file remains unchanged.

## 15. Integration workspace policy

Published, conflicted, validation-failed, and failed integration workspaces have
separate retention categories. Checking, ready, and authorized publish states
are never eligible. The shipped policy preserves all categories, including the
most conservative conflicted case.

## 16. Plan freshness

Before a new removal, every pending action must rediscover as eligible with the
same path and expected map: task/publish/workspace status, branch, HEAD, VCS
fingerprint, metadata fingerprint, and retention policy ID. Any mismatch fails
the plan as `cleanup_plan_stale` before another destructive action starts.

## 17. Idempotence

Executing an already executed or failed plan returns the durable record and does
not invoke removal again. Per-action status is persisted after each success.
Stable terminal event IDs preserve outbox/audit deduplication.

## 18. Crash recovery

Restart reconciliation is read-only. For an authorized pending action, it may
mark removal complete only when the exact planned path is absent and Git no
longer registers that worktree. It never starts the next deletion. An entirely
reconciled plan can be finalized; ambiguity remains visible and preserved.

## 19. Durable history

Physical cleanup never deletes workspace, validation, review, publish, snapshot,
branch, or cleanup-plan records. Workspace and integration metadata retain
`cleanup_status=removed`, `removed_at`, and `cleanup_plan_id`. Old schema-v1
records load with preserve defaults.

## 20. Events/outbox

`cleanup.plan_created`, `cleanup.authorized`, `cleanup.completed`, and
`cleanup.failed` are audit/outbox events. Payloads contain principal, plan,
bounded action counts, result/reason, and reclaim totals—not raw paths or file
lists. Missing terminal outbox records rebuild from durable plans and audit
remains deduplicated.

## 21. Web changes

The dashboard adds a Retention / Cleanup section showing candidates, preserved
reasons, age, branch, estimates, and plans. Plan creation and execution are POST
only and capability-gated. Execute appears only for a nonempty ready plan and
uses browser confirmation containing action count and estimate. Server-side
authorization remains authoritative.

## 22. Telegram changes

`/cleanupstatus [project]` provides capability-checked read-only eligible,
preserved, and latest-plan summary. Telegram has no plan or execute mutation.

## 23. Tests added

Nine cleanup tests cover strict preserve config, active/path safety, published
candidate and dry run, exact task/integration removal, branch preservation,
dirty stale plans, capability separation and agent denial, idempotence, crash
reconciliation, conflict preservation, outbox rebuild/deduplication, Web POST and
confirmation, and read-only Telegram status.

## 24. Full test results

The complete standard-library suite passes:

```text
Ran 188 tests
OK (skipped=1)
```

The existing loopback-socket smoke is skipped because the sandbox denies local
socket binding. Expected audit-failure and conservative PID fixture messages are
not failures.

## 25. Cleanup smoke result

A real temporary Git repository performed task execution, validation, snapshot,
review acceptance, publish proposal/preflight/merge, plan dry run, and explicit
cleanup. Task and integration worktrees were removed; task branch, snapshot,
review, publish, merge, and main HEAD were preserved; cleanup outbox/audit was
delivered and deduplicated.

Result: PASS.

## 26. Dirty-preservation smoke result

A rejected terminal workspace was planned, then manually changed. Execution
failed closed as stale, left the physical worktree registered, and preserved the
operator file byte-for-byte.

Result: PASS.

## 27. Git commits

- `cd5cc58 feat: add authorized preserve-first cleanup boundary`
- `b65b57f docs: define preserve-first retention cleanup`
- Final report commit: `docs: add retention cleanup implementation report`

## 28. Backward compatibility

Existing workspace and integration records default to `cleanup_status=preserved`
without migration. Shared mode continues without a cleanup service. Existing
task/retry/review/publish/supervisor/outbox behavior and 179 prior tests remain
passing. Missing cleanup plan directories are created lazily.

## 29. Remaining risks

- Bounded size estimates are approximate and stop after 10,000 entries.
- Preserved empty parent directories may remain after Git removes a worktree.
- Cleanup policy reload requires process restart.
- Partial multi-action success cannot be rolled back; durable action status makes
  this visible.
- Manual deletion that exactly matches an already authorized pending action is
  reconciled as achieved state when Git registration is also absent.

## 30. Deliberately not implemented

No scheduler, background GC, automatic post-publish cleanup, branch deletion,
remote deletion, force removal, worktree prune, reset, clean, stash, automatic
issue repair, retention enforcement daemon, database, Redis/Kafka/Celery,
planner, DAG, routing, reviewer AI, or distributed workers were added.

## 31. NEXT_FIXES

- Add explicit cleanup-plan cancellation while still `ready`.
- Add operator acknowledgement/resolution metadata for runtime issues without
  repairing corrupt sources.
- Add a bounded indicator when size estimation reaches its traversal cap.

## 32. NEXT_ARCHITECTURE

- Evaluate a separately reviewed safe local branch-deletion contract with commit
  reachability and no-extra-commit proofs.
- Define policy snapshot/version migration and controlled startup reload.
- Consider per-action uncertainty issue records for richer crash operations.

## 33. NEXT_FEATURES

- Commit-based historical diff for physically removed snapshotted workspaces.
- Operator plan filters by category, age, and explicit candidate selection.
- Read-only retention trend/storage summaries without introducing automatic
  deletion.
