# ADR 0026: Project policy and workflow profiles

## Context

Virtuoso has independent safety boundaries for plans, execution, validation,
review, artifacts, delegation, replan, publish, remote delivery, and replay.
Scattered project switches would make their interaction difficult to explain,
could silently change long-running work, and could be mistaken for principal
authorization. Projects need consistent governance without a scripting engine,
remote policy server, or weaker safety mode.

## Decision

Add a local, typed, versioned `ProjectPolicy` boundary with three closed
workflow profiles, bounded project overrides, deterministic resolution and
fingerprinting, immutable definitions/activations, explicit human activation,
and decision explanations. Existing domain services intersect the effective
policy with authorization, system gates, state, provenance, and freshness.

## Policy vs authorization

Authorization determines whether a principal owns a capability. Policy can
only narrow whether the project permits that action. An allow from either side
cannot override a denial from the other, and policy cannot add capabilities,
approve work, select an agent outside capability eligibility, or perform an
action.

## Hard invariants

Human review/approval boundaries, immutable accepted history, frozen running
contexts, agent publish/push/PR prohibitions, no force or direct-target push,
no remote merge, artifact acceptance, accepted-node protection, settled-work
activation, redaction, and the system delegation-depth maximum are hard. They
are modeled/documented centrally and excluded from the override surface.

## Typed policy model

Rules are frozen dataclasses for planning, execution, validation, review,
artifact, delegation, replan, publish, remote delivery, and observability.
There is no generic rule expression, arbitrary code, downloaded module, or
unknown-field tolerance. Schema version, enum, type, range, known artifact
type, and hard-field validation fail closed.

## Profiles

`prototype`, `standard`, and `strict` are version-controlled default values.
Prototype changes only optional governance, standard provides normal explicit
flows, and strict narrows supported review/validation/delegation controls. A
profile is never selected from task content and is not authorization.

## Precedence

Hard invariants dominate system safe defaults, then profile defaults, then
declared project-overridable fields; system configuration and hard ceilings are
applied last as upper bounds. Values expose their winning source. Invalid or
ambiguous input is rejected, never ignored or silently clamped at draft time.

## Overrides

Overrides use nested typed category fields rather than a rule language. Every
field is classified as hard, system-owned, or project-overridable. Tuple,
boolean, integer, enum, and bounded value shapes are validated exactly. Agent,
reviewer, role, artifact, remote, and target lists narrow eligibility. Hard
fields such as `no_force` and `human_review_required` cannot appear in an
override at all; system-owned runtime ceilings cannot be overridden either.

## Versioning

Each change creates a new immutable definition. Effective/superseded state is
derived from append-only activations plus a current pointer; earlier definition
files are never rewritten. Drafts have no runtime effect and versions move only
forward from the exact current policy they supersede.

## Fingerprint

Canonical sorted JSON hashes the definition and then the system-bounded
effective result. Authoritative attempts and plans record the effective
fingerprint so later governance can be compared without copying unbounded
policy data.

## Attempt freezing

Execution context creation resolves policy once and includes its ID, version,
and effective fingerprint in the immutable manifest fingerprint. Activation
during a process cannot mutate what the agent saw. A fresh attempt resolves the
new current version.

## Plan binding

Approved plan versions record the policy identity used at approval. A later
policy version marks the old binding as stale/changed for operator visibility
but does not silently rewrite, cancel, replan, or invalidate the approved DAG.

## Activation

Creating a draft and activating it are separate operator actions protected by
`policy.propose` and `policy.activate`. Agent, planner, and reviewer principals
are hard denied. Activation validates forward supersession before changing the
current pointer.

## Journal and recovery

A narrow `policy_activation` journal intent records exact policy, version,
fingerprint, prior policy, activation ID, principal, and timestamp. Recovery
forward-completes the immutable activation and pointer only when every identity
matches; ambiguity is reported for quarantine. There is no rollback engine.
The existing operation journal exposes the quarantined activation and an
authorized retry invokes only the exact activation reconciler after the source
record has been repaired.

## Explainability

Each effective value records whether it came from a hard invariant, legacy or
system default, profile, project override, or system upper bound.
`PolicyDecision` exposes this source with the denial reason, while deterministic
diffs show old/new/source/impact before activation.

## Legacy compatibility

Projects with no policy pointer resolve a deterministic legacy-safe policy that
preserves current behavior. They are not silently migrated to strict and no
definition is persisted until an operator creates a draft.

## Remote integration

System remote and GitHub flags remain upper bounds. Project rules may enable
the feature only inside those bounds and may narrow remotes/targets. No-force,
dedicated-branch, preflight, and no-merge rules are hard. Local proposal
cancellation never performs a remote rollback.

## Rejected alternatives

- A Python/Rego/LLM rule engine: creates executable or non-deterministic policy.
- Reusing RBAC: conflates who may act with project workflow constraints.
- Mutable project config: loses provenance and changes running work silently.
- Automatic profile selection/activation: lets software make governance
  decisions reserved for the operator.
- Silent clamping or ignored unknown fields: hides invalid intent.
- Copying an entire policy into every record: duplicates authority and expands
  replay data; stable identity and fingerprint are sufficient.
- Policy-driven automatic review, publish, push, PR, or merge: collapses human
  decision boundaries.

## Consequences

Operators receive one explainable governance surface and immutable history.
Attempts and plans can prove which rules applied; projects can narrow agents,
review, artifacts, delegation, replan, publish, remote, and replay without
expanding authority. Service integrations remain explicit and repetitive by
design: domain state and authorization continue to be independently checked.
Adding a future policy field requires code, schema validation, profile defaults,
source metadata, integration tests, and documentation.

Strict review uses only supported boundaries: fresh advisory evidence,
single-opinion enforcement when configured, bounded snapshot diff, and a clean
post-snapshot worktree. It does not synthesize an automated review decision.
