# Parent continuation: operator instruction and source-snapshot carry

Fixes the two code gaps found in the live two-agent pilot (Issue #13,
BOŞLUK-5 and BOŞLUK-4). Both are **opt-in**. A continuation created without them
behaves exactly as before.

## API

`CoordinationService.continue_parent_with_delegation(project, parent_task_id,
delegation_id, artifact_ids, *, principal, instruction=None,
carry_source_snapshot=False)`

Web: `POST /tasks/{project}/{task_id}/delegations/{delegation_id}/continuations`
with the form fields `artifact_ids`, an optional `instruction` and an optional
`carry_source_snapshot=1`. An absent or empty `instruction` field means "none".

Authorization is unchanged: the caller needs `DELEGATION_CONTINUE`, and an agent
principal is refused. The specialist review must be ACCEPTED, and every
artifact must be accepted and fresh.

## A. Operator continuation instruction (BOŞLUK-5)

- **Validation:** the text is trimmed and its CRLF line endings are normalized.
  - Empty or whitespace-only → `continuation_instruction_empty`.
  - Longer than 4000 characters (`DelegationLimits.max_continuation_instruction_chars`) → `continuation_instruction_too_long`.
  - Not a string, or containing control characters other than `\n`, `\r` and `\t` → `continuation_instruction_invalid`.

  On a refused call nothing is written and the parent is not requeued.
- **Storage:** the text goes into the canonical `TaskContinuationRequest`
  record (`instruction` plus `instruction_fingerprint`), inside the existing
  journaled operation. A record whose text no longer matches its fingerprint
  fails to parse. The parent's next attempt is then **BLOCKED** before any
  agent spawn.
- **`task.md`:** never rewritten. The review feedback keeps the fixed text
  "Continue with specialist result from …" and only adds a pointer to the
  continuation record.
- **Delivery:** the next attempt's frozen execution context gets a
  `### Parent continuation` section with:
  - continuation, delegation and specialist IDs;
  - the operator instruction, with principal and fingerprint;
  - carry provenance;
  - "do not propose that delegation again".

  The agent prompt says that this section's operator instruction governs the
  attempt. Accepted artifacts stay untrusted reference data.
- **Duplicate delegations:** after a continuation, the parent may not
  re-propose a delegation with the same required capabilities and expected
  artifact types as the one that fed it. The manifest is refused with
  `delegation_duplicates_completed_continuation` and recorded as a runtime
  issue.

## B. Carrying the parent's own source-attempt snapshot (BOŞLUK-4)

`carry_source_snapshot=True` binds explicit provenance into the continuation
record: `workspace_id`, `attempt`, `snapshot_commit`, `base_revision` and
`validation_id`. Binding requires all of the following:

- exactly one COMPLETED workspace of this parent task and this attempt;
- an operator-taken snapshot (`snapshot_workspace`);
- a passed validation of that same workspace;
- no rejected or rework review of it.

Otherwise the call fails: `continuation_source_snapshot_missing`,
`…_workspace_missing` / `…_ambiguous`, `…_validation_missing` / `…_not_passed`,
or `…_snapshot_rejected`.

Before the next attempt's worktree is created, the binding is checked again
against the canonical workspace record (`…_stale`, `…_mismatch`). The Git
objects are then checked:

- the snapshot descends from the bound base;
- the history is linear, with at most 50 commits;
- no symlinks or gitlinks;
- no `.ai/`, `.git`, `..` or `.virtuoso-*` paths;
- no generated files.

The commits are cherry-picked onto the canonical base as one separate
`virtuoso(continuation): carry …` commit. If any check or the cherry-pick
fails, the task is **BLOCKED** before spawn and canonical `HEAD` is unchanged.
The error types are `continuation_snapshot_invalid`,
`continuation_snapshot_mismatch`, `continuation_snapshot_unsafe_path` and
`continuation_snapshot_conflict`.

Semantics:

- `base_revision` stays the canonical base. The attempt's diff,
  `changed_files`, validation and human review therefore cover **everything
  that would be published**: the carried prior work plus the new work. The
  carried work is not silently "pre-accepted".
- `delta_changed_files` holds only this attempt's own changes on top of the
  carry commit. "Required changes present" is judged on the delta, so
  re-delivering only the carried work is not a success.
- `WorkspaceState.carried_snapshot` records the continuation ID, the source
  workspace, snapshot and base, the carry commit and the carried files.

### Not implemented: specialist access to the parent's unaccepted changes

The specialist worktree still starts from the canonical base. Giving it the
parent's unaccepted snapshot would put the parent's changes into the
specialist's diff, review and publish lineage. It would also make the
specialist's accepted snapshot depend on unaccepted parent work. The safe
semantics for that (whose review covers which lines, and what happens when the
parent is later rejected) are not settled, so this part is **BLOCKED** pending
an operator decision. Workaround: give the needed parent context in the
`modified.description` of the delegation approval.

## Evidence limits

`tests/test_parent_continuation.py` uses in-process fake Codex/Claude adapters
on the real scheduler, router, worktree, validation, review, artifact and
continuation paths. It is **not** evidence that real Codex follows the
instruction. That requires a new live pilot run with operator approval.
