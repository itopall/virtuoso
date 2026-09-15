# Virtuoso End-to-End Acceptance and Stabilization Report

Verified: 2026-09-14 (Europe/Istanbul)

## Verdict

**The tested Virtuoso source scope is ready for intentional human diff review.** The deterministic acceptance path, no-change provenance regression, full suite, loopback socket smoke, clean-checkout execution, and both persistent real-agent smoke runs passed. The source tree remains uncommitted and unstaged. The separate persistent warehouse pilot has completed and performed an explicitly authorized local plan publish; that was not a Virtuoso source release, remote push, production deployment, or production service change.

## Tested source and preserved initial state

| Item | Result |
|---|---|
| Repository | `/home/vest/virtuoso` |
| Branch / HEAD | `master` / `f58eaa58b9ef9e0ac8ad54a489dac5268a3ea086` |
| Current tracked diff SHA-256 | `231090cea05722b4a49a8d24c1f86e1298b4a6b98d5cac87aa53d33562839871` |
| Current tracked diff | 19 modified files; 894 insertions, 96 deletions |
| Staging area | Empty |
| Diff check | PASS — `git diff --check` |
| Final full suite | PASS — 702/702 tests in 215.384 seconds |
| Plan-publish suite | PASS — 65/65 tests in 40.387 seconds |
| Acceptance E2E + no-change regression | PASS — 2/2 tests in 3.946 seconds |
| Clean checkout | PASS — `python3 app.py` returned `virtuoso-e2e-ok` |
| Commit created | No |
| Production mutation/deploy | None |

## Persistent real-agent smoke — 2026-09-15

The canonical records below remain in two new, unique persistent roots; no existing root was overwritten or deleted. Routing was explicit, fallback was disabled and unused, and each smoke had exactly one task, attempt, run, validation, workspace, snapshot, and pending review. Both isolated fixture repositories are clean at their snapshot commits, have no remotes, and contain no publish/deploy records.

| Agent | Canonical evidence |
|---|---|
| Claude Code `2.1.270` | Root `/home/vest/.local/state/virtuoso/release-smoke-20260914/claude/run-20260914T214947.853258Z-e2cfeeb330ec`; task `task_d2ae8c95631c49de809db465fcf69d9a`; attempt/generation `1/1`; run `run_a707ba51ac4242faa10730676f687a70`, exit `0`; workspace `workspace_de795a8df7b5432a8a97df7e7e1a0a31`; exact workspace `/home/vest/.local/state/virtuoso/release-smoke-20260914/claude/run-20260914T214947.853258Z-e2cfeeb330ec/projects/.virtuoso/worktrees/warehouse-inventory/task_d2ae8c95631c49de809db465fcf69d9a/attempt-1-7e1a0a31`; validation `validation_8a908531975947f2ae61e383266fd43a` passed; snapshot `ee54d8f42be650bb23a1f9c09a1585d5bf0d8f9a`; review `review_c393f1b01f6645e782c51db703457545`, `pending`, `decision=null`; fingerprint `sha256:d9f847319ee6785496c240b6b044739f5a11a035b070034721cf9d26e658d42a`. |
| Codex `0.147.0` | Root `/home/vest/.local/state/virtuoso/release-smoke-20260914/codex/run-20260914T214929Z-22d3e1f5c5d2`; task `task_6e536af2053c474f943659fa6dfda432`; attempt/generation `1/1`; run `run_ecabe826f37045aab7455a8af89a91cd`, exit `0`; workspace `workspace_6ead78de75b048ea8cdf19930a29377c`; exact workspace `/home/vest/.local/state/virtuoso/release-smoke-20260914/codex/run-20260914T214929Z-22d3e1f5c5d2/projects/.virtuoso/worktrees/warehouse-inventory/task_6e536af2053c474f943659fa6dfda432/attempt-1-0a29377c`; validation `validation_63387ac9f01543c7a9153c637042fb4f` passed; snapshot `c69891812d3b3414583d44bd806ad925b0d87685`; review `review_14badcb5c8174d09b57465646cc7ee0f`, `pending`, `decision=null`; fingerprint `sha256:5248f08f32d140ed71a1b807018ac2c2c89954ed0330ca784499d2a693cbca7a`. |

