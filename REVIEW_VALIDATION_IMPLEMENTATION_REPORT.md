# REVIEW VALIDATION IMPLEMENTATION REPORT

## 1. Summary

Virtuoso now separates agent execution, technical validation, operator review,
and task-branch snapshot identity. A succeeded task is not accepted by default.
In configured worktree mode, successful execution completes the workspace, runs
the configured validation profile, stores a content fingerprint, and creates a
pending review. Acceptance requires passed/fresh validation and an explicit
snapshot commit. Acceptance never merges or updates canonical main.

The change is additive, local-first, standard-library-only, and preserves
existing entrypoints, `.ai` v0/v1 data, shared mode, worktree parallelism,
supervisor takeover, and terminal task outbox behavior.

## 2. Files added

- `config/validation.json`
- `virtuoso/core/validation.py`
- `virtuoso/core/reviews.py`
- `virtuoso/storage/validation_store.py`
- `virtuoso/storage/review_store.py`
- `tests/test_validation.py`
- `tests/test_reviews_snapshot.py`
- `docs/decisions/0010-review-validation-and-snapshot.md`
- `REVIEW_VALIDATION_IMPLEMENTATION_REPORT.md`

## 3. Files modified

- `ARCHITECTURE.md`
- `tests/test_configuration.py`
- `tests/test_gateways.py`
- `tests/test_smoke.py`
- `virtuoso/agents/base.py`
- `virtuoso/bootstrap.py`
- `virtuoso/configuration.py`
- `virtuoso/core/events.py`
- `virtuoso/core/models.py`
- `virtuoso/core/outbox.py`
- `virtuoso/core/task_service.py`
- `virtuoso/core/workspaces.py`
- `virtuoso/gateways/telegram.py`
- `virtuoso/gateways/web.py`
- `virtuoso/storage/task_store.py`
- `virtuoso/vcs/worktree.py`

## 4. Validation architecture

```text
completed isolated workspace
            │ validate path/branch/common-dir
            ▼
     ValidationProfile (JSON)
            │ argv checks
            ▼
        ProcessRunner
            │ bounded normalized results
            ▼
 ValidationStore + fingerprint
            │
            ▼
       pending ReviewRecord
```

`CoordinationService` owns application ordering. `ValidationPipeline` owns
profile execution. It only receives a validated task workspace; canonical
project execution is rejected by the config contract.

## 5. Validation record schema

Stored at `.ai/tasks/<task-id>/validations/validation_<uuid>.json`:

```json
{
  "schema_version": 1,
  "validation_id": "validation_7ca...",
  "task_id": "task_83f...",
  "workspace_id": "workspace_f22...",
  "status": "passed",
  "checks": [
    {
      "name": "tests",
      "status": "passed",
      "exit_code": 0,
      "duration_seconds": 1.42,
      "message": "short bounded excerpt",
      "required": true
    }
  ],
  "started_at": "2026-08-12T12:00:00+00:00",
  "completed_at": "2026-08-12T12:00:02+00:00",
  "summary": "1 checks; 1 passed; 0 optional warnings",
  "workspace_fingerprint": "sha256:..."
}
```

Full stdout/stderr is not stored. Each message is limited to 1,000 characters.

## 6. Validation lifecycle

```text
pending ──► running ──┬──► passed
                      ├──► failed
                      └──► error
```

Current execution creates the durable record at `running`, executes all checks,
then atomically finalizes it. Required nonzero exit yields failed. Required
runner-level error/timeout may yield error. Optional failures remain warnings;
they do not prevent a passed pipeline.

## 7. Validation configuration

`VIRTUOSO_VALIDATION_CONFIG` defaults to `config/validation.json`. The default
profile has no checks so no repository language is assumed. Each check requires:

- unique `name`;
- nonempty argv-list `command`;
- positive `timeout_seconds`;
- boolean `required`; and
- `working_directory: task_workspace`.

