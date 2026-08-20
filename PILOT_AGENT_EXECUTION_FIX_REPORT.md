# PILOT AGENT EXECUTION FIX REPORT

## 1. Executive Summary

The pilot execution boundary now delivers the frozen attempt context inline to
isolated agents instead of instructing them to read canonical `.ai` paths. The
delivery is typed, bounded, redacted, fingerprinted, immutable per attempt, and
shared by all context-aware adapters. No derived context file is added to the
product worktree.

Task completion is now distinct from process completion. A successful process
running a mutation-required capability cannot finalize the task when the
product worktree has no changes. Such an attempt is durably recorded as
`process_success=true`, `workspace_effect=no_changes`,
`effective_outcome=incomplete`, and `error_type=no_required_changes`.

## 2. Real Pilot Failure

The third Claude attempt exited zero but the vendor sandbox denied access to the
canonical task and context files named in the prompt. Claude therefore had no
task description, made no changes, and explained the blocker in stdout. The old
orchestrator nevertheless finalized the run and task as successful before
worktree diff collection.

Historical pilot attempts are untouched. The new rules apply only to future
attempts.

## 3. Root Cause — Context Boundary

`BaseAgentAdapter.build_prompt()` constructed absolute references to canonical
`.ai/tasks`, project context, conventions, handoff, execution-context, and
review paths. The process CWD was correctly isolated, but the prompt contract
incorrectly assumed that the vendor sandbox could read outside that CWD.

## 4. Root Cause — False Success

The orchestrator treated `ExecutionResult.success` from the process adapter as
sufficient task-completion evidence. Worktree completion and diff inspection
happened later in `CoordinationService`, after the durable task/run success
transition. Exit zero and an empty diff could therefore create validation and
review records for a coding task.

## 5. New Execution Context Delivery Model

`ArtifactService` composes the canonical `ExecutionContextManifest` before
process launch, then returns a frozen `ExecutionContextDelivery` containing:

- schema, context, task, and attempt identity;
- canonical content fingerprint and delivery fingerprint; and
- the exact bounded rendered context.

The rendered context contains the frozen task description, resolved
requirements, project context, conventions, handoff, bounded review feedback,
dependency snapshot IDs, accepted artifact handoffs, and policy provenance.
Secret-shaped text is redacted before delivery. Existing rendered context is
used for exact crash reconciliation; changed live project files do not rewrite
an old attempt.

## 6. Workspace Internal Context Layout

The implementation uses the permitted inline-delivery design rather than a
workspace directory:

```text
canonical project/.ai/tasks/<task>/execution-context/
    context_<id>.json       authoritative immutable manifest
    context_<id>.md         authoritative bounded rendered view
    attempt_<n>.md          exact attempt view

isolated worktree/
    product files only      no .ai and no .virtuoso-context copy

agent process prompt
    ExecutionContextDelivery.rendered
```

Canonical `.ai` remains authoritative and outside the agent sandbox.

## 7. Diff/Snapshot Exclusion

Because context is delivered inline, there are no context bundle files to
stage, count, snapshot, merge, or publish. Existing reserved artifact and
delegation proposal manifests are removed before completion evidence is
collected, so they also do not count as product changes.

## 8. Agent Adapter Contract

The orchestrator passes the same typed delivery to every adapter that explicitly
accepts `execution_context`; this is capability/signature driven rather than a
Claude-specific branch. `BaseAgentAdapter` fails closed when an isolated
workspace has no delivery. Its prompt names only the allowed workspace root and
the inline frozen context, and tells the agent not to access outside paths.

Claude, Codex, and Antigravity inherit this common prompt contract. Vendor argv,
process isolation, `shell=False`, cancellation, and timeout behavior are
unchanged.

## 9. Completion Evidence Model

`CompletionEvidence` records:

- `process_success`;
- whether resolved capabilities require mutation;
- `workspace_effect` (`changes_present`, `no_changes`, or `not_evaluated`);
- `effective_outcome` (`completed`, `incomplete`, or `process_failed`);
- bounded changed-file identities; and
- a deterministic reason.