For each chain, the validation workspace fingerprint, review snapshot fingerprint, and independently recomputed fingerprint are identical. Canonical task/attempt/run/workspace/validation/review links and snapshot commits were read directly from the persistent stores. The preserved preflight roots contain no agent task/run records and were not reused. No source publish, plan publish, remote push, deploy, or production/service operation occurred during these smokes.

The initial working tree was already dirty. All pre-existing source, acceptance, canonical-flow, configuration, bootstrap, and report changes were treated as user state and preserved. In particular, `tests/test_acceptance_e2e.py`, `VIRTUOSO_ACCEPTANCE_REPORT.md`, and `PROJECT_STATE.md` already existed as untracked files at the start of this verification. `config/authorization.json` was already modified and `config/authorization.json.pre-pilot` was already untracked; their SHA-256 values remained respectively:

- `c7ccae882abd8eb6ee99402bc586f1a7ba88ac1f71f6df97dcf2d8e43661004f`
- `ddfcfdfa6c21cbd5d716f75dc6c80eb1bc93e8661ac756a1ee0826e900260079`

The pre-existing uncommitted diff covered:

- protected authorization changes in `config/authorization.json` and the untracked `config/authorization.json.pre-pilot`;
- the canonical-flow fixes in `virtuoso/core/task_service.py`, `virtuoso/vcs/base.py`, `virtuoso/vcs/git.py`, and `virtuoso/vcs/worktree.py`, with regressions in `tests/test_git_adapter.py`, `tests/test_task_service.py`, `tests/test_reviews_snapshot.py`, and `tests/test_worktree_execution.py`;
- `virtuoso/core/artifact_service.py`: prior rework snapshot as comparison-only execution evidence.
- `virtuoso/gateways/web.py`: explicit current-checkpoint and next-action guidance.
- `tests/test_acceptance_e2e.py`: one consolidated, isolated goal-to-publish runnable-output acceptance test.
- `tests/test_plan_evolution.py`: human-decision versus scheduler-action UX regressions.
- `tests/test_worktree_execution.py`: rework comparison/dependency-separation regression.
- `PROJECT_STATE.md`, this report, and the pre-existing reconciliation/bootstrap artifacts listed by `git status`.

The final provenance correction additionally covers `virtuoso/core/plan_publish.py`, `virtuoso/vcs/base.py`, `virtuoso/vcs/publish.py`, and their regressions in `tests/test_plan_publish.py` and `tests/test_reviews_snapshot.py`. No authorization file was edited as part of the correction.

This verification added only the following functional deltas on top of that preserved state:

- `virtuoso/storage/task_store.py`: reject finalization from a run that is no longer the task's active run, while retaining idempotent replay of already-finalized runs.
- `tests/test_task_store.py`: reproduce and lock down the late orphan-result race, including continued successful finalization of the current run.
- `tests/test_reviews_snapshot.py`: prove concurrent contradictory review decisions yield exactly one canonical terminal review/outbox event.
- `PROJECT_STATE.md` and this report: refresh evidence only.

## Final validation commands and outcomes — 2026-09-14

| Command/scope | Exit | Result |
|---|---:|---|
| Full discovery with required socket smoke | 0 | 702/702 passed in 215.384s |
| `python3 -m unittest test_plan_publish -v` | 0 | 65/65 passed in 40.387s |
| Clean-checkout E2E plus accepted no-change-root integration regression | 0 | 2/2 passed in 3.946s |
| Clean checkout application command | 0 | `python3 app.py` returned `virtuoso-e2e-ok` |
| `git diff --check` | 0 | No whitespace errors |