Optional `env` accepts string keys/values. Shell strings and canonical-project
CWD are rejected. `ProcessRunner` provides timeout, exit, duration, output, and
future cancellation compatibility without `shell=True`.

## 8. Workspace fingerprint

The fingerprint is `sha256:<hex>` over sorted tracked/untracked paths plus
current bytes, file modes, deletion markers, or symlink targets. It represents committed,
staged, unstaged, deleted, and untracked source state while omitting ignored
runtime data. Validation records the fingerprint of the exact checked state.

## 9. Stale validation handling

Snapshot and accept recompute the fingerprint. A mismatch raises
`validation_stale`, creates no snapshot/accept event, and leaves the pending
review/workspace unchanged. Validation failure also blocks snapshot/accept.
Rework and reject remain allowed after failed validation.

## 10. Review architecture

`ReviewStore` maintains immutable generation history. `CoordinationService`
provides create/lookup/decision/snapshot operations. Gateways only translate
HTTP or authorized Telegram input. The `Reviewer`/`ReviewContext` abstraction is
future-ready, but no agent reviewer is invoked; operator is the only enabled
mode.

## 11. Review record schema

Stored at `.ai/tasks/<task-id>/reviews/review_<uuid>.json`:

```json
{
  "schema_version": 1,
  "review_id": "review_12c...",
  "task_id": "task_83f...",
  "workspace_id": "workspace_f22...",
  "workspace_generation": 1,
  "status": "accepted",
  "reviewer_type": "operator",
  "reviewer": "web-operator",
  "created_at": "2026-08-12T12:00:02+00:00",
  "started_at": "2026-08-12T12:01:00+00:00",
  "completed_at": "2026-08-12T12:01:01+00:00",
  "decision": "accepted",
  "reason": null,
  "snapshot_commit": "40-character-git-hash",
  "validation_summary": "1 checks; 1 passed; 0 optional warnings",
  "event_id": "event_..."
}
```

Workspace state carries only `validation_id`, `review_id`, and
`snapshot_commit` links. The review record remains authoritative.

## 12. Review lifecycle

```text
pending ──► in_review ──┬──► accepted
                       ├──► rework_requested
                       └──► rejected
```

Manual decisions may finalize pending directly. Terminal records cannot change
to another decision. Repeated identical decisions are idempotent, including
concurrent calls: one authoritative review event ID/outbox record wins.

## 13. Accept semantics

Accept requires:

- latest validation passed;
- validation fingerprint still matches;
- workspace has a snapshot commit;
- review links the same snapshot.

It stores accepted and reports `publish_ready=true`. Task remains succeeded,
branch/workspace remain preserved, and main remains unchanged.

## 14. Rework semantics

Rework requires a bounded nonempty reason. It finalizes the current review as
`rework_requested`, increments `rework_count`, records feedback, and changes the
succeeded task to queued without incrementing failure `retry_count`. The next
supervisor execution creates a clean attempt/workspace and new validation/review
records. Old generations are retained.

## 15. Reject semantics

Reject requires a reason, finalizes review, and emits its durable decision. It
does not requeue or mutate task success, workspace, branch, snapshot, or main.

## 16. Review feedback propagation

Original task Markdown is never rewritten. `TaskState.review_feedback` stores at
most 2,000 characters. The isolated-agent prompt directs the next attempt to the
canonical newest review JSON under the task's reviews directory. Thus feedback
is available without turning a copied worktree `.ai` into authority.

## 17. Snapshot commit architecture

`TaskWorkspaceManager.snapshot_workspace` is the core interface;
`GitWorktreeManager` implements it. It validates the workspace and branch,
checks changes/fresh validation at service level, stages the task worktree only,
and commits the deterministic snapshot on that task branch. No canonical/main
checkout operation runs.

## 18. Snapshot preconditions

