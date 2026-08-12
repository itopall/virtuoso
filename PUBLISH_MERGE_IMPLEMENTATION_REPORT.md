# PUBLISH MERGE IMPLEMENTATION REPORT

## 1. Summary

Virtuoso now has a local, explicit, conflict-aware publish boundary:

```text
Accepted snapshot → Proposal → Preflight → Integration validation
                  → Operator authorization → Merge → Published
```

Review acceptance never starts preflight or merge. Preflight and validation do
not move the target. Only a `ready` proposal plus explicit operator action and a
fresh target can mutate the local target branch.

## 2. Files added

- `virtuoso/core/publish.py`
- `virtuoso/storage/publish_store.py`
- `virtuoso/vcs/publish.py`
- `tests/test_publish.py`
- `docs/decisions/0011-publish-merge-boundary.md`
- `PUBLISH_MERGE_IMPLEMENTATION_REPORT.md`

## 3. Files modified

- `ARCHITECTURE.md`
- `virtuoso/bootstrap.py`
- `virtuoso/configuration.py`
- `virtuoso/core/events.py`
- `virtuoso/core/models.py`
- `virtuoso/core/outbox.py`
- `virtuoso/core/task_service.py`
- `virtuoso/core/validation.py`
- `virtuoso/gateways/telegram.py`
- `virtuoso/gateways/web.py`
- `virtuoso/storage/review_store.py`
- `virtuoso/vcs/base.py`

## 4. Publish architecture

`PublishService` owns proposal, preflight, integration validation,
authorization, publication, cancellation, and reconciliation. `PublishVCS` is a
typed core port. `GitPublishManager` alone owns Git argv, worktree mechanics,
merge creation, target movement, and graph proof.

## 5. Publish record schema

`PublishRecord` schema v1 includes publish/task/workspace/review identity, exact
snapshot, source/target branch, base, lifecycle timestamps, authorization,
preflight summary, integration validation, expected/before/after target heads,
merge commit, failure, stable terminal event ID, and typed integration workspace
metadata. Source, review, workspace, and target are immutable after creation.

Records live at:

```text
.ai/tasks/<task-id>/publishes/<publish-id>.json
```

## 6. Publish lifecycle

The state machine is:

```text
proposed → checking → ready → authorized → published
              ├── conflicted
              ├── validation_failed
              └── failed
```

Retryable nonterminal results may re-enter `checking`; applicable records may be
cancelled. Published records are terminal.

## 7. Proposal semantics

Proposal creation is explicit and does not run merge. It requires accepted
review, exact snapshot, passed linked validation, matching snapshot fingerprint,
verified source branch history, and a valid allowed local target.

## 8. Target branch policy

Default target is the canonical attached branch, with no `main`/`master`
hard-code. `VIRTUOSO_PUBLISH_TARGETS` optionally supplies an exact allowlist;
otherwise only the canonical current branch is allowed. Revision expressions,
remote-style names, `refs/*`, invalid refs, and missing branches are rejected.

## 9. Dirty target policy

Canonical staged, unstaged, or untracked user-code changes block preflight and
publication as `publish_target_dirty`. `.ai` coordination state is excluded.
Virtuoso never stashes, resets, cleans, or overwrites those user changes.

## 10. Integration workspace

Detached integration worktrees start at the exact observed target head under
`VIRTUOSO_INTEGRATION_ROOT` (default
`<projects-root>/.virtuoso/integration`). They are separate from task worktrees
and always preserved in this release.

## 11. Conflict detection

Git performs `--no-commit --no-ff` merge preflight inside the detached
integration worktree. Conflicted file names are persisted; raw Git output and
conflict bodies are not. Conflict sets status `conflicted`, preserves the
workspace, and leaves canonical files/ref unchanged. No resolver exists.

## 12. Integration validation

The existing `ValidationPipeline`, validation profile, `ProcessRunner`, bounded
summary, and `ValidationStore` are reused with integration cwd. Each run is a new
record with `purpose=integration` and `publish_id`. A pre/post fingerprint blocks
unexpected mutation. Only a clean merge and passed unchanged validation become
`ready`.

## 13. Target freshness

Preflight records `expected_target_head`. Publication rereads the target under
the repository lock. A mismatch becomes `publish_target_stale`; no rebase,
automatic retry, or implicit re-preflight occurs.

## 14. Authorization

Authorization is persisted before merge with operator and timestamp. The Web
publish POST supplies the operator identity. Reviewer/coding-agent acceptance is
not authorization. An authorized crash state never causes automatic merge.

## 15. Merge strategy

Every publication creates an explicit two-parent merge commit, even when the
snapshot is fast-forwardable. Parents are target-before then accepted snapshot.
This preserves provenance and a future revert reference. A checked-out canonical
target advances only by `--ff-only` to the proven commit; a non-checked-out local
target uses compare-and-swap ref update. A target checked out in another
worktree is blocked.

## 16. Git locking

Publish, task worktree creation, and snapshot operations share the repository's
`virtuoso-worktrees.lock`. This serializes common Git metadata mutations per
repository while leaving different repositories independent.

## 17. Publish idempotence