The retained full-suite log also contains an earlier 702-test attempt that failed on an environment-sensitive `__pycache__` assertion. The recorded final rerun passed all 702 tests; the table above reports that final result.

## Historical commands and outcomes — 2026-09-09

| Command | Exit | Result |
|---|---:|---|
| `VIRTUOSO_AUTHORIZATION_CONFIG=config/authorization.json.pre-pilot VIRTUOSO_WEB_PRINCIPAL=operator:local VIRTUOSO_REQUIRE_SOCKET_SMOKE=1 python3 -m unittest discover -s tests -p 'test_*.py' -v` (live baseline) | 0 | 693/693 passed in 193.306s |
| `PYTHONPATH=tests VIRTUOSO_AUTHORIZATION_CONFIG=config/authorization.json.pre-pilot VIRTUOSO_WEB_PRINCIPAL=operator:local python3 -m unittest test_task_store.TaskStoreTests.test_late_orphan_result_cannot_finalize_a_new_active_run -v` (before fix) | 1 | Regression reproduced: stale orphan result was not rejected |
| `PYTHONPATH=tests VIRTUOSO_AUTHORIZATION_CONFIG=config/authorization.json.pre-pilot VIRTUOSO_WEB_PRINCIPAL=operator:local python3 -m unittest test_task_store.TaskStoreTests.test_late_orphan_result_cannot_finalize_a_new_active_run test_task_store.TaskStoreTests.test_run_finalization_is_idempotent_and_delivery_link_is_durable test_task_store.TaskStoreTests.test_cancel_request_wins_success_and_failure_finalization test_supervisor.TaskSupervisorTests.test_cancel_request_wins_race_before_success_is_persisted test_supervisor.TaskSupervisorTests.test_orphan_retry_policy_requeues_only_with_budget -v` | 0 | 5/5 passed after fix |
| `PYTHONPATH=tests VIRTUOSO_AUTHORIZATION_CONFIG=config/authorization.json.pre-pilot VIRTUOSO_WEB_PRINCIPAL=operator:local python3 -m unittest test_reviews_snapshot.ReviewSnapshotTests.test_concurrent_conflicting_review_decisions_have_one_authoritative_event test_reviews_snapshot.ReviewSnapshotTests.test_concurrent_same_review_decision_has_one_authoritative_event test_task_store.TaskStoreTests.test_late_orphan_result_cannot_finalize_a_new_active_run -v` | 0 | 3/3 passed |
| `PYTHONPATH=tests VIRTUOSO_AUTHORIZATION_CONFIG=config/authorization.json.pre-pilot VIRTUOSO_WEB_PRINCIPAL=operator:local python3 -m unittest test_acceptance_e2e.VirtuosoAcceptanceE2ETests.test_goal_to_explicit_publish_produces_runnable_clean_checkout -v` | 0 | Consolidated lifecycle passed |
| `PYTHONPATH=tests VIRTUOSO_AUTHORIZATION_CONFIG=config/authorization.json.pre-pilot VIRTUOSO_WEB_PRINCIPAL=operator:local python3 -m unittest test_plan_evolution.PlanEvolutionTests.test_visualization_distinguishes_scheduler_work_from_human_review test_plan_evolution.PlanEvolutionTests.test_visualization_escapes_status_dependencies_and_historical_versions -v` | 0 | 2/2 passed |
| `PYTHONPATH=tests VIRTUOSO_AUTHORIZATION_CONFIG=config/authorization.json.pre-pilot VIRTUOSO_WEB_PRINCIPAL=operator:local python3 -m unittest test_worktree_execution.WorktreeExecutionTests.test_rework_context_carries_rejected_snapshot_as_comparison_only -v` | 0 | Rework evidence regression passed |
| `PYTHONPATH=tests VIRTUOSO_AUTHORIZATION_CONFIG=config/authorization.json.pre-pilot VIRTUOSO_WEB_PRINCIPAL=operator:local VIRTUOSO_REQUIRE_SOCKET_SMOKE=1 python3 -m unittest test_acceptance_e2e test_plan_scheduler_phase_d test_outbox test_task_store test_reviews_snapshot test_plan_publish test_supervisor.TaskSupervisorTests.test_automatic_retry_respects_taxonomy_delay_and_limit test_supervisor.TaskSupervisorTests.test_fallback_and_supervisor_retry_remain_separate test_supervisor.TaskSupervisorTests.test_cancel_request_wins_race_before_success_is_persisted test_supervisor.TaskSupervisorTests.test_standby_waits_for_healthy_owner_then_takes_over test_worktree_execution.WorktreeExecutionTests.test_dependency_snapshot_equal_to_base_is_valid_noop_composition test_worktree_execution.WorktreeExecutionTests.test_same_project_tasks_execute_in_parallel_in_distinct_worktrees test_worktree_execution.WorktreeExecutionTests.test_rework_context_carries_rejected_snapshot_as_comparison_only test_worktree_execution.WorktreeExecutionTests.test_standby_takeover_preserves_workspace_and_does_not_duplicate_run` | 0 | 114/114 isolated acceptance/recovery tests passed in 71.629s |
| `python3 /tmp/virtuoso-real-agent-smoke.py` (first harness attempt) | 1 | Test-harness import path error before Virtuoso or an agent started |
| `python3 /tmp/virtuoso-real-agent-smoke.py` (corrected harness) | 0 | Real Claude task, validation, immutable snapshot, pending review passed |
| Final full-suite command shown above | 0 | 695/695 passed in 200.162s; loopback socket smoke included |
| `systemctl show virtuoso.service -p ActiveState -p SubState -p UnitFileState -p MainPID --no-pager` | 0 | `inactive/dead`, disabled, `MainPID=0` (read-only) |
| `git diff --check` | 0 | No whitespace errors |

