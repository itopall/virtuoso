# PLANNER DAG IMPLEMENTATION REPORT

## 1. Summary

Round 14 adds a project-local advisory planning boundary, human-approved and
versioned DAG records, explicit activation, deterministic review-gated node
scheduling, and isolated composition of accepted dependency snapshots. Planner
confidence never creates tasks. Review acceptance releases dependents; plan
completion never publishes or changes canonical main.

## 2. Files added

- `config/planners.json`
- `virtuoso/core/planning.py`
- `virtuoso/core/plan_service.py`
- `virtuoso/planners/__init__.py`
- `virtuoso/planners/cli.py`
- `virtuoso/planners/registry.py`
- `virtuoso/storage/plan_store.py`
- `tests/test_planner_dag.py`
- `docs/decisions/0018-advisory-planner-task-dag.md`
- `PLANNER_DAG_IMPLEMENTATION_REPORT.md`

## 3. Files modified

- `ARCHITECTURE.md`
- `config/authorization.json`
- `virtuoso/bootstrap.py`
- `virtuoso/configuration.py`
- `virtuoso/core/advisory_review.py`
- `virtuoso/core/authorization.py`
- `virtuoso/core/models.py`
- `virtuoso/core/outbox.py`
- `virtuoso/core/supervisor.py`
- `virtuoso/core/task_service.py`
- `virtuoso/core/workspaces.py`
- `virtuoso/gateways/telegram.py`
- `virtuoso/gateways/web.py`
- `virtuoso/storage/authorization_policy.py`
- `virtuoso/storage/task_store.py`
- `virtuoso/vcs/worktree.py`

## 4. Goal architecture

`Goal` is distinct from `Task`. It stores stable goal identity, project,
operator-authored title/description, creator principal, timestamps, and derived
status under `.ai/goals/<goal-id>/`.

## 5. Planner port

`AdvisoryPlanner.plan(PlannerContext) -> PlanProposal` is vendor-neutral. The
configured CLI adapter uses the existing argv-only bounded `ProcessRunner` and
shared context redactor; it has no worktree or code-execution access.

## 6. Plan proposal schema

`PlanProposal` records schema version, internal plan/goal IDs, project,
planner/version, advisory status, bounded summary, typed nodes/edges,
confidence, source fingerprint, context version, timestamp, event ID, and
bounded failure reason.

## 7. Plan output contract

Schema v1 is strict JSON. It accepts only summary, confidence, bounded node
definitions, and completion edges. Unknown fields/capabilities/agents, duplicate
keys/edges, invalid IDs, cycles, self-edges, missing nodes, oversized data, and
invalid confidence are rejected before task mutation.

## 8. Plan lifecycle

Generated and failed proposals are append-only advisory records. Generated
proposals can receive exactly one approved, modified, or rejected human
decision. Confidence 1.0 has no state-changing effect.

## 9. Plan approval

Approval is service-authorized and creates an immutable approved version but no
task. Explicit `activate_plan` is the separate materialization/execution
boundary.

## 10. Plan modification

Modify & Approve sends edited schema-v1 JSON through the same strict parser and
DAG validator. The original proposal is preserved unchanged; the approved
version records the human result and identity.

## 11. Plan versioning

Approved versions have internal IDs, monotonic version numbers, parent links,
source proposal, decision principal/reason, approval time, and stable event ID.
An approved/active version must settle before a later approval.

## 12. DAG node schema

Nodes use internal UUID IDs plus human-readable validated keys, title,
description, required/preferred typed agent capabilities, `auto` or explicit
requested agent, and bounded metadata/review/publish flags. Planner node
requirements become approved explicit task metadata only after human approval.

## 13. DAG edge schema

The first release supports one typed edge: completion dependency. The edge
stores exact source and target internal node IDs.

## 14. DAG validation

A deterministic topological validation rejects unknown endpoints, duplicate
edges, self-edges, and cycles. Node and edge count limits keep scheduling and UI
bounded.

## 15. Node materialization

Activation materializes all nodes for visibility using deterministic task IDs.
Dependency-waiting nodes remain blocked outside the supervisor queue; root-ready
nodes are released. Durable version/node/task links make repeated activation
idempotent and reconcile the task-created-before-link crash window exactly.

## 16. Scheduler architecture

The deterministic scheduler reads only approved DAG, task state, and human
ReviewRecords. It releases ready tasks, propagates terminal blocks, and derives
plan status. It does not plan, resolve requirements, route agents, review, or
publish.

## 17. Dependency readiness

A node is ready only when every incoming dependency is human-review accepted.
Supervisor reconciliation occurs before queued claims, preventing a dependent
from racing ahead of its gate.

## 18. Review-gated dependencies

Execution success, validation pass, and snapshot creation are insufficient.
Only `ReviewStatus.ACCEPTED` with a snapshot satisfies an edge. Pending review
and rework keep dependents waiting; rejection/failure blocks them.

## 19. Dependency snapshot composition

Before downstream execution, all transitive accepted snapshots are applied in a
new isolated worktree based on canonical HEAD. Git applies exact commits without
committing each one, then creates one synthetic composed-base commit. Canonical
files and refs remain unchanged.

## 20. Composed base model

Workspace metadata records dependency snapshots, stable composition order,
synthetic composed-base commit, and bounded conflict filenames. The downstream
workspace base revision is the composed commit, so its later diff/snapshot
represents only downstream work.

## 21. Multiple dependency ordering

Snapshots are ordered topologically. Independent nodes use stable internal
node-ID order, so repeated composition of the same approved graph is
deterministic.

## 22. Dependency conflict semantics

A composition conflict prevents agent invocation, marks the downstream task and
plan blocked, preserves the isolated worktree, and leaves canonical state
untouched. There is no automatic resolution, rebase, reset, clean, or retry.