- workspace status is completed;
- repository/path/common-dir/branch are valid and contained;
- linked validation is passed and current;
- linked pending review exists; and
- changes exist, unless an identical recorded snapshot already matches HEAD.

Failure preserves workspace/review and produces controlled
`snapshot_no_changes`, `snapshot_failed`, workspace error, or review conflict.

## 19. Snapshot idempotence

After a snapshot the worktree is clean and workspace metadata stores its commit.
Repeating snapshot checks that recorded commit equals current HEAD and returns
the same hash with `created=false`; no duplicate commit is made.

## 20. Git author/locking

Snapshots use repository-configured Git author/committer identity. If absent,
Git commit fails visibly; Virtuoso does not spoof a user. Commit messages contain
only internal task ID and numeric attempt. Snapshot operations use the short
Git-common `virtuoso-worktrees.lock`; validation/review do not hold it. Two
same-repository task worktrees snapshot safely in concurrency tests.

## 21. Main branch immutability

Every snapshot test records canonical HEAD before the operation and confirms it
is identical afterward, while each task worktree HEAD advances to its own unique
commit. There is no merge, rebase, cherry-pick, push, or target-branch endpoint.

## 22. Diff inspection

`inspect_workspace_diff` compares base revision with the current tracked/index/
working state and adds generated unified patches for untracked text files. It
reports changed paths, original byte count, truncation flag, and bounded patch.
Web exposes a read-only escaped HTML view at
`GET /workspaces/{project}/{workspace_id}/diff`.

## 23. Binary/large diff handling

Git provides metadata-only binary markers for tracked binary changes. Untracked
files containing NUL are represented only by path and byte size; raw bytes are
never rendered. `VIRTUOSO_MAX_DIFF_BYTES` defaults to 256 KiB, must be positive,
and bounds encoded patch output. Web uses `html.escape`, renders no ANSI/HTML,
and explicitly marks truncation.

## 24. Events/outbox

Central event constants added:

- `validation.started`, `validation.passed`, `validation.failed`
- `review.created`, `review.accepted`, `review.rework_requested`,
  `review.rejected`
- `workspace.snapshotted`

Terminal review decisions have stable event IDs and durable outbox records.
Payload contains review/task/workspace IDs, decision, bounded reason summary,
reviewer, and snapshot hash—not diff/output/prompt. Reconciliation rebuilds a
missing outbox from terminal review history. Audit event-ID dedupe prevents
duplicates. Other lifecycle events use local dispatcher/audit.

## 25. Web changes

Task/dashboard output separates execution, validation, review, snapshot, and
publish-ready. Appropriate pending-review actions expose Snapshot, Accept,
Rework, and Reject. Rework/reject reasons are required and capped at 2,000.
HTTP conflict status is used for invalid lifecycle/freshness decisions. Diff is
read-only and escaped. No merge or cleanup action exists.

## 26. Telegram changes

Authorized commands added:

- `/review <task-id>`
- `/snapshot <task-id>`
- `/accept <task-id>`
- `/rework <task-id> <reason>`
- `/reject <task-id> <reason>`

Status includes validation, review, reason, snapshot, and publish-ready. Existing
`ALLOWED_USER_ID` enforcement remains; tests make no Telegram network calls.

## 27. Tests added

- `tests/test_validation.py`: config validation, required failure, optional
  warning, bounded output, durable fingerprint.
- `tests/test_reviews_snapshot.py`: accept preconditions/idempotence/concurrency,
  stale validation, validation failure, rework/reject, history/feedback,
  snapshot concurrency/main immutability, bounded binary diff, Web/Telegram,
  corrupt review visibility, outbox recovery/audit dedupe.
- `tests/test_smoke.py`: real Git accept/snapshot smoke and rework/new-generation
  smoke.
- `tests/test_configuration.py`: defaults, overrides, invalid review/diff config.
- `tests/test_gateways.py`: new route contract.

## 28. Full test results

Command:

```text
python3 -m unittest discover -s tests -v
```

Pre-report result:

```text
Ran 158 tests in 19.282s
OK (skipped=1)
```

The ordinary sandbox skip is the loopback Web socket smoke. Final verification
runs that smoke separately with explicit local-socket permission:

```text
VIRTUOSO_REQUIRE_SOCKET_SMOKE=1 python3 -m unittest discover -s tests -p 'test_smoke.py' -v
Ran 13 tests in 2.493s
OK
```

## 29. Accept smoke result

Real temporary Git repository: fake agent changed isolated workspace; validation
passed; bounded diff contained the change; explicit snapshot advanced only task
branch; review accepted; canonical HEAD stayed unchanged; one accepted audit
event was present. Result: `PASS`.

## 30. Rework smoke result

Real temporary Git repository: attempt 1 validated and review requested rework;
task requeued; attempt 2 used a different clean workspace; both validation and
review histories remained; attempt 1 path remained; feedback persisted. Result:
`PASS`.

## 31. Git commits

- `a67c785` — `feat: add validation review and snapshot boundary`
- `0ada432` — `feat: expose validation review and snapshot controls`
- `dc39793` — `test: verify review snapshot and rework reliability`
- `ee48ef6` — `docs: define review validation and snapshot contract`
- final report commit — contains this report; see final Git log.

## 32. Backward compatibility

- TaskStatus meanings and legacy transitions are unchanged.
- Existing `.ai` v0/v1 task/run/workspace/outbox files are read without bulk
  migration or rewrite.
- Missing validation/review directories mean “not reviewed.”
- Shared mode remains default and does not invent a workspace review.
- Worktree mode default validation profile is empty, avoiding language-specific
  startup failures.
- Existing root entrypoints, supervisor, adapters, plugins, VCS coordination
  commits, outbox, and gateways remain operational.
- New TaskState/WorkspaceState fields have safe defaults.

## 33. Remaining risks

- Default empty validation profile provides a boundary but no technical quality
  signal until operators configure checks.
- Manual revalidation after stale edits exists at service level but has no Web/
  Telegram command in this phase.
- Fingerprinting reads all tracked/untracked source bytes and may be expensive in
  very large workspaces.
- Diff generation for very large untracked text reads the file before output
  truncation; output is safe but memory work can grow.
- Snapshot commits rely on repository Git identity.
- Review event reconstruction is project scan based and local-scale.
- Workspaces/branches/snapshots accumulate because cleanup is intentionally
  absent.

## 34. Deliberately not implemented

- automatic merge/rebase/cherry-pick/conflict resolution/main mutation;
- automatic snapshot or automatic AI review;
- reviewer agent invocation/capability routing;
- planner, DAG, approval chains, distributed/remote workers;
- automatic worktree or branch cleanup;
- full validation logs/artifact storage;
- Redis, Celery, Kafka, database, Kubernetes, microservices, marketplace.

## 35. NEXT_FIXES

- Stream/hash very large untracked diff input without first loading whole files.
- Add explicit manual revalidate operator action with the same freshness and
  history rules.
- Surface snapshot Git identity/config errors in a dedicated dashboard issue.
- Add OS-specific filename/encoding cases to fingerprint/diff tests.

## 36. NEXT_ARCHITECTURE

- Define a separately authorized publish/merge service with target-branch,
  conflict, integration-validation, and rollback contracts.
- Add validation artifact references with retention/redaction rather than
  embedding full output.
- Define a reviewer adapter registry before enabling optional agent review.
- Design explicit preserve-first workspace/branch retention and cleanup.

## 37. NEXT_FEATURES

- Operator revalidation and validation-profile selection per project/task.
- Downloadable bounded patch artifact and richer file-by-file review UI.
- Optional reviewer-agent suggestions that cannot finalize operator decisions by
  default.
- Explicit operator-driven publish proposal in a later non-auto-merge phase.