Run state, attempt history, terminal events, outbox payloads, decision traces,
and execution replay expose process and completion evidence separately.

## 10. code.modify No-Effect Behavior

The closed mutation-required set covers code generation/modification/refactor/
debug, test write/fix, and documentation write. The check uses the exact
persisted `ResolvedTaskRequirements` record for the attempt. Exit zero plus an
empty product diff for these capabilities becomes `no_required_changes` and a
failed task, without rewriting the process result. Research/read-only work can
still complete with an empty diff.

## 11. Validation/Review Interaction

Worktree completion and effect inspection now occur before durable success
finalization. Automatic validation runs only after accepted completion
evidence. Manual validation, revalidation, and snapshot creation independently
recheck the exact resolved mutation requirement and reject an empty workspace.
Without validation and snapshot evidence, human acceptance and publish remain
impossible.

## 12. Security Review

- The worktree sandbox and path containment were not broadened.
- Canonical `.ai` is not exposed to the vendor process.
- Authorization, policy, routing, human review, publish, and remote gates are
  unchanged.
- No authorization configuration, audit history, remote credential, or other
  project record is composed into delivery.
- Secret assignment redaction now also recognizes `API_TOKEN` spellings.
- Context and fingerprints are bounded and tied to an exact attempt.
- No `shell=True`, remote operation, automatic approval, or automatic publish
  was introduced.

## 13. Tests Added

New worktree regression coverage proves:

- task/context/conventions/handoff/rework feedback delivery inside the prompt;
- redaction, size bounds, attempt immutability, and absence of context files in
  product diffs;
- the common Claude/Codex/Antigravity adapter contract;
- `code.modify` exit-zero/no-diff rejection and durable typed evidence;
- validation/review/snapshot non-progression for a no-effect attempt;
- immutable historical attempt records and normal retry behavior; and
- read-only zero-diff success.

Artifact handoff tests now consume the typed delivery rather than canonical
context paths, covering accepted handoff content. Existing fake coding agents
were corrected to produce deterministic product changes where their tests claim
successful `code.modify` work.

Focused final command:

```text
python3 -m unittest discover -s tests -p 'test_worktree_execution.py' -v
python3 -m unittest discover -s tests -p 'test_artifact_handoff.py' -v
python3 -m unittest discover -s tests -p 'test_advisory_analyzer.py' -v
```

Result: 35 passed.

## 14. Full Test Results

Final authoritative command:

```text
VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot \
  python3 -m unittest discover -s tests -v
```

Result recorded at handoff: 432 tests run, 431 passed, 1 environment skip,
0 failures, 0 errors. Running without the explicit fixture inherits the
operator's preserved, unrelated modified `config/authorization.json`; module
import then fails closed because its configured Web principal is intentionally
not authorized. That file and its pre-pilot companion were not modified.

## 15. Invariant Results

Command:

```text
VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot \
  python3 scripts/run_invariant_tests.py
```

Result: 205 passed, 0 failures, 0 errors.

## 16. Git Commits

One focused commit is used:

```text
fix: keep agent context inside execution sandbox
```

The exact commit hash is reported in the final handoff and available through
`git log -1 --oneline`.

## 17. Remaining Risks

- A non-empty diff proves effect, not correctness; validation and human review
  remain authoritative for correctness and acceptance.
- Text redaction is conservative pattern matching, not a substitute for keeping
  credentials out of task/project prose.
- Oversized context fails closed under configured bounds; it is not silently
  expanded.
- Real vendor authentication remains an operator responsibility and is separate
  from executable availability, authorization, and routing.
- Source tests do not constitute a real-host pilot retry; the installed pilot
  must be updated through its controlled procedure before collecting that
  evidence.

## 18. Recommended Real-Pilot Retry

Use the controlled update procedure without changing remote gates, validate the
installed configuration and preflight as the `virtuoso` service account, then
submit the original calculator task as a new attempt. Confirm that its prompt
uses the inline delivery, the worktree contains `calculator.py` and tests, the
changed-file list is non-empty, validation runs, and the task stops at human
review. Preserve attempts 1–3 as historical evidence and export the replay and
support bundle after the retry.