Published calls return the recorded result. Authorized calls first reconcile.
An exact merge commit left in the integration worktree after a crash is reused
and target advancement resumes only on another explicit operator publish action;
no second merge commit is produced.

## 18. Crash recovery

- Before merge: `authorized` remains and no automatic merge runs.
- After integration commit but before target move: an explicit repeated publish
  verifies subject and exact parents, then safely advances the still-fresh target.
- After target move but before record finalization: reconciliation requires exact
  subject, parents, integration HEAD, and target HEAD before marking published.
- Ambiguous graph state becomes `publish_reconciliation_uncertain`.

## 19. Review/snapshot traceability

Review records now carry `validation_id` and snapshot fingerprint. Publish links
the accepted review and workspace, and stores the exact immutable snapshot. The
published merge's second parent is that snapshot.

## 20. Manual revalidation

Pending unsnapshotted reviews can run `Revalidate`. It creates a new validation
record, updates the pending review/workspace link, and preserves all prior
validation history. Finalized or snapshotted reviews reject revalidation.

## 21. Events/outbox

Decision events cover proposed, preflight passed, conflicted, validation failed,
ready, authorized, completed, and failed. Terminal records have stable event IDs.
Missing terminal outbox entries rebuild from publish history, delivery remains
retryable, and audit JSONL remains event-ID deduplicated.

## 22. Web changes

Task rows display review/snapshot, target, expected head, publish state,
integration validation, bounded diff statistics, conflicts, reason, and merge
commit. Proposal, preflight/re-preflight, revalidate, and publish are POST-only.
Publish is rendered only for `ready` and uses browser confirmation. Dynamic
values are HTML-escaped.

## 23. Telegram changes

Telegram adds read-only `/publishstatus <task-id>`. It deliberately has no
proposal, preflight, authorization, or publish mutation command.

## 24. Tests added

Twelve real-Git publish tests cover proposal preconditions, default/ref policy,
clean publication, pre-authorization immutability, explicit authorization,
idempotence, dirty target, conflict preservation, stale target, integration
validation failure, parallel ready proposals, crash windows, manual revalidation,
outbox/audit dedupe, traceability, and Web safety.

## 25. Full test results

```text
Ran 170 tests in 33.200s
OK (skipped=1)
```

The single pre-existing skip is the sandbox-disallowed loopback socket test.

## 26. Clean publish smoke

PASS. A real temporary Git repository traversed task execution, validation,
snapshot, acceptance, durable proposal, isolated preflight, integration
validation, explicit publish, two-parent merge, delivered outbox, unique audit,
and preserved task/workspace/review history.

## 27. Conflict smoke

PASS. Divergent edits to the same line produced `conflicted`, preserved the
integration worktree/conflict file list, and left target HEAD and canonical file
content unchanged.

## 28. Git commits

```text
f0b92cc feat: add durable publish proposal lifecycle
1d1686e feat: add isolated publish preflight and authorization
56dfb46 feat: expose publish controls and conflict visibility
bb1a69f test: verify publish safety and crash recovery
c58a7fc docs: define publish merge boundary
84edaeb fix: resume proven merge commit after publish crash
98626aa docs: add publish merge implementation report
297cc27 fix: distinguish accepted review from publish readiness
```

The final report-only normalization commit follows this self-referential list.

## 29. Backward compatibility

Tasks without publishes remain normal; publish directories are lazy. Typed model
readers ignore unknown fields and new review/validation fields have defaults.
Shared workspace mode remains supported but has no publish service because safe
publish requires the worktree/validation infrastructure. Existing 158 tests
continue to pass.

## 30. Remaining risks

- Integration worktrees grow without retention until an operator cleanup design
  is introduced.
- Web operator identity is currently the local fixed `web-operator`; multi-user
  authentication is outside this release.
- Nonstandard Git implementations are represented by a port but only local Git
  is implemented and exercised.
- External processes that ignore Virtuoso's lock can still mutate Git between
  observations; compare-and-swap/freshness checks fail closed at target update.

## 31. Deliberately not implemented

No automatic merge after review, AI authorization, conflict resolution, force,
reset, stash, clean, push, GitHub PR, remote integration, automatic rollback,
revert endpoint, cleanup/retention, planner, DAG, reviewer agent, distributed
worker, broker, database, or orchestration platform was added.

## 32. NEXT_FIXES

- Add an operator-facing durable issue view dedicated to ambiguous reconciliation
  with direct links to the preserved integration workspace.
- Add tests for a target branch checked out in a second user-managed worktree.
- Add explicit cancellation buttons/API coverage if operators use cancellation.

## 33. NEXT_ARCHITECTURE

- Design an authenticated operator principal/capability boundary for publication.
- Design explicit, auditable integration-worktree retention and cleanup without
  weakening preserve-first crash/conflict behavior.
- Define a separately authorized local revert proposal based on `merge_commit`.

## 34. NEXT_FEATURES

- Rich publish detail page with changed-file navigation and validation checks.
- Operator-assisted conflict rework handoff that creates a new task generation,
  never edits the existing publish proposal.
- Remote publication/PR support only behind a future, separate authorization and
  protected-branch policy boundary.