The only smoke harness failure was the initial `/tmp` script import path omission. It was classified as a test-harness reliability error and corrected without changing Virtuoso. The intentionally injected `audit unavailable` traceback in outbox tests is expected failure-path evidence; those tests passed.

Historical failure classification for the 2026-09-09 run:

- **Virtuoso application defect:** stale orphan run completion could overwrite a newer active attempt; reproduced, fixed, and regression-tested.
- **Generated project defect:** none observed. Deterministic clean-checkout output and the real-agent generated unittest both ran successfully.
- **Test reliability/harness defect:** the first real-agent harness lacked the source import path; corrected before the agent started.
- **Environment/agent quota or access:** none blocking. Claude, Codex, and Node probes succeeded; Claude completed without fallback.
- **Designed approval boundary:** the persistent pilot warehouse review is pending and was intentionally not auto-decided.

## Acceptance matrix

| Scenario | Status | Evidence |
|---|---|---|
| A. Normal flow | PASS | New `test_goal_to_explicit_publish_produces_runnable_clean_checkout` proves no tasks before approval, approval/activation separation, idempotent activation, dependency progression, explicit publish, and clean-checkout execution of `python3 app.py`. |
| B. Scheduling/idempotency | PASS | `test_plan_scheduler_phase_d`, `test_planner_dag`, supervisor claim races, and outbox tests prove current accepted prerequisite gating, validation/process-success insufficiency, bounded concurrency, and idempotent reconciliation/delivery. |
| C. Agent failures | PASS | Agent, routing, process, and supervisor suites cover quota fallback, unavailable runtime, timeout, nonzero exit, bounded retry, cancellation, capability-restricted fallback, and late terminal races. The new orphan regression proves an expired old run cannot finalize over a newer active run. |
| D. Workspace/composition | PASS | Worktree and plan DAG suites cover canonical/parallel isolation, base-equal no-op snapshots, multi-dependency composition, controlled conflicts, and external coordination paths excluded from product VCS operations. |
| E. Validation/review | PASS | Snapshot/review tests bind attempt/workspace/snapshot/fingerprint, reject stale post-validation changes and finalized old reviews, block failed validation, deduplicate repeated identical decisions, and serialize contradictory concurrent decisions to one canonical event. |
| F. Rework | PASS | Existing canonical rework tests plus the new comparison-evidence regression prove new isolated attempts, preserved feedback, accepted-only dependency metadata, and rejected snapshot use solely for comparison/repair. |
| G. Interruption/recovery | PASS | Supervisor restart/takeover, process identity, outbox crash windows, missing-event reconstruction, corrupt-record quarantine, and stale orphan-result rejection pass without host reboot or production service changes. |
| H. Integration/publish | PASS | Consolidated acceptance and publish suites integrate accepted node snapshots, block publish until explicit preflight/authorization, preserve failure state, and make repeated publish idempotent in isolated Git repositories. |
| Real agent boundary | PASS | Persistent Claude Code 2.1.270 and Codex 0.147.0 records above each show one explicit fallback-disabled attempt, successful run/validation, immutable snapshot, pending review with `decision=null`, and equal validation/snapshot/recomputed fingerprints. |
| Production deploy | NOT RUN | Explicitly outside authorization and unnecessary for isolated acceptance. |

