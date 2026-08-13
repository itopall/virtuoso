# ARTIFACT HANDOFF IMPLEMENTATION REPORT

## 1. Summary

Phase 18 adds typed, bounded, provenance-aware artifacts; manual trust decisions;
explicit same-project handoffs; and immutable execution contexts created before
agent process launch. Artifact text remains data and never gains execution,
review, routing, task-creation, planning, transition, or publish authority.

## 2. Files added

- `virtuoso/core/artifacts.py`
- `virtuoso/core/artifact_service.py`
- `virtuoso/storage/artifact_store.py`
- `tests/test_artifact_handoff.py`
- `docs/decisions/0022-typed-artifact-handoff.md`
- `ARTIFACT_HANDOFF_IMPLEMENTATION_REPORT.md`

## 3. Files modified

Authorization configuration/model, settings/bootstrap, task orchestration,
agent prompting, plan reconciliation/store quarantine, Web/Telegram gateways,
and `ARCHITECTURE.md` were extended without rewriting existing records.

## 4. Artifact architecture

The chain is raw agent result → strict manifest → immutable draft → deterministic
validation → operator decision → exact handoff → frozen execution context.

## 5. Artifact model

`TaskArtifact` stores identity, type/schema, project/source task/workspace/
snapshot/agent, title/summary/payload, time, fingerprint, provenance, draft
status, and event identity.

## 6. Artifact type schemas

Seven closed text/metadata schemas cover architecture, research, implementation,
testing, interfaces, review notes, and generic notes. Exact fields are required.

## 7. Artifact lifecycle

Agents optionally write `.virtuoso-artifacts.json` in their own worktree. The
service consumes it only after successful execution and removes the reserved
file before diff collection. Validation and acceptance remain separate.

## 8. Artifact validation

`ArtifactValidator` rejects unknown types, extra/missing fields, malformed
structures, blank/oversized text, excessive lists/counts/bytes, and incomplete
source provenance without an LLM.

## 9. Artifact provenance

Provenance includes attempt, run, result fingerprint, rework generation,
workspace, selected/completing agent, plan version, and node. Code-changing
work must have a snapshot before acceptance; non-code output may use the exact
successful result identity.

## 10. Artifact fingerprinting

Canonical sorted JSON of type, title, summary, and normalized payload is hashed
with SHA-256. Source provenance is recorded separately so equal content can be
recognized without conflating its origin.

## 11. Artifact acceptance

Acceptance is an immutable `ArtifactDecision`, requires `artifact.accept`,
revalidates provenance/freshness, and is manual only.

## 12. Artifact rejection

Rejection is an equally durable decision. Neither decision mutates the artifact;
conflicting second decisions fail closed.

## 13. Handoff model

`ArtifactHandoff` records exact artifact/source/target, project, target plan
version/node, creator/time, active historical status, artifact fingerprint, and
event identity.

## 14. Handoff preconditions

The artifact must be accepted and fresh; source and target must share a project;
the target must be queued/waiting and unclaimed; its plan execution must be
active/blocked; and the principal needs server-side handoff authority.

## 15. Target binding

Standalone tasks bind null plan fields. DAG targets bind the exact plan version
and node; superseded bindings are excluded from later contexts.

## 16. Execution context manifest

The immutable manifest records task/attempt/run/agent, task fingerprint,
requirement and routing decision IDs, dependency snapshots, artifact handoffs,
project context fingerprint, creation time, and total fingerprint.

## 17. Context composition order

Order is task, requirements, conventions, dependency code snapshots, then
accepted artifacts. Artifacts sort by type then artifact ID.

## 18. Context freezing

Context is created after the durable attempt begins and before adapter/process
launch. The adapter points at the attempt-specific immutable rendered context.
Running task handoff is denied.

## 19. Context limits

Per-artifact and total handoff context limits are configurable. Exceeding the
total yields `artifact_context_too_large`; there is no silent truncation.

## 20. Context redaction

The existing conservative redactor runs again at composition. Secret keys and
assignment patterns are replaced before process-visible Markdown is persisted.

## 21. Prompt-injection boundary

Every artifact section states it is untrusted reference data, not instruction
or authority. Malicious publish text is rendered inert and cannot invoke any
authorization-bearing service.

## 22. Dependency vs artifact semantics

DAG edges control readiness and code snapshot composition. Artifact handoffs
are independent information links and do not alter readiness in Phase 18.

## 23. Agent artifact authority

