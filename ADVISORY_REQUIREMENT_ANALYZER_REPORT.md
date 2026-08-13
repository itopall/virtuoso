# ADVISORY REQUIREMENT ANALYZER REPORT

## 1. Summary

Virtuoso now supports optional natural-language requirement analysis as
strictly advisory input. Analyzer output is durable and reviewable but cannot
alter routing until an authorized operator explicitly accepts or modifies it.

## 2. Files added

- `config/analyzers.json`
- `virtuoso/core/analyzer.py`
- `virtuoso/analyzers/__init__.py`
- `virtuoso/analyzers/cli.py`
- `virtuoso/analyzers/registry.py`
- `virtuoso/storage/suggestion_store.py`
- `tests/test_advisory_analyzer.py`
- `docs/decisions/0016-advisory-requirement-analyzer.md`
- `ADVISORY_REQUIREMENT_ANALYZER_REPORT.md`

## 3. Files modified

- `config/authorization.json`
- `virtuoso/bootstrap.py`
- `virtuoso/configuration.py`
- `virtuoso/core/authorization.py`
- `virtuoso/core/events.py`
- `virtuoso/core/models.py`
- `virtuoso/core/requirements.py`
- `virtuoso/core/task_service.py`
- `virtuoso/storage/authorization_policy.py`
- `virtuoso/storage/requirement_store.py`
- `virtuoso/storage/task_store.py`
- `virtuoso/gateways/web.py`
- `virtuoso/gateways/telegram.py`
- `ARCHITECTURE.md`

## 4. Analyzer architecture

Explicit operator action resolves a configured analyzer, builds bounded context,
runs advisory analysis, validates one JSON result, and persists a suggestion.
No resolver, router, worktree, coding adapter, or repository mutation is part of
analysis.

## 5. Analyzer port

`TaskRequirementAnalyzer.analyze(AnalyzerContext)` returns a typed
`RequirementSuggestion`. Core knows no vendor command or API.

## 6. Suggestion schema

The record contains suggestion/task/project IDs, analyzer and version, original
status, required/preferred capabilities, closed task kind, bounded confidence
and reason, creation time, task-source fingerprint, failure reason, and stable
event ID.

## 7. Suggestion lifecycle

Original status is `generated` or `failed`. Separate immutable decision records
yield effective `accepted`, `modified`, or `rejected`; stale/unselected generated
records display as `superseded`. No source record is overwritten.

## 8. Structured output contract

Schema v1 rejects unknown fields/capabilities, duplicates, overlapping sets,
invalid task kind, confidence outside 0–1, missing/oversized reason, invalid
JSON, and output over 16 KiB.

## 9. Analyzer configuration

`config/analyzers.json` is independent of agent routing configuration. Its safe
shipped state has no analyzer and no default. `VIRTUOSO_ANALYZER_CONFIG`
overrides the path.

## 10. Analyzer adapter model

The generic CLI adapter dynamically loads behind the core port, uses the shared
`ProcessRunner`, argv-only execution, one `{prompt}` placeholder, and a timeout
bounded to 300 seconds. No vendor argv is hard-coded.

## 11. Task/source fingerprint

SHA-256 covers task Markdown, requested agent, required/preferred capability
metadata, and exclusions. It excludes mutable runtime status.

## 12. Freshness

Decision execution rechecks source fingerprint under the task lock. Description
or metadata change makes the suggestion stale. A claimed task cannot accept any
suggestion.

## 13. Operator authorization

New project-scoped capabilities are `requirements.analyze` and
`requirements.decide`. Service methods require principals. Agent principals are
hard-denied both; manual Web requests receive 403.

## 14. Accept semantics

Exact accept applies the suggestion's typed required/preferred sets, stores
operator identity, and links suggestion plus decision IDs. Confidence alone has
no effect.

## 15. Modify semantics

Modify-and-accept validates operator selections against the closed capability
registry and stores them only in the decision/task metadata. Original analyzer
output remains unchanged.

## 16. Reject semantics

Reject creates a durable principal-attributed decision without changing task
requirements, resolution, routing, workspace, or task status.

## 17. Requirement provenance

Accepted resolution sources include `accepted_advisory:<suggestion-id>` and an
explicit advisory marker, preserving the full suggestion-to-routing chain.