## Defects found and fixed

### Valid no-change snapshots failed plan provenance validation

Root cause: a valid read-only/no-change node records `snapshot_commit == base_revision`, while the previous plan integration path expected every snapshot commit to have `base_revision` as its sole parent. It therefore rejected valid root inspection evidence with `plan_snapshot_provenance_invalid`.

Fix: the plan layer marks a snapshot as no-op only when snapshot and base are equal, changed-files is empty, and insertions/deletions are both zero. The Git layer verifies commit existence and tree identity and skips applying the no-op source. Changed snapshots retain the exact-single-parent requirement. Missing or corrupt review, validation, fingerprint, completion, commit, or tree evidence fails closed. No fake parent was added to product history and no Git history rewrite was performed; a temporary negative-test commit exists only to prove invalid parentless evidence is rejected.

Known limitation: a plan in which every node is no-op has no defined integration/publish semantics yet and currently ends with `plan_integration_commit_failed`. This does not affect the verified no-op root plus changed downstream scenario.

### Late orphan result could overwrite a newer attempt

Root cause: `TaskStore.finish_run()` made already-finalized calls idempotent but did not verify that an unfinalized run was still the task's `active_run_id`. After orphan recovery and a new claim, a late success/failure from the old run could clear the new run identity and finalize the task with stale evidence.

Fix: unfinalized run completion now fails with the typed `InvalidTaskTransition` error `Run is no longer active` unless the run identity is current. The regression first failed before the fix, then proved the new run remains `running`, the old run remains `orphaned`, no stale terminal outbox event appears, and the current run can still finish successfully. Existing cancel-wins and finalized-run idempotency tests remain green.

### Contradictory concurrent review decisions lacked explicit acceptance evidence

The review store already serialized decisions, but the suite only proved concurrent repetitions of the same decision. A new regression races `accepted` against `rework_requested` and proves exactly one succeeds, the other receives `InvalidReviewTransition`, and exactly one matching terminal review/outbox event remains. No approval semantics were changed.

### Rework scope-loss risk

Root cause: canonical rework correctly starts from accepted dependency snapshots, but the latest rejected task snapshot was not automatically present in the next immutable execution context. An agent could therefore satisfy narrow feedback while unintentionally losing prior unaccepted task scope, as occurred during the historical foundation rework.

Fix: the latest canonical `rework_requested` review now contributes its review, workspace, and snapshot identities under a clearly labeled **comparison evidence only** section. It never enters `workspace.dependency_snapshots`, never releases downstream work, and never becomes accepted evidence. Corrupt review history fails closed. A regression verifies the context and empty dependency list independently.

### Ambiguous operator checkpoint

Root cause: the plan visualization exposed node states and blockers but required the operator to infer whether the next step was a mandatory human decision or an automatable scheduler action.