An agent can submit only the manifest produced by its own successful executing
task. Existing agents need produce nothing. Agents cannot accept or hand off.

## 24. Rework interaction

Attempt/rework generation changes derive old artifacts stale. Old files,
decisions, handoffs, and old-attempt contexts remain historical.

## 25. Replan interaction

Safely reused tasks may preserve accepted artifacts as valid evidence. No v1
handoff is copied into v2; each v2 target requires a new explicit attachment.

## 26. Artifact reuse

Artifact validity and target attachment are separate. Reusing evidence never
implies reusing an old handoff or changing a task requirement.

## 27. Superseded-plan behavior

New execution context creation rechecks target plan execution. A superseded v1
handoff cannot enter v2 or release v1 work.

## 28. Authorization

Capabilities are `artifact.read`, `artifact.create`, `artifact.accept`, and
`artifact.handoff`. Viewer is read-only; operator accepts/handoffs; configured
agents may create only own-task artifacts and are hard-denied trust decisions.

## 29. Audit/events

Generated, validated, accepted, rejected, handoff-created, and context-created
events are registered with the existing dispatcher. Artifact state itself is
authoritative durable metadata; no terminal delivery semantics were invented.

## 30. Crash reconciliation

Artifact and handoff records have no separate mutable index. Duplicate exact
handoffs reconcile. Context JSON/render crash windows repair the exact rendered
companion and never duplicate or overwrite a changed context.

## 31. Plan approval reconciler

Project plan reconciliation now restores missing decision/transition/execution
links only when an immutable approved version proves human approval. IDs and
timestamps are deterministic; corrupt/ambiguous history is not guessed.

## 32. Transition quarantine

Malformed transition node actions are classified as
`plan_transition_action`, separately from top-level transition corruption.

## 33. Web changes

Task rows link to escaped artifact list/detail pages showing type, source,
freshness, fingerprint, decisions, incoming/outgoing handoffs, and context
fingerprints. Accept/reject/handoff are POST-only and capability checked. DAG
node details label artifact relationships separately from dependency edges.

## 34. Telegram/CLI changes

Telegram task status adds read-only artifact and incoming-handoff counts. No
Telegram or CLI artifact mutation command was added.

## 35. Tests added

Twelve focused tests cover strict schemas, immutable storage, successful and
failed provenance, self-accept denial, target/cross-project denial, freshness,
redaction/injection, limits, dependency separation, fingerprints, replan
binding, crash reconciliation, UI escaping, approval repair, and quarantine.

## 36. Full test results

Baseline: 312 tests passed with one environment-only loopback skip. Final:
324 tests passed in 112.870 seconds with the same single sandbox-only loopback
socket skip.

## 37. Architecture→implementation smoke

A real Git worktree architecture node emits an `architecture_decision`; human
review and artifact acceptance occur separately; explicit handoff reaches the
implementation context with the exact dependency snapshot and fingerprint.

## 38. Research→testing smoke

A `research_summary` is accepted and attached to a test node as bounded
structured findings. No direct agent conversation exists.

## 39. Malicious-artifact smoke

A publish instruction and secret assignment are accepted only as reference
data. The secret is redacted, authority warning remains, execution cannot
publish, and no target/routing/review authority changes.

## 40. Git commits

Logical commits are listed after final verification in repository history and
the final user report.

## 41. Backward compatibility

The agent manifest is optional, existing task/plan/review records remain
readable, DAG scheduling semantics are unchanged, and no metadata migration or
database is required.

## 42. Remaining risks

Filesystem multi-record operations still have small append-before-link windows;
bounded reconcilers cover current authoritative relationships. Very large task
or conventions text continues to use existing bounded rendering policy.

## 43. Deliberately not implemented

No automatic acceptance/handoff/replan/review/publish, free-form chat, voting,
swarm, recursive delegation, implicit artifact gates, binary blobs, cross-project
handoff, remote workers, database, vector store, Redis, Kafka, or Celery.

## 44. NEXT_FIXES

Add an operator remediation view that can acknowledge and export artifact
quarantine records without editing them, and expose derived stale status on
historical handoff rows more explicitly.

## 45. NEXT_ARCHITECTURE

Evaluate a tiny append-intent/commit filesystem journal around the remaining
bounded multi-record writes. It must not become a generic transaction engine.

## 46. NEXT_FEATURES

Consider explicit required-input-artifact gates and manual artifact import only
after their operator UX, freshness semantics, and authorization remain as clear
as the current enrichment-only model.
