# WORKTREE PARALLELISM IMPLEMENTATION REPORT

## 1. Summary

Virtuoso now has an opt-in Git worktree execution mode and a bounded parallel
supervisor. In worktree mode every outer task attempt is atomically claimed,
given a unique branch and isolated linked worktree, validated, then executed
with that worktree as agent CWD. Same-project tasks can overlap without editing
the canonical checkout or each other's files.

The implementation is incremental and standard-library-only. `shared` remains
the backward-compatible default and `VIRTUOSO_MAX_PARALLEL_TASKS` defaults to
`1`. Existing entrypoints, `.ai` v0/v1 data, supervisor lease/takeover, durable
run/finalization, retry/cancel/resume, event outbox, audit, agent adapters,
plugins, and VCS coordination commits remain compatible.

No task branch is committed, merged, removed, pruned, or deleted automatically.
The phase ends at isolated, preserved, operator-visible changes.

## 2. Files added

- `virtuoso/core/workspaces.py` — VCS-neutral `TaskWorkspaceManager` contract and
  normalized `WorkspaceError`.
- `virtuoso/storage/workspace_store.py` — atomic durable workspace records,
  per-record locks, validation, and explicit corrupt-record issues.
- `virtuoso/vcs/worktree.py` — preserve-first Git worktree implementation,
  containment validation, dirty/non-Git policy, Git-common locking, and diff
  collection.
- `tests/test_workspaces.py` — Git worktree model, security, preservation,
  corruption, and Git concurrency tests.
- `tests/test_worktree_execution.py` — claim, retry/fallback/cancel, parallelism,
  outbox, recovery, and takeover integration tests.
- `docs/decisions/0009-git-worktree-isolation.md` — architecture decision.
- `WORKTREE_PARALLELISM_IMPLEMENTATION_REPORT.md` — this report.

## 3. Files modified

- `ARCHITECTURE.md`
- `tests/fakes.py`
- `tests/test_configuration.py`
- `tests/test_gateways.py`
- `tests/test_scripts.py`
- `tests/test_smoke.py`
- `tests/test_supervisor.py`
- `virtuoso/agents/base.py`
- `virtuoso/bootstrap.py`
- `virtuoso/configuration.py`
- `virtuoso/core/models.py`
- `virtuoso/core/orchestrator.py`
- `virtuoso/core/supervisor.py`
- `virtuoso/core/task_service.py`
- `virtuoso/gateways/telegram.py`
- `virtuoso/gateways/web.py`
- `virtuoso/scripts/registry.py`
- `virtuoso/scripts/runner.py`
- `virtuoso/storage/runtime.py`
- `virtuoso/storage/task_store.py`

## 4. Workspace architecture

```text
Gateways / CLI
      │ create durable queued task
      ▼
TaskStore ── atomic claim ──► TaskWorkspaceManager (core contract)
                                      │
                                      ▼
                              GitWorktreeManager
                                      │
         ┌────────────────────────────┼──────────────────────────┐
         ▼                            ▼                          ▼
canonical Git repository     isolated task worktree      WorkspaceStore
source/base only             agent execution CWD         durable metadata
         │                            │
         │                            ▼
         │                     AgentOrchestrator
         │                            │
         └──── remains unchanged ◄────┘
                                      │
                                      ▼
                         finalize diff + terminal outbox
```

Core knows the workspace lifecycle interface but not `git worktree` argv. Agent
adapters receive a normal `execution_path`; vendor implementations do not know
worktree metadata.

## 5. Workspace record schema

Actual schema-v1 shape at
`.ai/tasks/<task-id>/workspaces/<workspace-id>.json`:

```json
{
  "schema_version": 1,
  "workspace_id": "workspace_8b735ae86ab54ad5a2a720fb2879607c",
  "project": "demo",
  "task_id": "task_f7d0f2e5e54d4dc58b96f5f7d7dc915e",
  "attempt": 1,
  "repository": "demo",
  "path": ".virtuoso/worktrees/demo/task_f7d0f2e5e54d4dc58b96f5f7d7dc915e/attempt-1-2879607c",
  "branch": "virtuoso/task/f7d0f2e5e54d/attempt-1-2879607c",
  "base_revision": "87c8c537dd4a7ac41e04f9ed5ebce9afbf5588ba",
  "created_at": "2026-08-12T12:00:00+00:00",
  "status": "completed",
  "owner_run_id": "run_e199acdde9954115aa549d611a456468",
  "owner_supervisor_id": "supervisor_18f...",
  "completed_at": "2026-08-12T12:00:04+00:00",
  "changed_files": ["src/example.py"],
  "insertions": 4,
  "deletions": 1,
  "git_status": " M src/example.py\\u0000",
  "last_error": null
}
```

Repository and worktree paths are stored relative to projects root. Existing
task/run records missing every workspace field parse with safe `None`/empty
defaults and are not rewritten.

## 6. Workspace lifecycle

```text
creating ──► ready ──► in_use ──► completed
    └──────────┴────────┴────────► invalid
```

- `creating`: durable record exists before external Git mutation.
- `ready`: worktree, sparse checkout, common directory, and branch validated.
- `in_use`: linked to the current durable run.
- `completed`: execution ended and status/diff statistics were collected.
- `invalid`: creation, validation, or final diff collection failed.

`completed` is an execution-workspace state, not a merge/review decision.
Malformed records are surfaced as issues and never auto-repaired.

## 7. Git worktree implementation

`GitWorktreeManager` verifies that the canonical project is exactly the Git
toplevel, resolves a usable `HEAD`, creates a unique linked worktree/branch, and
uses sparse checkout patterns `/*` and `!/.ai/`. Thus tracked `.ai` history is
not materialized as a second independent coordination tree in the task CWD.

After creation it validates:

- worktree and canonical real paths;
- containment inside configured projects/worktree roots;
- expected repository toplevels;
- equal Git common directories; and
- the expected current branch.

Startup never runs `git worktree prune`. Cleanup is a preserve-first no-op.

## 8. Branch model

```text
virtuoso/task/<first-12-internal-task-id>/attempt-<n>-<workspace-uuid-suffix>
```

Only validated internal IDs are used. User task titles never influence branch
or filesystem names. Unique UUID suffixes make concurrent creation
collision-resistant. Automatic branch deletion is absent.

## 9. Base revision policy

The manager records canonical `HEAD` immediately before worktree creation and
passes that exact commit to `git worktree add -b`. Uncommitted canonical changes
are not copied or guessed. A later retry creates a new workspace and resolves
its own current `HEAD`, while the earlier base remains durable in history.

## 10. Dirty repository policy

The safe default in worktree mode is `BLOCK`.

Git porcelain status includes staged, unstaged, and untracked user-code paths.
Canonical `.ai` changes are excluded because they are coordination state. Any
other dirty path produces `workspace_dirty_repository`; the task becomes
`blocked`, no agent starts, and user files are untouched. A non-Git project or a
repository without usable `HEAD` similarly blocks with a normalized workspace
error. There is no silent shared-mode fallback.

## 11. Agent CWD behavior

`BaseAgentAdapter.execute` accepts optional `execution_path`. In worktree mode:

- command construction and `ProcessRunner.cwd` use the validated task worktree;
- the canonical task Markdown and `.ai` context paths remain absolute prompt
  inputs; and
- the prompt explicitly instructs the agent to edit only the current isolated
  workspace.

Shared mode passes no execution path and retains the original canonical CWD.

## 12. `.ai` coordination-state behavior

Canonical `projects/<project>/.ai/` remains the coordination source of truth.
Workspace metadata is stored there, while source worktrees live under the
projects-root runtime `.virtuoso/worktrees/` tree. Task Markdown is read from
the canonical durable location. Worktrees do not receive a copied live `.ai`;
tracked historical `.ai` paths are excluded by sparse checkout.