## 18. Composition version

New and legacy-readable resolutions use `composition_version: 1`, identifying
the deterministic default/policy/metadata/advisory composition contract.

## 19. Resolver integration

Accepted advisory values become pre-claim task metadata. Project-required
invariants still union during the existing deterministic resolution step.

## 20. Router isolation

`AgentRouter` was not given task text, analyzer, suggestion, confidence, or
decision logic. It still consumes only typed resolved requirements.

## 21. Failure isolation

Unavailable CLI, timeout, nonzero exit, invalid JSON, and invalid schema produce
bounded failed suggestions. Tasks remain queued and execute normally using
existing deterministic inputs. There is no automatic retry.

## 22. Audit/events

Generated, failed, accepted, modified, and rejected events carry stable IDs,
bounded reason/metadata, and principal identity for requests/decisions. Durable
records are authoritative, so terminal outbox delivery was not added.

## 23. Web changes

The dashboard lists suggestions, status, analyzer/version, capabilities, task
kind, confidence, reason, and operator. Authorized queued tasks expose Analyze,
Accept Exact, registry-driven Modify & Accept, Reject, and non-persisting preview
actions. All mutations are POST and dynamic text is escaped.

## 24. Telegram/CLI changes

Telegram task status shows the latest advisory status, task kind, and confidence
read-only. No Telegram mutation or new CLI command was added.

## 25. Tests added

Eleven tests cover strict JSON, analyzer config, argv/timeout behavior,
confidence-one non-acceptance, immutable multiple suggestions, accept/modify/
reject, provenance/versioning, stale/claimed denial, analyzer failure isolation,
service and Web authorization, escaping, preview purity, and both smokes.

## 26. Full test results

`python3 -m unittest discover -s tests -v`: 224 tests passed; one loopback socket
smoke was skipped because the sandbox forbids binding the local test socket.
Repeated pre-commit quiet runs produced the same result.

## 27. Accepted suggestion smoke

PASS. A fake analyzer suggested `code.modify` + `test.write` with preferred
`code.debug`; operator accepted, resolution linked advisory provenance, routing
selected the eligible agent, worktree execution and validation passed, snapshot
was committed, review was accepted, and no publish proposal/merge occurred.

## 28. Rejected suggestion smoke

PASS. Operator rejected a valid suggestion; task execution resolved only the
existing `code.modify` default, with no advisory provenance or routing effect.

## 29. Git commits

- `5c9b1c9 feat: add advisory requirement analyzer contract`
- `b2dcc43 feat: add durable suggestions and operator decisions`
- `855c568 feat: expose advisory requirement controls`
- `1515e40 test: verify advisory acceptance and rejection isolation`
- `fe34697 fix: harden advisory identity and web authorization`
- `docs: define advisory requirement analysis` (this documentation commit)

## 30. Backward compatibility

Analyzer configuration is optional and disabled by default. Existing tasks lack
advisory links and read normally. Resolution records missing composition version
read as version 1. Existing deterministic routing, explicit routing, worktrees,
review, publish, authorization, cleanup, supervisor, and outbox behavior remain.

## 31. Remaining risks

CLI output is size-rejected after process capture; a future streaming process
limit could reduce memory exposure earlier. An append-before-link crash can
leave a harmless non-authoritative decision record requiring operator
inspection. Preview can differ if policy or availability changes later.

## 32. Deliberately not implemented

No automatic analysis, acceptance, routing from AI, vendor preset, prompt
keyword/regex classifier, embeddings, planner, decomposition, DAG, reviewer
agent, voting, learned routing, remote worker, distributed queue, database,
Redis, Kafka, Celery, automatic execution, Telegram mutation, or publish action
was added.

## 33. NEXT_FIXES

- Add streaming stdout byte limits to the shared process boundary.
- Surface orphan decision records as a dedicated reconciliation issue.

## 34. NEXT_ARCHITECTURE

- Define explicit analyzer-input redaction hooks before adding richer project
  context.
- Version the analyzer output schema independently if providers need extensions.

## 35. NEXT_FEATURES

- Optional vendor adapters only after verifying installed non-interactive CLI
  contracts.
- Side-by-side suggestion comparison without voting or automatic combination.
