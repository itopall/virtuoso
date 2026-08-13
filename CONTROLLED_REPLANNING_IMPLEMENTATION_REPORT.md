# CONTROLLED REPLANNING IMPLEMENTATION REPORT

## 1. Summary

Phase 17 adds immutable plan evolution: an explicit operator request produces an
advisory re-plan, a deterministic diff explains it, human approval creates v2,
and a separate transition activates it. Accepted work is reused only with exact,
dependency-compatible provenance. No path auto-approves, auto-activates,
auto-reviews, auto-cancels, or auto-publishes.

## 2. Files added

- `virtuoso/core/plan_evolution.py`
- `tests/test_plan_evolution.py`
- `tests/test_plan_publish_evolution.py`
- `docs/decisions/0021-controlled-replanning.md`
- `CONTROLLED_REPLANNING_IMPLEMENTATION_REPORT.md`

## 3. Files modified

- `virtuoso/core/planning.py`
- `virtuoso/core/plan_service.py`
- `virtuoso/core/plan_publish.py`
- `virtuoso/core/task_service.py`
- `virtuoso/storage/plan_store.py`
- `virtuoso/planners/cli.py`
- `virtuoso/gateways/web.py`
- `ARCHITECTURE.md`

## 4. Plan evolution architecture

The durable chain is request → proposal → comparison → approved version →
transition → active execution. Each identity is separate. v1 content is never
rewritten to represent v2.

## 5. Replan request model

`PlanReplanRequest` records goal, exact source version, requesting principal,
bounded reason, timestamp, and SHA-256 source-version fingerprint in an
append-only project-local record.

## 6. Replan preconditions

The source must be the latest readable version and be approved, active, blocked,
completed, or cancelled. Creation requires `plan.decide`. Blocked/completed
status alone never invokes a planner.

## 7. Planner replan context

Planner context version 2 contains the original goal, source summary, bounded
node definitions/statuses, accepted evidence, edges, operator reason, known
capabilities/agents, routing policy, and conventions. `ContextRedactor` bounds
and redacts the prompt; repository contents, history, and secrets are absent.

## 8. Plan comparison model

`PlanComparison` durably records the source version, target proposal, four node
classes, edge changes, capability changes, agent-request changes, impact, and
accepted-protection markers.

## 9. Node lineage

Version graph IDs and logical lineage are explicit. Exact stable `node_key`
preservation carries lineage; new keys get new identities. No semantic or LLM
matching is performed.

## 10. Node diff semantics

Only title, description, required/preferred capabilities, requested agent,
review-required, and publish-required are authoritative. Runtime status,
review state, task ID, and snapshots never make a node “modified.”

## 11. Edge diff semantics

Edges are normalized as lineage pairs and independently reported as added or
removed, so dependency rewiring remains visible even when node text is unchanged.

## 12. Capability diff

Required and preferred capabilities each expose sorted added and removed sets.
Requested-agent changes are separate typed records rather than string dumps.

## 13. Impact classification

Classification is deterministic: none, low for description-only changes,
medium for ordinary structural/authority changes, and high for accepted-node
definition/removal or dependency changes around accepted work. It is advisory.

## 14. Accepted-node protection

High-impact accepted lineage changes require the POSTed human acknowledgement.
Without it, approval fails with
`accepted_node_change_acknowledgement_required`; no v2 is created.

## 15. Snapshot reuse

Reuse links v2 to the exact accepted task, review, workspace, snapshot commit,
base revision, and source version. The source task and review remain immutable
and no second execution is created.

## 16. Dependency-aware reuse

Reuse requires unchanged authoritative fields, identical dependency lineages,
reused compatible dependency snapshots, an accepted snapshot, no later rework
or rejection, and complete provenance. Activation rechecks provenance before
materialization.

## 17. Reuse/rerun/new/removed decisions

Every source/target lineage has a persisted `PlanNodeAction` and bounded reason.
Unchanged safe accepted work is `reuse`; unsafe or unfinished old work is
`rerun`; new lineage is `new`; absent lineage is `removed`.

## 18. Plan transition model

`PlanTransition` binds from/to versions, the final comparison, node actions,
creator, timestamps, acknowledgement, diagnostics, and status. Source fields
and migration actions cannot be updated after creation.

## 19. Approval semantics

Modify & Approve reparses and realigns the human graph, recalculates the final
comparison, enforces acknowledgement, creates immutable v2, and records an
approved transition. It does not supersede v1 or materialize work.

## 20. Activation semantics

`plan.execute` separately activates v2. It checks source work, revalidates reuse,
idempotently materializes/link-reconciles, supersedes v1, invalidates stale
publish work, and then marks v2 active.

## 21. Running/review-pending blocking

Running, retry-waiting, cancel-requested, and successful-but-review-pending
source nodes block activation. The transition becomes visibly blocked; no
process is killed. A later operator retry succeeds after work settles.

## 22. Superseded plan scheduler behavior

Superseded execution is never materialized or reconciled into runnable work.
Its queued/waiting tasks remain stored and are marked `plan_superseded`.

