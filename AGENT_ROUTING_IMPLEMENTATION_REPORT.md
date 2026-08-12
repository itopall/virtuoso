# AGENT ROUTING IMPLEMENTATION REPORT

## 1. Summary

Virtuoso now supports explicit agent selection and `agent=auto` through a typed,
declarative, availability-aware, deterministic router. Routing happens after an
atomic task claim and before worktree creation. Decisions are immutable local
history, explain every candidate, and never inspect task prose or call AI.

## 2. Files added

- `virtuoso/agents/capabilities.py`
- `virtuoso/core/routing.py`
- `virtuoso/storage/routing_store.py`
- `tests/test_routing.py`
- `docs/decisions/0014-agent-capability-routing.md`
- `AGENT_ROUTING_IMPLEMENTATION_REPORT.md`

## 3. Files modified

- `config/agents.json`
- `orchestrator.py`
- `virtuoso/agents/registry.py`
- `virtuoso/configuration.py`
- `virtuoso/core/events.py`
- `virtuoso/core/models.py`
- `virtuoso/core/orchestrator.py`
- `virtuoso/core/supervisor.py`
- `virtuoso/core/task_service.py`
- `virtuoso/gateways/telegram.py`
- `virtuoso/gateways/web.py`
- `virtuoso/storage/task_store.py`
- `tests/test_configuration.py`
- `tests/test_gateways.py`
- `ARCHITECTURE.md`

## 4. Agent capability model

`AgentTaskCapability` is a closed enum for coding-work suitability. It contains
the intentionally small initial taxonomy: code generation/modification/
refactoring/debugging, test writing/fixing, architecture analysis,
documentation, advisory review, and shell execution. It is not an operator
permission model.

## 5. Capability registry

The central parser rejects unknown and duplicate capability names. Agent
definitions require a non-empty typed tuple. Programmatic definitions and JSON
configuration pass the same registry validation. Typos fail fast instead of
silently making a candidate ineligible.

## 6. Agent config changes

Each shipped agent now declares conservative static capabilities and a priority
from 0 through 100. Missing capability metadata in an old schema-v1 config maps
only to `code.modify`; missing priority maps to 50. `auto` is deliberately not
an agent config entry.

## 7. Task requirement model

Task state gained backward-compatible `routing_mode`, required/preferred
capabilities, exclusions, latest selected agent, and routing decision link.
Requirements are explicit metadata. Empty submission uses only `code.modify`.
There is no prompt or keyword analysis.

## 8. Routing request

`RoutingRequest` contains task ID, project, requested agent/mode, typed required
and preferred capabilities, and validated excluded agent keys. It contains no
prompt, filesystem path, authorization grant, pricing, or learned metric.

## 9. Routing decision schema

Schema-v1 `RoutingDecision` records routing/event IDs, task/project, outer
attempt, selected agent, mode, requirements, exclusions, matched capabilities,
candidate scores/reasons, and creation time. Candidate records contain bounded
eligibility evidence rather than raw command output.

## 10. Routing architecture

The application path is:

```text
queued task → atomic claim → AgentRouter → RoutingStore
            → worktree creation → existing Orchestrator
```

Routing failure ends before worktree creation or agent execution.

## 11. Eligibility

Automatic candidates must be enabled, available/supported, not excluded, and a
superset of all required capabilities. Missing any required capability is a
hard exclusion regardless of priority.

## 12. Scoring

Eligible score is `preferred_matches * 1000 + priority`. The 0–100 priority
bound makes preferred capability count dominant. Required matches are mandatory
and therefore are not traded for points.

## 13. Deterministic tie-break

Equal scores sort by ascending stable agent key. One hundred repeated tie test
runs select the same adapter. No randomness or dictionary iteration order is an
input.

## 14. Explicit routing

Explicit selection remains authoritative. Disabled, unknown, or unavailable
selection fails safely. A declared capability mismatch is allowed only as a
visible explicit user override and is stored in the decision reason.

## 15. Automatic routing

`auto` evaluates every enabled definition against current local availability and
task metadata. No eligible candidate blocks the task with
`no_eligible_agent`; the decision retains the safe candidate summary.

## 16. Availability

The registry reuses adapter executable/version detection. Routing normalizes
absence/unsupported results and does not expose config paths. Explicitly
injected legacy test adapters without `detect()` keep their former configured-
instance behavior; config-loaded adapters still implement the base contract.

## 17. Retry routing

An automatic task is routed again after manual or supervisor retry. The tested
flow selected agent A on attempt one, observed A unavailable before retry, then
selected B while retaining both immutable decisions.

## 18. Rework routing

Review rework preserves `requested_agent=auto` and automatic mode. Its next
queued execution therefore creates a new decision; previous decision,
workspace, validation, and review records remain untouched.

## 19. Fallback interaction