## 23. Retry/rework interaction

Rework keeps dependents waiting. A later generation must execute, validate,
snapshot, and receive human acceptance; dependency resolution then selects its
latest accepted snapshot. No planner call is triggered automatically.

## 24. Reject/block propagation

Rejected, permanently failed, blocked, or dependency-conflicted upstream nodes
produce visible `dependency_blocked` downstream state and a blocked plan. Tasks
are not deleted or skipped, and no automatic re-plan occurs.

## 25. Parallel root execution

Independent roots are simultaneously queued and continue through the existing
`MAX_PARALLEL_TASKS` supervisor bound in distinct worktrees. No new global
scheduler or worker pool was introduced.

## 26. Plan completion

Plan execution completes only when every node has a human-accepted review. This
is review-approved DAG completion, not publication.

## 27. Re-plan semantics

Re-plan is another explicit advisory proposal and human decision. Old proposal,
version, task, workspace, review, and link records remain immutable. Active
versions cannot be silently superseded.

## 28. Authorization

New project-scoped capabilities are `plan.read`, `plan.generate`, `plan.decide`,
and `plan.execute`. Agent principals are hard-denied decision and activation,
even under policy misconfiguration. Web and service share the same authority.

## 29. Audit/events/outbox

Planning emits bounded generated/failed/approved/modified/rejected/activated/
completed/blocked events. Approved/modified and completed/blocked authoritative
events use stable durable outbox IDs; restart reconciliation rebuilds missing
records without duplicate audit delivery.

## 30. Web changes

The dashboard adds Goals / Human-approved Task DAGs, planner selection, escaped
proposal/node/status tables, Approve, Modify & Approve, Reject, and separately
confirmed Activate. All mutations are POST-only and capability-gated.

## 31. Telegram/CLI changes

Telegram adds read-only `/planstatus <goal-id>` with version, execution, node,
dependency, task, and state summaries. No Telegram or CLI planning mutation was
added.

## 32. Crash reconciliation

Deterministic node task IDs let activation restore an exact missing link after a
task-create/link-write crash; a mismatched task fails closed. Repeated activation
creates no duplicate tasks. Durable plan event IDs support outbox rebuild.

## 33. Tests added

Thirteen planner/DAG tests cover strict output and cycles, confidence isolation,
reject/no-task behavior, human modification, idempotent activation, link crash
reconciliation, review gating, rework, rejection propagation, parallel roots,
composed bases, dependency conflict, canonical immutability, authorization,
outbox rebuild, Web escaping/routes, Telegram read-only visibility, and context
versioning.

## 34. Full test results

`python3 -m unittest discover -s tests -v`: **251 run, OK, 1 skipped**. The skip is
the pre-existing loopback socket smoke disallowed by the current sandbox. All
test gates run before logical commits passed.

## 35. Simple DAG smoke

Real temporary Git repository: A ran, validated, snapshotted, and required human
acceptance before B queued. B received A's accepted snapshot in its composed
base, completed review, and the plan completed. Canonical HEAD remained fixed.
PASS.

## 36. Parallel DAG smoke

Real temporary Git repository: independent A and B roots became ready together;
after separate human acceptance, C received both snapshots in a deterministic
composed base and completed. Distinct workspaces and canonical immutability were
verified. PASS.

## 37. Conflict DAG smoke

Real temporary Git repository: accepted A and B snapshots changed the same
content incompatibly. C was not invoked, its isolated workspace was preserved,
the plan became blocked, and canonical HEAD did not move. PASS.

## 38. Git commits

- `3c772c6 feat: add goal and advisory planner contract`
- `6240795 feat: add review-gated dependency scheduler`
- `7724974 feat: expose human-approved plan controls`
- `fdb82d4 test: verify DAG gating and dependency composition`
- `6b54050 docs: define advisory planner DAG boundary`
- Final report commit follows this record.

## 39. Backward compatibility

Projects without goals/plans and tasks without plan linkage remain readable and
unchanged. New task/workspace fields use safe defaults. Existing direct task,
routing, validation, review, publish, authorization, cleanup, supervisor, and
outbox paths passed the full suite. Planner configuration is optional and
disabled by default.

## 40. Remaining risks

- Composed snapshots can reveal semantic conflicts only during validation, even
  when Git composition is textually clean.
- Local synthetic commits and preserved worktrees consume disk until explicit
  retention cleanup policy supports the new plan context.
- Web modification uses validated JSON rather than a graphical DAG editor.
- Individual publication of a downstream snapshot containing dependency history
  needs explicit plan-level integration semantics.

## 41. Deliberately not implemented

Automatic approval/activation/review/publish/re-plan, recursive planning,
planner voting, learned scheduling, automatic conflict resolution, remote or
distributed workers, databases, brokers, Redis/Kafka/Celery, Kubernetes,
automatic cleanup, and plan-level publish were not implemented.

## 42. NEXT_FIXES

- Add a focused corrupted-plan quarantine UI and acknowledgement workflow.
- Add stronger semantic validation profiles for composed multi-node states.
- Improve compact code formatting in planning stores/services without changing
  persisted contracts.

## 43. NEXT_ARCHITECTURE

- Design a plan-level integration/publish proposal that names the complete
  accepted DAG snapshot set and retains existing target-freshness authorization.
- Extend retention policy categories for completed/blocked plan composed bases.
- Define explicit plan cancellation/supersession behavior for settled but
  partially reviewed versions.

## 44. NEXT_FEATURES

- Graphical read-only DAG visualization and safer form-based node/edge editing.
- Operator-driven plan comparison between immutable versions.
- Optional plan-level validation summary across accepted node snapshots.