## 13. Parallel supervisor architecture

```text
single active supervisor lease
             │
             ▼
    scan/recover durable tasks
             │
             ▼
 select <= MAX_PARALLEL_TASKS
             │
     ┌───────┼────────┐
     ▼       ▼        ▼
 worker A  worker B  worker N
 claim     claim     claim
 workspace workspace workspace
 execute   execute   execute
 finalize  finalize  finalize
 outbox    outbox    outbox
```

The lease still ensures one active local supervisor. Its worker pool does not
weaken claim/lock/outbox durability. Exceptions are isolated per future and
logged; in-memory active IDs are visibility only.

## 14. MAX_PARALLEL_TASKS

`VIRTUOSO_MAX_PARALLEL_TASKS` is a positive integer and defaults to `1`.
`TaskSupervisor` creates a bounded `ThreadPoolExecutor` only when it selected
multiple candidates. Tests with five tasks and a bound of two observe at most
two active fake agents.

## 15. Claim safety

`TaskStore.claim_for_workspace` performs `queued -> running` under the task
lock before any Git operation. It refuses non-queued state and an existing
active run. A ten-caller test produces one workspace/execution and nine
controlled `task_not_runnable` outcomes.

Workspace creation failure is finalized as blocked without starting an agent.

## 16. Git repository locking

Linked worktrees share Git common metadata. Worktree addition, branch creation,
and sparse-checkout setup run under:

```text
<git-common-dir>/virtuoso-worktrees.lock
```

The `FileLock` is token-owned, PID-aware, stale-recoverable, and short-lived.
Agent file editing does not hold this repository lock or a project-global lock.
Concurrent worktree creation tests produce distinct valid branches/worktrees
without repository corruption.

## 17. Same-project parallelism

In worktree mode the supervisor may select multiple queued tasks from one
project. Each receives a distinct path and branch, so their writes are isolated.
The canonical checkout remains unchanged. In shared mode candidate selection
still permits only one task per project, even when the global parallel bound is
greater than one.

Different projects may run concurrently in either mode.

## 18. Retry workspace semantics

Manual or supervisor-level retry requeues the task, increments the outer
attempt on the next run, and creates a new clean workspace generation. Attempt
1's worktree/branch/diff remain preserved while attempt 2 receives a distinct
path and branch. No prior dirty changes are copied into the retry.

## 19. Fallback workspace semantics

Agent fallback inside one orchestration attempt reuses that attempt's workspace.
Every fallback adapter still has its own durable run. The fallback can inspect
and continue the first adapter's partial edits. This explicit policy differs
from a supervisor retry and carries the known risk that fallback sees uncertain
prior mutations.

## 20. Cancel semantics

Cancellation resolves the selected task's active run/process; it does not
signal other pool workers. A parallel test cancels task A while task B succeeds.
Both workspaces are finalized for status/diff visibility and remain on disk.

## 21. Supervisor takeover/recovery

Run records now optionally carry workspace ID, relative path, branch, and base
revision. Workspace records carry run/supervisor ownership. Takeover recovery
validates this durable link:

- a live same/unknown process identity is not duplicated, even if workspace
  validation raises an issue;
- a dead run with missing/invalid workspace is blocked and surfaced;
- no workspace is recreated, reset, or removed during recovery; and
- queued tasks continue after takeover using new workspaces.

A standby-takeover integration test preserves the crashed run's workspace,
blocks that uncertain run, executes a separate queued task exactly once, and
keeps run history intact.

## 22. Workspace preservation/cleanup

The default and only policy in this phase is `PRESERVE`. Completion,
cancellation, failure, supervisor crash, and takeover do not remove worktrees or
branches. `cleanup_workspace` is intentionally a no-op. No prune, branch delete,
reset, or merge command exists in the execution flow.

