# PROJECT POLICY IMPLEMENTATION REPORT

## 1. Summary

Phase 22 adds a typed, immutable, project-scoped policy boundary. Policy can
only narrow existing behavior; authorization, human approval, domain state,
provenance, and hard safety invariants remain independent required gates.

## 2. Files added

- `virtuoso/core/project_policy.py`
- `virtuoso/core/project_policy_service.py`
- `virtuoso/storage/project_policy_store.py`
- `tests/test_project_policy.py`
- `docs/decisions/0026-project-policy-workflow-profiles.md`
- `PROJECT_POLICY_IMPLEMENTATION_REPORT.md`

## 3. Files modified

Authorization/configuration, planning, artifacts, delegation, routing/execution,
review, publish entry points, remote delivery, observability/replay, operation
journal, Web, and `ARCHITECTURE.md` were extended without changing existing
record authority.

## 4. Project policy architecture

Project → immutable policy definition → immutable activation → current pointer
→ system-bounded effective policy → existing domain service. The policy service
resolves governance but never performs domain actions on behalf of a principal.

## 5. Policy vs authorization

Authorization answers who. Policy answers under which project rules. Domain
services answer whether current state/provenance permits the action. All gates
must pass; no allow bypasses another denial.

## 6. Hard safety invariants

Human review/approval, immutable accepted history, frozen contexts, agent remote
and publish prohibitions, no force/direct-target push/remote merge, accepted-node
protection, settled transition, redaction, and delegation hard depth are
non-overridable.

## 7. ProjectPolicy model

The schema records ID, project, monotonically increasing version, profile,
creator/time, superseded policy, typed rules, definition fingerprint, immutable
draft status, and declared override paths.

## 8. Workflow profiles

The closed enum is `prototype`, `standard`, and `strict`. Selection is explicit;
there is no automatic or AI profile choice.

## 9. Profile definitions

Prototype reduces optional advisory friction and budgets. Standard preserves
normal explicit workflows. Strict requires advisory evidence where applicable,
cleaner validation, and tighter delegation bounds. Remote/PR remain opt-in.

## 10. Policy rule models

Frozen typed models cover planning, execution, validation, review, artifact,
delegation, replan, publish, remote delivery, and observability. No arbitrary
expression or executable policy data exists.

## 11. Effective policy resolution

`EffectiveProjectPolicy` contains fully resolved rules, value-source metadata,
legacy marker, activation identity, and runtime fingerprint.

## 12. Precedence

Hard invariants → safe defaults → selected profile → bounded overrides → system
upper bounds. Project values never exceed system feature or resource ceilings.

## 13. Override classification

Every exposed field is explicitly classified as `hard`, `system`, or
`project_overridable`. Hard and system paths are rejected at draft validation;
non-listed categories/fields are unknown.

## 14. Fail-closed validation

Unknown schema/profile/category/field, wrong type, invalid value, unknown
artifact type, conflicting agent filters, and excessive delegation depth all
reject the whole draft. Nothing is ignored or silently clamped.

## 15. Policy fingerprint

Canonical sorted JSON and SHA-256 provide deterministic definition and
system-bounded effective fingerprints. IDs/timestamps do not make equivalent
rule resolution non-deterministic.

## 16. Policy versioning

Definitions are immutable files under `.ai/policy/versions`; activations are
separate immutable files. Status history is derived, so v1 is never edited into
v2.

## 17. Draft semantics

A draft records operator intent and supports deterministic diff, but has no
runtime effect until explicit activation.

## 18. Activation semantics

Only a capable human operator may activate the next policy that exactly
supersedes current. Activation updates a current pointer after recording its
immutable activation fact.

## 19. Activation journal/recovery

`policy_activation` journal intents bind exact IDs, versions, fingerprints,
principal, and timestamps. Recovery completes provable missing activation or
pointer steps once and reports ambiguity without guessing. Ambiguous activation
records enter the existing operation quarantine and support exact authorized
forward retry after the underlying record is repaired.

## 20. Attempt policy freezing

Execution context manifests include policy ID/version/fingerprint in their own
content fingerprint. Existing attempts keep v1; contexts created after
activation use v2.

## 21. Plan policy binding

Approved plan versions store the policy identity used at human approval.
Historical versions are not rewritten when current policy changes.

## 22. Policy staleness

Plan detail derives `policy_stale` by comparing its recorded fingerprint with
current effective policy. Staleness is visibility, not automatic cancellation,
replan, invalidation, or mutation.

## 23. Policy explainability

`PolicyDecision` reports rule, effective value, source, profile, hard status,
reason, and policy identity. The Web view lists source per effective value.

## 24. Planning integration

Human approval remains mandatory. Policy narrows maximum plan nodes, future
replan availability, and whether independent ready nodes are released in
parallel while accepted-node and activation safety remain hard.

## 25. Execution integration

New executions apply attempt and project parallel ceilings before claim and
freeze policy before process launch. Running contexts cannot be changed.

## 26. Agent routing integration

Project agent allow/deny lists become exclusions before deterministic routing.
Registry capabilities remain mandatory, so an allowlist cannot grant ability.

## 27. Validation integration

Human acceptance checks configured required validation step names, changed-file
and diff-byte bounds, and strict clean-worktree state in addition to the
existing passed/fresh snapshot checks.

## 28. Review integration

Advisory execution can be disabled; strict can require a fresh advisory record
before human acceptance and can disallow a second opinion for the same frozen
snapshot. Reviewer allowlist/preference only narrows existing reviewer
capability routing. Human decision stays authoritative.

## 29. Artifact integration

Policy narrows enablement, count, and known artifact types at generation,
acceptance, and handoff. Disallowed historical artifacts remain readable.

## 30. Delegation integration