Fix: the plan page now reports state counts, exact decision requirement, exact next action, and what follows. Pending reviews name their task IDs; ready work is explicitly labeled as requiring no human decision. Historical versions remain read-only. No auto-accept, auto-activation, auto-publish, or policy change was added.

## Deterministic versus real-agent evidence

The 702-test suite uses controlled adapters wherever agent output must be deterministic. It exercises real storage, Git worktrees, validation, snapshot, review, outbox, integration, and publish services in temporary roots. This proves orchestration behavior, not external model quality.

The following is historical evidence only and is superseded by the persistent records above:

- Claude Code `2.1.270`: task `task_70db7fdb42a94c94a43faaa422308a22`; validation passed; review status pending; snapshot `cfd8f4b4b96c83456cfa5f203e345f1af4d993e6`.
- Codex `0.147.0`: task `task_1e2f8b5b663940d78208cfa7d1f1e2e0`; validation passed; review status pending; snapshot `e963fd0279e201f55f7b89101a79f68f44259672`.

Those earlier smoke identities must not be used as current evidence: their temporary canonical root was deleted, so review IDs, literal `decision=null`, and fingerprint links cannot be directly reverified. No canonical record or missing identity has been reconstructed or invented.

## Verified demo commands

Run the complete source acceptance suite:

```sh
cd /home/vest/virtuoso
VIRTUOSO_AUTHORIZATION_CONFIG=config/authorization.json.pre-pilot \
VIRTUOSO_WEB_PRINCIPAL=operator:local \
VIRTUOSO_REQUIRE_SOCKET_SMOKE=1 \
python3 -m unittest discover -s tests -p 'test_*.py' -v
```

Run the consolidated lifecycle proof together with the accepted no-change-root regression:

```sh
cd /home/vest/virtuoso
PYTHONPATH=tests \
VIRTUOSO_AUTHORIZATION_CONFIG=config/authorization.json.pre-pilot \
VIRTUOSO_WEB_PRINCIPAL=operator:local \
python3 -m unittest \
  test_acceptance_e2e.VirtuosoAcceptanceE2ETests.test_goal_to_explicit_publish_produces_runnable_clean_checkout \
  test_plan_publish.PlanPublishTests.test_accepted_no_change_root_snapshot_integrates_and_is_idempotent -v
```

The clean-checkout application command verified inside that test is:

```sh
python3 app.py
```

Expected output: `virtuoso-e2e-ok`.

## Current persistent pilot and production boundary

Read-only verification confirms that the separate persistent `warehouse-inventory` pilot goal and version are completed. Integration `integration_7a978dd57e2b4a54928b93b627dfb95e` is ready, and local plan publish `plan_publish_1bf481150ea44d78baf9b79d126de725` completed at `2026-09-10T18:54:40Z`. The publish produced merge commit and pilot HEAD `b11e4bc77774f4deb74338b261e0a3f935574e05`. The pilot repository is clean and all 48 outbox records are delivered.

That operation was a local publish in the separate generated warehouse pilot repository. It was not a publish of the `/home/vest/virtuoso` source release, a remote push, or a production deployment.

Production remains unchanged: `virtuoso.service` is `inactive/dead`, disabled, with `MainPID=0`; `/opt/virtuoso-current` resolves to `/opt/virtuoso-releases/821531881a616cfce92c1480ee5a7c35a90cf0d4`. No production deploy, configuration mutation, service operation, or release-pointer change was performed.

The Virtuoso source tree still requires intentional human diff review before any staging or commit. The protected authorization files remained unchanged and unstaged:

- `config/authorization.json`: `c7ccae882abd8eb6ee99402bc586f1a7ba88ac1f71f6df97dcf2d8e43661004f`
- `config/authorization.json.pre-pilot`: `ddfcfdfa6c21cbd5d716f75dc6c80eb1bc93e8661ac756a1ee0826e900260079`