## 23. Diff/stat collection

At execution end, the manager records:

- sorted changed paths from base diff plus porcelain status;
- aggregate numeric insertions and deletions;
- bounded raw porcelain status; and
- completion timestamp/status.

Full diffs and full agent stdout/stderr are not embedded in workspace state.
Binary `-` numstat values are safely ignored in numeric totals.

## 24. Web visibility

The dashboard shows supervisor active-task count as `active / maximum` and a
workspace table with project, task, status, branch, base/path, and change counts.
Task detail includes the latest workspace plus all generations. Read-only
`GET /workspaces` returns durable workspace records. Output is HTML escaped and
there are no workspace mutation, cleanup, commit, or merge endpoints.

## 25. Telegram visibility

Existing authorized `/status <task-id>` output includes latest workspace ID,
branch, status, and changed-file/insertion/deletion counts. `/supervisor` shows
active task count against the configured maximum. No new mutation command was
added.

## 26. Events/outbox interaction

Existing terminal task events remain the durable delivery contract; no
workspace-event explosion was added. Terminal outbox payloads now include
workspace ID, relative path, branch, and base revision. Every parallel terminal
event keeps its stable unique `event_id`; audit deduplication remains intact.

Plugin manifests may choose `task_workspace` explicitly. Legacy `project` still
means canonical project, while `canonical_project` is its unambiguous alias.
Workspace-aware plugins receive the event metadata and
`VIRTUOSO_WORKSPACE_PATH`; path containment and existence are validated.

## 27. Security/path containment

- Task/workspace identifiers must match bounded internal safe patterns.
- Absolute metadata paths, `../`, and resolved paths outside configured roots
  are rejected.
- `resolve()`/realpath containment rejects symlink escape.
- Expected Git toplevel, common directory, and branch are checked.
- User titles never become paths or refs.
- Git/process execution uses argv and never `shell=True`.
- Dirty user changes are blocked, never stashed/reset/deleted.
- Corrupt workspace JSON is visible and never rewritten automatically.

## 28. Tests added

New test files:

- `tests/test_workspaces.py` — 9 tests covering creation, base/branch, tracked
  `.ai` exclusion, two-worktree isolation, dirty and non-Git failure, absolute/
  traversal/symlink containment, completion diff/stat, concurrent Git metadata,
  and corrupt-record preservation.
- `tests/test_worktree_execution.py` — 9 tests covering same-project parallel
  execution, max bound, ten-way claim safety, failure-before-agent, clean retry
  generations, shared fallback workspace, cancel isolation, missing-workspace
  recovery, and standby takeover preservation.

Extended tests:

- `tests/test_configuration.py` — workspace/parallel defaults, environment, and
  validation.
- `tests/test_scripts.py` — explicit task-workspace plugin CWD and containment.
- `tests/test_gateways.py` — Web workspace endpoint/table/detail escaping and
  Telegram workspace status.
- `tests/test_supervisor.py` — compatibility of supervisor constructor and
  legacy behavior under the new bound.
- `tests/test_smoke.py` — real temporary Git repository with two concurrent fake
  agents, distinct preserved worktrees, unchanged canonical tree, delivered
  outbox, and unique audit IDs.
- `tests/fakes.py` — optional execution-path-compatible fake adapter signatures.

## 29. Full test results

Command:

```text
python3 -m unittest discover -s tests -v
```

Result:

```text
Ran 140 tests in 10.660s
OK (skipped=1)
```

The one normal sandbox skip is the loopback-socket Web smoke. It was then run
with explicit local-socket permission:

```text
VIRTUOSO_REQUIRE_SOCKET_SMOKE=1 python3 -m unittest discover -s tests -p 'test_smoke.py' -v
Ran 11 tests in 1.277s
OK
```

## 30. Parallel smoke result