Fallback remains separate from initial routing and shares the selected
attempt's workspace. The orchestrator now skips fallback definitions that do
not satisfy task-required capabilities or are unavailable. Compatible existing
fallback behavior remains covered by prior tests.

## 20. Routing persistence/history

Records are append-created at
`.ai/tasks/<task-id>/routing/routing_<uuid>.json`. Scans order records by creation
time and surface malformed files as storage issues. Task state links only the
latest record, so retries/rework never overwrite history.

## 21. Audit/events

`routing.selected` and `routing.failed` use the decision's stable event ID and
are delivered to the existing audit dispatcher. Payloads contain IDs, mode,
selected agent, required capabilities, and bounded reason—never the task prompt.
They are non-terminal decisions and intentionally do not enter the terminal
task outbox.

## 22. Web changes

The submit form provides registry-driven explicit agents plus `Auto`, with an
advanced required/preferred/excluded section. The dashboard Agents panel shows
enabled/available state, escaped version, capabilities, and priority. Task rows
show routing mode/reason. Server-side validation remains authoritative.

## 23. Telegram changes

`VIRTUOSO_TELEGRAM_DEFAULT_AGENT=auto` enables automatic submission while an
unset value preserves the registry default. `/status` now reports routing mode,
requested/selected/current agents, and the bounded decision reason. No new
destructive command was added.

## 24. CLI changes

The legacy `--agent` accepts `auto`. Repeatable `--require-capability` and
`--prefer-capability` flags feed the same router. The compatibility CLI does not
persist a unified task decision when operating directly on an arbitrary legacy
task path; the normal supervisor/service path does.

## 25. Authorization separation

Agent routing capability and principal authorization are different enum types,
registries, configuration, and services. `review.suggest` suitability does not
grant `review.decide`. Agent principals remain denied publish and cleanup
execution under the existing service-enforced authorization invariant.

## 26. Tests added

Eleven focused routing tests cover capability validation, malformed config,
required/preferred/priority selection, 100-run tie determinism, disabled/
unavailable/excluded candidates, explicit override, no-eligible blocking before
workspace, retry history, rework preservation, fallback filtering,
authorization namespace separation, CLI parsing, audit safety, and a real Git
worktree routing smoke. Gateway/config tests cover Web `Auto`, escaped registry
visibility, explicit metadata, and Telegram default configuration.

## 27. Full test results

`python3 -m unittest discover -s tests -v`:

```text
Ran 199 tests in 36.798s
OK (skipped=1)
```

The single skip is the pre-existing sandbox-only loopback socket smoke. The
controlled audit failure traceback and PID identity warning are expected
failure-path test output.

## 28. Routing smoke result

PASS. A real temporary Git project ran two automatic tasks in worktree mode.
`code.modify + test.write` selected Codex. `code.modify` with preferred
`architecture.analyze` selected Claude. Workspaces were distinct, canonical
files stayed unchanged, routing records were durable, validation passed, and
both tasks entered pending operator review.

## 29. Git commits

- `3232c34 feat: add deterministic agent capability routing`
- `c1c127f test: verify deterministic routing and fallback safety`
- Documentation and this report are committed together as the final docs commit.

## 30. Backward compatibility

Explicit/default agent submission remains the default outside Web's selectable
Auto option. Legacy task JSON loads safe routing defaults. Legacy schema-v1
agent config without capability/priority fields remains valid with conservative
defaults. Existing worktree, retry, review, publish, authorization, cleanup,
supervisor, audit, and outbox tests pass.

## 31. Remaining risks

- Capability declarations are operator-maintained claims, not verified quality.
- Availability probes are point-in-time; an executable can fail after routing.
- Explicit capability override can knowingly select an adapter outside its
  declared suitability, though the mismatch is durable and visible.
- The compatibility CLI cannot append routing history for non-unified legacy
  task files.

## 32. Deliberately not implemented

No planner, decomposition, DAG, LLM/embedding classifier, keyword heuristic,
agent voting, automatic collaboration, reviewer invocation, learned quality or
live-price optimization, internet lookup, remote/distributed workers, database,
Redis, Kafka, or Celery was added.

## 33. NEXT_FIXES

- Add a bounded availability-probe timeout/cache only if dashboard or high-rate
  task submission measurements justify it.
- Add explicit storage reconciliation for the narrow crash window between an
  append-created routing decision and its task-state link.
- Consider rejecting direct programmatic `TaskStore.create_task` routing fields
  unless they pass the same service validator.

## 34. NEXT_ARCHITECTURE

- Introduce a small `TaskRequirementResolver` port whose current implementation
  only reads typed metadata.
- Define project-local preferred/excluded-agent policy without a policy DSL.
- Decide whether fallback deserves a separate durable recovery-decision record
  while keeping it distinct from initial routing.

## 35. NEXT_FEATURES

- Read-only routing preview for operators.
- Controlled task metadata amendment before first claim.
- Historical routing summaries that remain descriptive and do not become an
  automatic learned selector.
