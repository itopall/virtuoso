# Pilot Runtime-State Hygiene Report

## 1. Executive Summary

Virtuoso now separates canonical project Git content from mutable coordination
state. New runtime writes target
`<projects-root>/.virtuoso/projects/<project>`; they no longer target the
canonical repository's `.ai` directory. The change preserves the existing
store/service model, product filtering, isolated worktrees, validation, review,
publish and remote-disabled boundaries.

## 2. Real Host Evidence

The controlled pilot completed task `task_88e719bf9fe74783842a12b237c0b0cd`,
snapshot `54ad57dd5848f2a7376294639317b7e08a26a962`, publish
`publish_775a0ae1a4b04ffc9e98d787ac2dad8e`, and advanced canonical target HEAD to
`292309be62725b770c06f8e302b68cb2aa615846`. The published commit contained only
`modulus.py` and `test_modulus.py` (32 insertions). Afterward, canonical Git
reported legacy Virtuoso dirtiness in `.ai/handoff.md`, `.ai/log.jsonl`,
`.ai/outbox`, `.ai/tasks`, and a deleted `.ai/.CONTEXT*.tmp`. That evidence
isolated the remaining defect to metadata placement, not product staging.

## 3. Root Cause

`ProjectStore` assigned `ai_dir` to `<canonical>/.ai` and derived task, asset,
decision, outbox, log, handoff, metadata and lock paths from it. All higher-level
stores received that same object, so task execution, context creation, audit,
review and publish bookkeeping atomically updated files inside the Git working
tree. Product filters kept those paths out of snapshots, but could not keep the
canonical worktree clean. Atomic writers also created their same-directory
temporary files under canonical `.ai`.

## 4. Existing `.ai` Ownership Map

| Class | Paths/responsibility | New treatment |
|---|---|---|
| A: project-authored input | `.ai/CONTEXT.md`, `.ai/conventions.md`, `.ai/routing.json`, `.ai/review-routing.json`, `.ai/plan-validation.json` | Remains canonical, optional and explicitly versionable; read-only to normal runtime bookkeeping |
| B: durable runtime state | tasks/runs/attempts, workspaces, validation, review, publish, artifacts, plans, managed policy history, decisions, operations, audit/log, outbox, handoff, metadata, remote and cleanup records | Moved to external per-project state |
| C: generated/transient | locks and atomic `.*.tmp` files | Created below external state; locks/temp excluded from durable snapshots/backups as appropriate |
| D: compatibility/legacy | old canonical `.ai/tasks`, `.ai/outbox`, `.ai/log.jsonl`, `.ai/handoff.md`, `.ai/meta.json`, managed subtrees and stale temp files | Read/adopted copy-only; never overwritten or deleted automatically |

`handoff.md` previously mixed a template with appended runtime history. Its
mutable role is now external. Legacy content is copied as the external handoff
baseline; normal updates append only there.

## 5. New State Boundary

```text
<projects-root>/<project>/
  product/source Git tree
  .ai/                         optional project-authored inputs

<projects-root>/.virtuoso/projects/<project>/
  tasks/ assets/ decisions/ outbox/ goals/ operations/
  policy/ cleanup/ remote-delivery/ locks/
  handoff.md log.jsonl meta.json legacy-adoption.json

<projects-root>/.virtuoso/worktrees/<project>/...
<projects-root>/.virtuoso/integration/<project>/...
```

The existing `.virtuoso` operational boundary is reused; no host- or
project-specific absolute path is embedded in core logic.

## 6. Legacy Compatibility/Migration

On first `ProjectStore` initialization, known legacy runtime paths are copied
under a per-project adoption lock. Each regular file is copied atomically without
following symlinks or replacing an existing peer. A versioned
`legacy-adoption.json` records source-relative names and SHA-256 values.

The operation is restart-idempotent. A crash before the manifest can be retried
because identical destination files are accepted. A different existing file,
invalid manifest, symlink, non-regular source, or destination mismatch raises a
typed fail-closed error. Canonical legacy sources are left untouched. Legacy
backups and release probes retain read compatibility; new backups store project
runtime state outside the cloned repository.

## 7. Atomic Write and Temp File Handling

Atomic create/replace behavior remains same-directory and `shell=False`, but the
destination directory is now external state. Normal `finally` cleanup removes
temporary peers. A process crash may leave a bounded hidden temp file in external
state, never as a product change. Backups and coordination snapshots exclude
temporary and lock files. Legacy canonical stale temps are not silently deleted;
the read-only host verifier reports them.

## 8. Canonical Git Cleanliness Contract

Task submission/execution, execution-context creation, snapshot, review accept,
publish proposal and integration preflight do not change canonical Git status.
Explicit publish advances the target through the intended Git commit and leaves
the working tree clean. Worktree creation and publish preflight now inspect all
canonical tracked/untracked paths instead of exempting `.ai`; project-authored
input changes are therefore preserved and treated as genuine dirtiness.

## 9. User Change Preservation

No reset, clean, checkout, automatic stash or overwrite was added. Existing
tracked and untracked user changes cause the existing dirty-target/workspace
guard to stop the operation. Regression tests prove both file classes retain
their exact content.