## 23. Task materialization

Rerun/new tasks use deterministic version-and-node-derived IDs. Reuse creates
only a provenance-rich v2 link to the old accepted task. Old tasks are not
mutated into v2 tasks.

## 24. Crash reconciliation

Activation safely retries task-created/link-missing and partial multi-node
materialization. Exact records reconcile; identity collision or stale reuse
fails closed. Duplicate tasks are not created.

## 25. Versioned plan integration/publish interaction

Integration validation, proposal creation, preflight, and publish verify the
bound version remains current. v2 activation supersedes all non-published v1
integration/publish records.

## 26. Published-history behavior

Already published v1 records, integration record, merge commit, target heads,
and source snapshots remain byte-for-byte unchanged when v2 is created or
activated.

## 27. DAG visualization

The bounded server-rendered goal view shows nodes, dependencies, execution and
human-review states, agent/implementer, reviewer, blocked reason, migration
action, requirements, task, snapshot, and reuse provenance. Labels remain
textual and HTML is escaped.

## 28. Version comparison UI

A version selector labels current and historical read-only plans. Dedicated
comparison pages show + added, − removed, ~ modified, = unchanged/reuse
candidates, reruns, edge changes, structured capability changes, impact, and
accepted-work warnings.

## 29. Reviewer-routing fixes

Dashboard and `/issues/reviewer-routing` expose a filtered quarantine view.
`/reviewer-routing/{project}/{task_id}/preview` returns deterministic candidate
scores and reason with `persisted=false`; it invokes no reviewer and stores no
routing decision.

## 30. Authorization

Existing capabilities remain compact: `plan.generate` proposes, `plan.decide`
requests/approves, `plan.execute` activates, and `plan.read` compares/views.
Agent principals remain hard-denied approval and activation and cannot review or
publish through this feature.

## 31. Audit/events/outbox

Durable events cover `plan.replan_requested`, `plan.comparison_created`,
`plan.transition_approved`, `plan.transition_activated`, and
`plan.transition_blocked`. Existing plan completion and publish outbox behavior
is unchanged.

## 32. Tests added

Fourteen evolution tests and two publish-evolution tests cover diff semantics,
capabilities, high-impact acknowledgement, safe/unsafe reuse, running/review
blocks, scheduler scope, idempotence, partial-materialization recovery, modify,
AI authority, HTML escaping, reviewer preview/quarantine, stale publish, and
published history.

## 33. Full test results

`python3 -m unittest discover -s tests -v`: **312 tests passed**, one existing
loopback-socket test skipped because the sandbox prohibits loopback sockets.
Baseline before changes was 296 passing tests with the same one skip.

## 34. Controlled-replan smoke

PASS: real temporary Git repo, v1 `A → B → C`, A accepted/B rejected/C blocked;
operator-requested v2 `A → D → C2`; A reused, D and C2 executed/reviewed in
dependency order, v2 completed, and no publish record appeared.

## 35. Unsafe-reuse smoke

PASS: accepted C originally depended on A; v2 added B. C was persisted as rerun,
B executed and was accepted, new C composed exact A+B snapshots, and old C
snapshot/history remained unchanged.

## 36. Activation-block smoke

PASS: v1 running work allowed proposal/comparison/approval but blocked v2
activation. After the work settled, explicit activation retry succeeded and v1
became superseded without force cancellation.

## 37. Git commits

Logical commits are recorded in repository history for the evolution core,
controlled transitions/reuse, web visibility/reviewer fix, tests, and
documentation. Exact hashes are reported in the final handoff.

## 38. Backward compatibility

Old proposal, node, task-link, execution, integration, and publish JSON remains
readable through defaults. No database or destructive migration exists. The
original v1 approve/activate path and all pre-existing tests remain valid.

## 39. Remaining risks

Filesystem records do not provide a multi-file transaction; safety relies on
deterministic identities and reconciliation. A hard crash during approval can
leave inspectable partial metadata, while activation has explicit retry
reconciliation. Large UI graphs remain intentionally capped by planner limits.

## 40. Deliberately not implemented

Automatic re-plan/approval/conflict resolution/publish/review, AI cancellation,
planner or reviewer voting, recursive loops, learned planning, force kill,
remote workers, distributed scheduling, database, Redis, Kafka, and Celery were
not added.

## 41. NEXT_FIXES

- Add a dedicated approval-record reconciler for the narrow crash window between
  version, transition, and decision file creation.
- Add explicit quarantine classification for a manually corrupted transition
  action record in the top-level dashboard summary.

## 42. NEXT_ARCHITECTURE

- Consider a small filesystem transaction journal shared by multi-record plan
  approval while retaining append-only domain records.
- Define continuation semantics when a published plan starts materially separate
  product work that may deserve a new goal instead of another version.

## 43. NEXT_FEATURES

- Add an optional printable comparison export for change-control review.
- Add keyboard navigation and compact dependency-path highlighting for the
  bounded DAG page without introducing a heavy graph framework.