`test_parallel_worktree_execution_preserves_canonical_and_audit` uses a real
temporary Git repository and `max_parallel_tasks=2`. Two queued same-project
tasks reached the fake adapter concurrently, used distinct worktrees, wrote
isolated files, succeeded, retained completed workspace records/paths, delivered
two terminal outbox records, and produced two unique audit event IDs. Canonical
`source.txt` remained `canonical` and gained no agent-created files. Result:
`PASS`.

## 31. Git commits

- `a9287a4` — `feat: add git worktree workspace isolation`
- `12cffcb` — `feat: add bounded parallel worktree execution`
- `e4f6e43` — `fix: harden workspace recovery and visibility`
- `e95b296` — `test: verify parallel worktree isolation smoke`
- `be99f61` — `docs: define worktree isolation contract`
- final report commit — contains this report; see final `git log --oneline`.

## 32. Backward compatibility

- Default workspace mode is `shared` and maximum parallel tasks is `1`.
- Root entrypoints and independent supervisor CLI are unchanged.
- Existing project `.ai` files and task/run/outbox records are not migrated or
  rewritten.
- New run workspace fields are optional; tasks with no workspace metadata remain
  readable and visible.
- Existing project lock serialization remains in shared mode.
- Existing plugin `working_directory=project` remains canonical-project CWD.
- Existing VCS coordination commit policy is unchanged.
- Worktree mode is explicit opt-in and controlled failure never silently changes
  execution mode.

## 33. Remaining risks

- Preserved worktrees/branches consume disk and Git metadata indefinitely until
  an explicit operator cleanup policy is designed.
- Sparse-checkout support is required in worktree mode; an unsupported Git
  version produces a preserved invalid workspace and blocks execution.
- Workspace JSON creation and Git worktree creation cannot be one filesystem
  transaction. A crash between them leaves visible `creating`/invalid metadata
  or a preserved Git artifact for operator inspection.
- Fallback agents share partial mutations by design.
- `git status`/diff collection is bounded in persisted text but may still take
  time in very large repositories.
- The local thread pool is not a distributed scheduler. Process cancellation and
  PID identity retain previously documented platform limits.
- No validation/review policy determines whether succeeded workspace changes are
  correct or mergeable.

## 34. Deliberately not implemented

- automatic commit, review, merge, rebase, conflict resolution, or main update;
- automatic cleanup, `git worktree prune`, worktree removal, branch deletion, or
  retention scheduler;
- agent capability routing, planner, DAG, reviewer, or approval gates;
- same-workspace multi-agent parallel editing;
- distributed/remote workers, Redis, Celery, Kafka, database, Kubernetes, or
  microservices;
- plugin marketplace or WebSocket live logs.

## 35. NEXT_FIXES

- Add an explicit read-only diagnostic for Git versions lacking per-worktree
  sparse-checkout support before a task is claimed.
- Surface `creating` workspaces left by a crash as a dedicated operator issue
  category with suggested manual inspection commands.
- Bound/normalize stored porcelain status by complete record boundaries rather
  than a simple character limit.
- Add platform-specific process-cancellation coverage for Windows without
  claiming unsupported identity guarantees.

## 36. NEXT_ARCHITECTURE

- Design an explicit, auditable operator cleanup contract with retention,
  branch/worktree ownership validation, dry-run, and preserve-on-uncertainty.
- Define a review/validation boundary between execution success and a future
  publish/merge operation.
- Add a repository capability probe so workspace backends can be selected by
  declared support without coupling core to Git.
- Consider durable scheduling fairness when bounded parallel queues grow across
  many projects; keep filesystem state authoritative.

## 37. NEXT_FEATURES

- Read-only workspace diff/patch inspection in the operator UI.
- Explicit operator-triggered snapshot commit on the task branch.
- A later, separately approved review-and-merge workflow with conflict
  visibility and no automatic main mutation by default.
- Optional capability-aware agent selection, planning, task DAGs, and approval
  gates only after the isolation/review boundary is proven stable.