Proposal/approval enforce project enablement, depth, count budgets, allowed
roles, and hard parent-agent separation while retaining the existing normal
task lifecycle and artifact boundaries.

## 31. Replan integration

Disabled policy rejects new explicit replan requests. Existing immutable plan,
comparison, transition, task, and publish history is untouched.

## 32. Publish integration

Task and plan publish entry points require effective enablement in addition to
existing authorization, validation, review, freshness, and provenance. No
profile adds automatic publish.

## 33. Remote delivery integration

System feature flags remain upper bounds; project remote/PR switches and
remote/target lists only narrow them. Dedicated branch, preflight, no force,
no target push, and no merge remain hard.

## 34. Observability/replay integration

Replay export is policy gated while redaction cannot be disabled. Execution
replay exposes frozen policy ID/version/fingerprint explicitly as well as in the
context; plan replay binds plan policy provenance. Timeline and read-oriented
evidence remain available according to authorization and never alter routing or
decisions.

## 35. Legacy compatibility

No-policy projects resolve a deterministic legacy-safe policy that preserves
Phase 21 behavior and respects system gates. No hidden standard/strict migration
is persisted.

## 36. Remote uncertainty view

The operator view correlates each uncertainty issue with its exact journal
intent, delivery/PR record, and last normalized provider evidence. It is
secret-safe and read-only.

## 37. Remote cancellation

Immutable cancellation records support local proposed/ready delivery and PR
records. Cancellation never calls a provider, deletes a branch, closes a PR, or
rolls back pushed/created state.

## 38. Plan replay bundle

`PlanReplayBundle` contains goal, immutable version, policy identity, node/task
links, accepted snapshots, integrations, local publishes, and remote/PR record
IDs. It performs no provider call and embeds no repository blob.

## 39. Authorization

Added `policy.read`, `policy.propose`, and `policy.activate`. Viewer reads;
operator proposes/activates when granted. Agent principals are hard-denied
proposal and activation even if misconfigured.

## 40. Audit/events

Policy draft, activation, and supersession events contain stable identities and
fingerprints. Existing remote outbox events now include local cancellations;
no read creates domain events.

## 41. Web changes

Project policy page shows current profile, effective rule/source table,
field classification, immutable history, exact profile comparison, draft form,
HTML diff table, and confirmed activation. Operations shows project policy and
stale-plan counts. Remote view adds
uncertainty correlation and safe cancellation controls. Plan replay has a
read-only JSON export.

## 42. Telegram/CLI changes

No mutation commands were added. Existing read-only task/remote visibility
continues; policy administration remains Web/service API only.

## 43. Tests added

Twenty Phase tests cover deterministic profiles/fingerprints, wrong persisted
types, hard/system override rejection, draft/activation/history/diff, exact
journal recovery and quarantine retry, policy/auth/system intersections, empty
remote intersections, routing and parallel-DAG narrowing, strict review and
second-opinion behavior, attempt/plan freezing, explicit replay provenance,
Web escaping/confirmation, remote uncertainty, cancellation, and non-rollback.

## 44. Full test results

`python3 -m unittest discover -s tests -v`: **383 tests ran; 382 passed and 1
was skipped**. The skipped loopback-socket smoke is sandbox-dependent. The suite
includes the three policy smokes and all prior planning, execution, review,
artifact, delegation, replan, publish, observability, and remote-delivery tests.

## 45. Standard-project smoke

Explicit standard activation, plan approval/activation, task materialization,
and policy-bound execution context complete with one stable effective policy
fingerprint and no automatic review/publish/remote action.

## 46. Policy-change smoke

Attempt context A freezes standard v1; strict v2 draft remains inert until
human activation; context B resolves v2. Approved plan provenance remains v1,
and replay exposes the recorded fingerprints.

## 47. Safety-relaxation negative smoke

Hard override attempts including force-push relaxation, human-review removal,
and excessive delegation depth are rejected. Current effective policy remains
unchanged.

## 48. Git commits

- `651dad4` — `feat: add typed project policy and workflow profiles`
- `7d92163` — `feat: integrate effective policy with orchestration boundaries`
- `bae6f65` — `fix: expose remote uncertainty and safe cancellation`
- `2451176` — `feat: add bounded plan replay bundle`
- `10b6ffd` — `feat: expose policy activation and explainability`
- `ac158f5` — `test: verify project governance invariants`
- Documentation and this report are finalized by the Phase 22 documentation
  commit containing this file.

## 49. Backward compatibility

Legacy record parsers default missing plan/context policy fields to `null`.
No-policy projects preserve behavior. Existing routing, DAG, review, artifact,
delegation, replan, publish, remote, and replay tests remain compatible.

## 50. Remaining risks

Filesystem current pointers still rely on exact journal reconciliation rather
than a database transaction. Policy coverage is explicit per service entry
point; every future governance-sensitive action must deliberately add its typed
rule and tests. System-wide parallel scheduling remains an upper bound outside
project policy.

## 51. Deliberately not implemented

No scripting/Rego/OPA, arbitrary Python, remote/downloaded or LLM policy,
automatic profile selection/activation, RBAC replacement, AI policy mutation,
automatic approval/review/publish/push/PR/merge, external policy service, or
database/distributed infrastructure.

## 52. NEXT_FIXES

Persist a dedicated bounded normalized provider-evidence record after remote
mutation/lookup attempts, so uncertainty views do not need to derive the last
evidence summary from the current delivery or PR record.

## 53. NEXT_ARCHITECTURE

Define a typed policy-migration compatibility assessment for long-lived active
plans, without automatic invalidation or transition.

## 54. NEXT_FEATURES

Add bounded policy templates at project creation and a read-only cross-project
governance inventory; neither should choose or activate a profile automatically.