## 10. Snapshot/Review/Publish Interaction

`ProductArtifactFilter` and `.ai` exclusion from product snapshots remain
unchanged. External state cannot enter a product worktree or snapshot because it
is outside the repository. Validation, review freshness, integration staging,
explicit authorization and no-automatic-publish behavior are unchanged.

## 11. Durability and Recovery

External records remain persistent across service reconstruction and are still
read by task detail, replay, audit, review and publish stores. Per-project state
is included in quiescent backup/restore. Legacy backup payloads restore into the
new external boundary. Cleanup/retention records use the new project state root;
worktree and integration retention behavior is unchanged.

## 12. Security Review

- State roots are derived from validated project names under the configured
  projects root.
- Existing symlink/path-containment rejection is retained and extended to state
  and migration paths.
- Migration follows no symlink and overwrites no record.
- Atomic copies use regular-file checks, bounded streaming and no shell.
- Runtime directories are created non-world-writable under the existing
  service-owned `.virtuoso` boundary.
- Authorization, routing, validation, review, publish, remote and systemd models
  are unchanged.

## 13. Tests Added

Regressions cover external task/audit/outbox/handoff/atomic state, canonical
cleanliness across the complete mutation/publish lifecycle, unittest execution,
product-only commits, tracked/untracked user changes, restart durability,
legacy adoption and idempotence, deterministic conflict refusal, symlink escape,
multiple-project isolation, concurrent-task behavior, backup/restore,
cleanup/retention placement and host-verifier PASS/WARN/FAIL classification.

## 14. Focused Tests

The focused project/store/task/worktree/snapshot/review/publish/cleanup/backup/
release set passed **135 tests** in 32.851 seconds. It includes the realistic
mutation-through-publish lifecycle and the legacy adoption/state-path cases.

## 15. Full Suite

The full suite passed **498 tests** in 133.594 seconds. The run included the
required real loopback socket smoke (`VIRTUOSO_REQUIRE_SOCKET_SMOKE=1`).

## 16. Invariant Tests

The production-readiness invariant suite passed **11 tests** in 0.337 seconds.
`py_compile` passed for all Python files under `virtuoso`, `scripts` and `tests`;
`bash -n` passed for all shell scripts under `scripts`; and `git diff --check`
passed.

## 17. Git Commits

- `d53b176` — `fix: isolate runtime state from canonical repositories`
- The documentation/report commit containing this report is identified in the
  final handoff response.

## 18. Remaining Risks

- The first adoption is copy-only by design, so existing hosts remain canonically
  dirty until an operator verifies the new copy and separately reconciles known
  legacy paths.
- `.ai/handoff.md` historically mixed template and runtime history; it is treated
  as legacy runtime during adoption. Operators must preserve any intentionally
  authored content before restoring/removing the tracked legacy file.
- A crash can leave external hidden temp files. They do not affect Git or product
  snapshots, but disk monitoring remains required.
- No Git history is rewritten and no generic automatic legacy cleanup is
  attempted.

## 19. Exact Operator Update Procedure

1. Enter maintenance, wait for all work to settle, create a quiescent backup and
   verify it. The updated backup code can read old `.ai` state before adoption.
2. Stop the service and confirm it is inactive.
3. Prepare and validate the exact new release using the existing controlled
   release workflow; do not change `/etc` or shared project state manually.
4. Activate the exact release and start it while maintenance remains enabled.
5. For every admitted project with legacy runtime paths, confirm
   `<projects-root>/.virtuoso/projects/<project>/legacy-adoption.json` is readable.
   A fresh project with no legacy runtime paths does not need an adoption
   manifest. If `legacy_state_conflict`, manifest mismatch, or symlink rejection
   appears, stop and recover from inspected backup evidence; never choose a side
   by time.
6. Compare recorded SHA-256 values with the preserved legacy files. Archive known
   untracked runtime paths to an operator-chosen protected quarantine location.
   For tracked runtime paths, restore the committed canonical version only after
   their current runtime content is verified in external state. Do not move,
   delete, ignore or restore project-authored `CONTEXT.md`, `conventions.md`,
   routing, reviewer-routing or plan-validation inputs.
7. Run the host verifier and the Git checks in the next section. Exit maintenance
   only after runtime hygiene passes and all other readiness gates are reviewed.

## 20. Exact Real-Host Verification Procedure

```bash
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/verify_pilot_host.py --json

sudo -u virtuoso git -C /var/lib/virtuoso/projects/<project> \
  status --porcelain=v1 --untracked-files=all

sudo -u virtuoso find \
  /var/lib/virtuoso/projects/.virtuoso/projects/<project> \
  -maxdepth 2 -type f -print
```

Expected verifier result:

- `PASS`: no known Virtuoso runtime dirtiness.
- `WARN`: only unrelated user/project-authored canonical dirtiness.
- `FAIL`: known legacy runtime or atomic-temp paths dirty canonical Git.

For a clean project, `git status --porcelain` prints nothing. Do not make it
empty with `reset --hard`, `clean`, automatic stash/drop, or a blanket `.ai`
ignore rule.
