# TASK REQUIREMENT RESOLUTION REPORT

## 1. Summary

Virtuoso now resolves task requirements through a typed, deterministic boundary
before routing. Explicit metadata, optional project policy, and the safe default
produce immutable requirement history; routing consumes only that normalized
result. No prompt analysis, AI call, or workspace mutation occurs during
resolution.

## 2. Files added

- `virtuoso/core/requirements.py`
- `virtuoso/storage/requirement_store.py`
- `virtuoso/storage/routing_policy.py`
- `tests/test_requirements.py`
- `docs/decisions/0015-task-requirement-resolution.md`
- `TASK_REQUIREMENT_RESOLUTION_REPORT.md`

## 3. Files modified

- `virtuoso/core/events.py`
- `virtuoso/core/models.py`
- `virtuoso/core/routing.py`
- `virtuoso/core/task_service.py`
- `virtuoso/storage/task_store.py`
- `virtuoso/gateways/web.py`
- `virtuoso/gateways/telegram.py`
- `orchestrator.py`
- `tests/test_gateways.py`
- `ARCHITECTURE.md`

## 4. Requirement resolver architecture

`TaskRequirementResolver.resolve(context)` is the core port.
`CompositeTaskRequirementResolver` is the active deterministic implementation.
The supervisor sequence is claim, resolve, persist, link, route, persist, then
create the workspace and execute.

## 5. Resolved requirement schema

`ResolvedTaskRequirements` stores schema version, resolution/task/project IDs,
outer attempt, required and preferred capabilities, excluded and preferred
agents, compact sources, policy fingerprint, creation time, and stable event ID.

## 6. Requirement sources

Values are attributed to `task_metadata`, `project_policy`, or
`system_default`. Provenance is a bounded field/value/source list; task prompts
and full policy content are not recorded.

## 7. Project routing policy schema

Optional `<project>/.ai/routing.json` schema version 1 supports
`required_capabilities`, `preferred_capabilities`, `preferred_agents`, and
`excluded_agents`. Unknown fields/capabilities/agents, duplicates, invalid
types, `auto`, and preferred/excluded overlap fail closed.

## 8. Merge/precedence semantics

Required, preferred, and excluded values use stable ordered unions. Project
required values are minima; task metadata adds values. The default is applied
only when no source supplies a required capability.

## 9. Required capabilities

Project-required plus task-required capabilities are mandatory for automatic
candidates. Empty input resolves to `code.modify`.

## 10. Preferred capabilities

Project and task preferences are unioned. Each eligible matched preference adds
1000 deterministic routing points.

## 11. Preferred agents

Project-preferred eligible agents receive 101 points. The bonus beats priority
but cannot beat a preferred capability or bypass eligibility.

## 12. Excluded agents

Project and task exclusions are unioned. Project exclusion blocks automatic and
explicit selection; there is no silent override.

## 13. Resolution persistence

Records are append-created at
`.ai/tasks/<task-id>/requirements/requirement_<uuid>.json`. Retry and rework
preserve earlier records. Task state links only the latest resolution.

## 14. Policy fingerprint

A present policy is normalized and hashed with SHA-256. The fingerprint is
stored on the resolution, making policy changes between attempts visible.

## 15. Routing integration

`RoutingRequest.from_requirements()` projects the resolved model into router
input. The router does not load policy or inspect source provenance. Candidate
records expose the preferred-agent bonus and the decision links its resolution.

## 16. Retry behavior

Every new automatic retry resolves and routes again. Current policy and
availability may change the result without overwriting attempt-one history.
Explicit tasks keep their requested agent.

## 17. Rework behavior

Review rework creates a new generation/outer attempt and therefore a new
resolution and routing decision. Prior review, workspace, resolution, and
routing history remain traceable.

## 18. Routing preview

The read-only service and Web route resolve and route against current state
without creating a task, history record, workspace, audit event, or process.
It requires `task.read`.

## 19. Task requirement amendment

A `task.submit` principal may amend explicit requirements only while the task
is queued and has never been claimed. Later amendment fails with no state
mutation. Successful amendment emits `task.requirements_amended` audit data.

## 20. Crash reconciliation

Missing task links are repaired only for one exact task/project/outer-attempt
resolution and one exact routing decision referencing it. Ambiguity or failed
decisions create operator-visible issues; no record is guessed or overwritten.

## 21. Storage validation

`TaskStore` validates capabilities, exclusions, and routing mode on direct
creation and read. Invalid raw capability names or `auto` as an excluded agent
cannot enter durable task state. Malformed history uses existing issue scanning.

## 22. Audit/events

`requirements.resolved`, `requirements.failed`, and
`task.requirements_amended` carry bounded metadata without prompts. They use
local audit dispatch, not the terminal task outbox.

## 23. Web changes

The dashboard displays project policies and task resolution IDs. Read-only
policy/preview routes and a pre-claim amendment POST were added. Dynamic policy,
error, and capability values remain HTML escaped.

## 24. Telegram changes

Task status includes resolved required/preferred capabilities and the bounded
policy fingerprint. Telegram does not edit project policy or task requirements.

## 25. Tests added

Fourteen focused tests cover defaults, union/source semantics, strict policy
validation, preferences, exclusions, preview purity, amendment timing,
retry/rework history, project-failure isolation, link reconciliation, raw-store
validation, Web/Telegram visibility, and a real-Git smoke flow.

## 26. Full test results

`python3 -m unittest discover -s tests -v`: 213 tests passed; 1 loopback/socket
smoke was skipped because the execution sandbox cannot bind the required local
socket. The quiet full-suite confirmation produced the same result in 50.224s.

## 27. Smoke result

PASS. In a real temporary Git repository, project-required `test.write` merged
with task-required `code.modify`; project preference selected Claude, resolution
and routing records persisted, a distinct worktree was created only afterward,
validation passed, review remained pending, and canonical files stayed
unchanged.

## 28. Git commits

- `c485be1 feat: add task requirement resolution boundary`
- `9b48795 feat: expose project routing policy and preview`
- `f72ba12 test: verify deterministic requirement resolution`
- `docs: define task requirement resolution boundary` (documentation/report)

## 29. Backward compatibility

Projects without routing policy and tasks without resolution records remain
valid. Legacy agent configurations still receive the conservative capability
default. Existing explicit routing, auto routing, CLI flags, worktrees, review,
publish, authorization, cleanup, supervisor, and outbox behavior remain intact.

## 30. Remaining risks

Preview is advisory because policy, configuration, or executable availability
may change before claim. Project policy is loaded per resolution and has no
runtime editor. Link reconciliation intentionally leaves ambiguous append
histories for operator inspection.

## 31. Deliberately not implemented

No LLM or keyword analyzer, embeddings, planner, DAG, decomposition, reviewer
agent, learned routing, multi-agent voting, remote worker, distributed
scheduler, database, broker, policy DSL, or Telegram policy mutation was added.

## 32. NEXT_FIXES

- Add a dedicated operator view for unresolved decision-link issues.
- Add bounded policy diagnostics with line/field location where JSON parsing
  permits it.

## 33. NEXT_ARCHITECTURE

- Define a versioned composition contract before enabling any advisory analyzer.
- Consider a transaction journal if future stores require multi-record atomic
  linking beyond conservative reconciliation.

## 34. NEXT_FEATURES

- Optional reviewed project-policy editor with authorization and immutable
  change history.
- Advisory requirement suggestions that require explicit operator acceptance;
  no automatic LLM inference by default.
