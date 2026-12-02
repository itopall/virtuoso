# Virtuoso Project State

> Tarihsel anlık görüntü (son doğrulama 2026-09-14). Güncel durum: `PROJECT_STATUS.md` ve GitHub issue/PR'ları. Ayrışma: `docs/architecture/agent-integration.md`, issue #69.

Last verified: 2026-09-14 (Europe/Istanbul)

## 1. Project Purpose

Virtuoso is a local-first, human-governed software orchestration system. Its controlled flow is:

`goal -> plan proposal -> read-only critic -> human approval -> explicit activation -> dependency scheduler -> isolated agent execution -> validation -> human review/acceptance -> explicit publish`

Execution, review acceptance, publishing, remote delivery, and deployment are separate authority boundaries. Successful execution or validation does not imply acceptance or publication.

## 2. Current Source State

| Item | Verified value |
|---|---|
| Repository | `/home/vest/virtuoso` |
| Branch | `master` |
| HEAD | `f58eaa58b9ef9e0ac8ad54a489dac5268a3ea086` |
| HEAD subject | `fix/critic: align Antigravity dependency edge contract` |
| Full suite | `702/702 PASS`, `215.384s` on 2026-09-14 |
| Test command (2026-09-14, historical) | `VIRTUOSO_AUTHORIZATION_CONFIG=config/authorization.json.pre-pilot VIRTUOSO_WEB_PRINCIPAL=operator:local VIRTUOSO_REQUIRE_SOCKET_SMOKE=1 python3 -m unittest discover -s tests -p 'test_*.py' -v` — do not reuse: `config/authorization.json.pre-pilot` was an untracked local backup and is not in the repository (issue #69) |
| Test command (current, matches CI) | `QT_QPA_PLATFORM=offscreen python3 -B -m unittest discover -s tests -v` from the repository root, using the tracked `config/authorization.json`; CI runs the same discovery in `.github/workflows/production-tests.yml` |
| Tracked working-tree diff | 19 modified files; 894 insertions, 96 deletions |
| Tracked diff SHA-256 | `231090cea05722b4a49a8d24c1f86e1298b4a6b98d5cac87aa53d33562839871` |
| Staging area | Empty |
| Whitespace check | `git diff --check` PASS |

The source working tree was already dirty before this file was created. Preserve and do not silently stage, overwrite, or delete these entries:

- Modified protected file: `config/authorization.json`
- Untracked protected file: `config/authorization.json.pre-pilot`
- Pre-existing untracked review/reconciliation files: `agents-production-reconcile.review.py`, `agents-production-rollback.review.py`, `agents.production-reconciliation.review.json`
- Pre-existing untracked operational artifacts: `bootstrap/`, `bootstrap-bbdeb5f/`, `bootstrap-f6a22db/`, `checkpoint1.sh`
- Task output: `PROJECT_STATE.md`
- Uncommitted canonical-flow fix: `virtuoso/core/task_service.py`, `virtuoso/vcs/base.py`, `virtuoso/vcs/git.py`, `virtuoso/vcs/worktree.py`, plus regression tests in `tests/test_git_adapter.py`, `tests/test_task_service.py`, `tests/test_reviews_snapshot.py`, and `tests/test_worktree_execution.py`
- Acceptance/stabilization additions: rework comparison evidence in `virtuoso/core/artifact_service.py`, checkpoint guidance in `virtuoso/gateways/web.py`, and deterministic end-to-end/UX regressions in `tests/test_acceptance_e2e.py`, `tests/test_plan_evolution.py`, and `tests/test_worktree_execution.py`
- Late-result/review concurrency stabilization: active-run finalization guard in `virtuoso/storage/task_store.py` and regressions in `tests/test_task_store.py` and `tests/test_reviews_snapshot.py`
- Acceptance report: `VIRTUOSO_ACCEPTANCE_REPORT.md`

The uncommitted fixes prevent external persistent coordination-state paths from being sent to the source repository's Git adapter, permit a successful read-only/no-change workspace to bind its current Git HEAD as immutable review evidence, and treat a dependency snapshot equal to the target base as a valid no-op composition. Rework execution context carries the latest rejected snapshot only as explicit comparison evidence without adding it to accepted dependency metadata. The plan visualization distinguishes mandatory human decisions from scheduler-ready work. A new active-run identity guard prevents late orphan results from finalizing over a newer attempt, and concurrent contradictory review decisions are regression-tested to produce one canonical event. The complete working tree passed the full 702-test suite. No source commit was created.

### Final source validation (2026-09-14)

- Full suite: 702/702 PASS in 215.384 seconds, including the required loopback socket smoke.
- Plan-publish suite: 65/65 PASS in 40.387 seconds.
- Acceptance E2E plus the no-change provenance regression: 2/2 PASS in 3.946 seconds.
- The acceptance test cloned the published fixture into a clean checkout, ran `python3 app.py`, and received `virtuoso-e2e-ok`.
- `plan_snapshot_provenance_invalid` is resolved for a valid no-change node: `snapshot_commit == base_revision` is accepted only when changed-files is empty and insertions/deletions are both zero. Current accepted-review, validation-fingerprint, and completion evidence checks remain fail-closed.
- Changed snapshots still require exactly one parent equal to `base_revision`. No fake parent was introduced into product history and no Git history rewrite was performed. The negative test uses an isolated temporary `commit-tree` fixture only to prove that invalid parentless evidence is rejected.
- Known limitation: when every plan node is no-op, plan integration semantics are not yet defined and composition ends with `plan_integration_commit_failed`. This does not affect the verified no-op root plus changed downstream scenario.

Protected authorization evidence remained unchanged and unstaged:

- `config/authorization.json`: `c7ccae882abd8eb6ee99402bc586f1a7ba88ac1f71f6df97dcf2d8e43661004f`
- `config/authorization.json.pre-pilot`: `ddfcfdfa6c21cbd5d716f75dc6c80eb1bc93e8661ac756a1ee0826e900260079`

Relevant source milestones:

| Commit | Purpose |
|---|---|
| `6048288` | Bounded, noninteractive Codex sandbox invocation |
| `d3591c4` | Validated schema-v2 plan generation |
| `218adb2` | Schema-v2 review and approval workflow |
| `eab28d9` | Dependency-ready task scheduler |
| `bd51cad` | Read-only plan critic framework |
| `48c2d86`, `f58eaa5` | Antigravity structured critic and dependency-edge contract fixes |

## 3. Core Architecture

### V1 execution pipeline

V1 stores typed project/task state outside the canonical project Git tree, resolves declared task requirements, selects an eligible agent, creates a bounded worktree, executes through an argv-only adapter, records the run, validates the resulting workspace, creates an immutable snapshot, and waits for a human review decision. Retry, rework, cancellation, cleanup, and publish are explicit state transitions with durable audit/outbox evidence.

### V2 plan lifecycle

V2 adds goals, schema-v2 DAG proposals, epics, immutable node/edge identities, context and policy fingerprints, optional advisory critic evidence, human plan decisions, approved versions, and a separate activation transition. Proposal generation and critic execution create no V1 execution tasks.

### Approval, activation, and scheduling

Human approval freezes the reviewed graph but does not execute it. Explicit activation materializes deterministic V1 task identities and dependency links. The scheduler releases only nodes whose prerequisites have current, accepted human-review snapshots; process success or validation alone cannot release downstream work. Reconciliation is idempotent and fails closed on missing or conflicting durable evidence.

### Review and publish boundary

Task review is bound to current validation and an exact workspace snapshot. Acceptance does not publish. Task-level or plan-level publication requires a separate proposal, preflight, authorization, and explicit publish action; plan completion never auto-publishes.

## 4. Agent Runtime Policy

The immutable source upper bound is `config/agents.pilot.example.json`. The persistent pilot uses a semantically compatible, isolated registry at `/var/lib/virtuoso/pilots/v2-warehouse/config/agents.json`.

### Codex

- Persistent-pilot executable: `/usr/local/bin/codex` (`codex-cli 0.147.0`).
- Production-style source policy executable: `/opt/virtuoso-agent-runtime/bin/codex`.
- Persistent-pilot Node requirement: `/opt/virtuoso/runtime/node/node` (`v22.23.2`, minimum `16.0.0`).
- Mutation capabilities include code generation/modification/refactoring/debugging, test writing/fixing, documentation, review suggestions, and bounded shell execution.
- Adapter contract uses `shell=False`, exact project/worktree cwd, sanitized environment, `--ask-for-approval never`, and only `read-only` or `workspace-write` sandboxes. No `danger-full-access`, permission bypass, or additional-directory escape is allowed.

### Claude

- Verified persistent-pilot executable: `/home/vest/.local/bin/claude` (`2.1.270 (Claude Code)`).
- The executable passed the pilot runtime identity checks and an authenticated read-only probe returning `OK`.
- Claude supplies `architecture.analyze` and `research.perform`; it is the only currently eligible agent for the pilot's `inspect_project` node.
- Read-only work uses plan mode and read tools. Mutation work remains bound to the exact isolated workspace under the adapter's tested permission contract. Configured fallback is Codex only for allowed quota/unavailability cases.

### Antigravity

- Executable: `/usr/local/bin/agy` (`1.1.12`) in the persistent pilot critic configuration.
- Role: structured, read-only plan critic using exact cwd, `--sandbox --mode plan`, a sanitized allowlisted environment, and `shell=False`.
- Antigravity is disabled in the implementation-agent registry, has no task capabilities, and must not be enabled for mutation.

### Persistent release-candidate agent smoke (2026-09-15)

Both real-agent smokes used new, unique, persistent roots under `/home/vest/.local/state/virtuoso/release-smoke-20260914`; no existing root was overwritten or deleted. Canonical task, attempt, run, workspace, validation, snapshot, and review records remain readable in each root.

- Claude Code `2.1.270` (`claude-code`, explicit routing, fallback disabled): task `task_d2ae8c95631c49de809db465fcf69d9a`, attempt/generation `1/1`, run `run_a707ba51ac4242faa10730676f687a70` (`succeeded`, exit `0`), workspace `workspace_de795a8df7b5432a8a97df7e7e1a0a31` at `/home/vest/.local/state/virtuoso/release-smoke-20260914/claude/run-20260914T214947.853258Z-e2cfeeb330ec/projects/.virtuoso/worktrees/warehouse-inventory/task_d2ae8c95631c49de809db465fcf69d9a/attempt-1-7e1a0a31`, validation `validation_8a908531975947f2ae61e383266fd43a` (`passed`), snapshot `ee54d8f42be650bb23a1f9c09a1585d5bf0d8f9a`, review `review_c393f1b01f6645e782c51db703457545` (`pending`, `decision=null`).
- Codex `0.147.0` (`codex`, explicit routing, fallback disabled): task `task_6e536af2053c474f943659fa6dfda432`, attempt/generation `1/1`, run `run_ecabe826f37045aab7455a8af89a91cd` (`succeeded`, exit `0`), workspace `workspace_6ead78de75b048ea8cdf19930a29377c` at `/home/vest/.local/state/virtuoso/release-smoke-20260914/codex/run-20260914T214929Z-22d3e1f5c5d2/projects/.virtuoso/worktrees/warehouse-inventory/task_6e536af2053c474f943659fa6dfda432/attempt-1-0a29377c`, validation `validation_63387ac9f01543c7a9153c637042fb4f` (`passed`), snapshot `c69891812d3b3414583d44bd806ad925b0d87685`, review `review_14badcb5c8174d09b57465646cc7ee0f` (`pending`, `decision=null`).
- Independently recomputed validation/snapshot/review workspace fingerprints are equal within each chain: Claude `sha256:d9f847319ee6785496c240b6b044739f5a11a035b070034721cf9d26e658d42a`; Codex `sha256:5248f08f32d140ed71a1b807018ac2c2c89954ed0330ca784499d2a693cbca7a`. Each fixture worktree is clean at its snapshot commit, contains only the two bounded smoke files, has no remotes, and has zero publish/deploy records. The two preserved preflight roots were not agent runs and were not reused.

Historical smoke identities `task_70db7fdb42a94c94a43faaa422308a22` / `cfd8f4b4b96c83456cfa5f203e345f1af4d993e6` and `task_1e2f8b5b663940d78208cfa7d1f1e2e0` / `e963fd0279e201f55f7b89101a79f68f44259672` remain historical only; the earlier temporary canonical root was deleted, so it is not current evidence.

No credential, token, OAuth record, or provider secret belongs in this file.

## 5. Production Runtime

| Item | Verified state |
|---|---|
| Systemd unit | `virtuoso.service` |
| Service state | `inactive/dead`; unit `disabled`; `MainPID=0` |
| Service identity | `virtuoso:virtuoso` |
| Unit entrypoint | `/opt/virtuoso-current/venv/bin/python /opt/virtuoso-current/app/scripts/run_pilot_service.py` |
| Unit environment file | `/etc/virtuoso/virtuoso.env` |
| Selected release pointer | `/opt/virtuoso-current -> /opt/virtuoso-releases/821531881a616cfce92c1480ee5a7c35a90cf0d4` |
| Configuration root | `/etc/virtuoso` |
| Production project/runtime root | `/var/lib/virtuoso/projects` |

The selected production release is distinct from the current source HEAD and from the isolated warehouse pilot. Production configuration contents and production project records were not changed during this verification. V2 pilot work must not modify production service, configuration, release pointers, or runtime state without explicit authorization.

Publish and deploy remain explicit operator actions. No pilot plan approval, execution, validation, or review action implies production deployment.

## 6. Persistent V2 Pilot

| Item | Verified state |
|---|---|
| Pilot root | `/var/lib/virtuoso/pilots/v2-warehouse` |
| Root ownership/mode | `vest:vest`, `0700` |
| Filesystem | `/dev/nvme0n1p6`, `ext4`, mounted read-write at `/` |
| Project | `/var/lib/virtuoso/pilots/v2-warehouse/projects/warehouse-inventory` |
| Project HEAD | `b11e4bc77774f4deb74338b261e0a3f935574e05` |
| Project Git status | Clean |
| Runtime state | `/var/lib/virtuoso/pilots/v2-warehouse/projects/.virtuoso/projects/warehouse-inventory` |
| Goal | `goal_c9a295fe59a8452faf677a73a412f8fa` (`completed`) |
| Proposal | `plan_24725f71e64c4664bbd8654bcb939307` (`generated`) |
| Current critic | `critic_1196a58b256c4c228e777b5902f9ddf6` (`succeeded`, current, not stale) |
| Critic result | Overall `warning`; 0 high, 3 warning, 2 info findings |
| Plan shape | Exactly 8 nodes and 10 edges; structurally valid DAG |
| Execution feasibility | All 8 nodes have at least one eligible safe agent |
| Approval | `decision_e94e275565ce4cda9bd7420408b7deb6` (`approved`) |
| Completed version | `plan_version_5ea65020101145dabff9fc74b69fe90b` (`completed`) |
| Activation | Version activated `2026-09-09T19:52:12.190567+00:00`; completed `2026-09-10T14:34:32.320319+00:00` |
| Materialization | Eight V1 tasks and eight plan links |
| Accepted prerequisite | `inspect_project` attempt 3; review `review_cb05b371fe994079bcbe9f7ca3a79265`; snapshot `ff6787d1e92a78a6009332439f15940c75097726` |
| Accepted foundation | `build_foundation` attempt 5; review `review_d230a8a366d04bd6bc068e41f95c7878`; event `event_2f32db19d7eb42218f1b89852c878954`; snapshot `f0b97dc21bbeed256da32c6e84eb4271e3364e2d` |
| Accepted products API | `products_api` attempt 3; review `review_aef2b87abf504fbeb315d2e4b6f476f7`; event `event_81bf1795b70c4196a9021b7277fc8d64`; snapshot `f30df23c2220a715acbfa6d5c93148b2e4ed4780` |
| Accepted warehouses API | `warehouses_api` attempt 1; review `review_236dae53bcbc486ba5fb8d22edd83263`; event `event_0f4e867bef5140e9a1754b206f853882`; snapshot `db5aa613ac0c050f882f5439419df1a9a8517b09` |
| Accepted stock-level API | `stock_levels_api` attempt 3; review `review_d2e48aedc25b4a2e8cdfe676f7330b15`; event `event_9e76ae9323fe47db9e83bec3e5f2743e`; snapshot `a74ca7573f53cf01e91c80c8f4bca0aa1bc8da40` |
| Accepted stock-adjustment API | `stock_adjustment_api` attempt 1; review `review_ad38da8ae10b4077bd7328db2ad95de3`; event `event_9ca262d63e654c178d1054acf0165cf9`; snapshot `ef7afb02179e517110a7e8eb4afcf83d1c74bf58` |
| Rework decisions | Attempt-1 event `event_f9b07b0261544003bf47cfdc0aef95e2`; attempt-3 event `event_02c8c31cbd37465cb4b2af9b07f356ee`; attempt-4 event `event_34d94e5fc6a444049ef6a7968fffc95c` |
| Stock-level rework decisions | Attempt-1 event `event_3a570af6a1b34172ae1305c68ef8850d`; attempt-2 event `event_5d8ee9d25d544fe98299ef8504bdf882` |
| Integration | `integration_7a978dd57e2b4a54928b93b627dfb95e` (`ready`) |
| Local plan publish | `plan_publish_1bf481150ea44d78baf9b79d126de725` (`published`) |
| Publish time | `2026-09-10T18:54:40Z` |
| Merge commit | `b11e4bc77774f4deb74338b261e0a3f935574e05` |
| Outbox | 48/48 delivered |
| Production deploy | Not executed |

The persistent warehouse pilot completed its goal and approved version, produced a ready integration, and performed an explicitly authorized local plan publish. That publish updated only the separate `warehouse-inventory` pilot repository; it was not a Virtuoso source release, remote push, production deployment, or production service change.

### Historical pilot checkpoints

The persistent rebuild, plan approval, activation, materialization, and read-only architecture inspection are complete. Attempt 1's review was marked `rework_requested` after a coordination-snapshot VCS-root fault. Attempt 2 review `review_af24683bc08445bfbb18d67dfbaf0d8f` was marked `rework_requested` because its architecture omitted mandatory multi-warehouse resources and atomic synchronization details. Attempt 3 corrected those findings and was explicitly accepted by the human operator through the canonical review API. A separate scheduler reconciliation released only `build_foundation`; no agent was executed by that reconciliation.

Attempt 3 specifies separate `Product`, `Warehouse`, and `(product_id, warehouse_id)` `StockLevel` models; synchronized reads and writes under one `threading.RLock`; and a single atomic adjustment boundary covering both reference checks, stock lookup, delta application, invariant validation, and mutation. It avoids unverified FastAPI/pytest dependencies and proposes a Python-standard-library implementation. The operator independently verified `/usr/bin/python3` version `3.10.12` and the required standard-library imports; no offline package installation is required.

`build_foundation` first encountered `dependency_composition_failed` before agent execution because the accepted no-change prerequisite snapshot equaled the canonical project HEAD. The invalid workspace `workspace_c0428a729e0f4420a512201be9569060` remains preserved as history. After the no-op composition source fix passed 690 tests, canonical retry created the successful attempt-1 workspace. The pilot validation profile was reconciled from unavailable `python` to the supported `@VIRTUOSO_SERVICE_PYTHON@` contract; canonical revalidation then ran all 140 attempt-1 workspace tests successfully and snapshot `793a1854ef9a0df33135edb316a02457250f59c5` was created.

The foundation snapshot contains separate immutable `Product`, `Warehouse`, and `StockLevel` models; one `threading.RLock` protecting all mutable store dictionaries and counters; atomic duplicate-check/insert operations; synchronized or detached-snapshot reads; and one stock-adjustment critical section containing both reference checks, lookup, delta application, nonnegative invariant validation, and mutation. Shared API errors/responses, JSON and request parsing, a runnable standard-library HTTP server, and per-endpoint `register(router)` seams are present and covered by unit and concurrency tests.

The operator recorded `rework_requested` for attempt 1 through the canonical review API. The rework created one new isolated generation-2 workspace from the accepted `inspect_project` snapshot. Claude attempt 2 hit its authenticated session quota before changing the workspace; the configured canonical fallback then ran Codex as task attempt 3 in that same bounded workspace. The task-attempt counter therefore reached 3 while the workspace generation remains 2.

The reworked snapshot removes the shared endpoint-module list and discovers isolated modules through `pkgutil.iter_modules`, with a passing test that two independent modules register together. `adjust_stock` now rejects booleans, non-integers, and zero inside the shared `RLock`; tests verify zero creates no stock row and does not alter existing stock. The shared HTTP error layer maps `ValidationError` to HTTP 400, including a router-level test and an application-level zero-delta/no-mutation test. Frozen domain values, detached tuple reads, synchronized reads/writes, atomic duplicate insertion, and the single reference-check/lookup/delta/invariant/mutation critical section remain present. Canonical validation and repeated full discovery each passed all 16 tests; `git diff --check` passed.

A subsequent full comparison against rejected snapshot `793a1854ef9a0df33135edb316a02457250f59c5` found material regression beyond the three requested corrections. Canonical rework created generation-2 from accepted dependency base `ff6787d1e92a78a6009332439f15940c75097726`, not from the rejected foundation snapshot, so Codex reimplemented the foundation rather than patching the 140-test tree. The old-to-new tree diff removes 2,431 lines and adds 608; nine test modules became three and 140 discovered tests became 16.

The new code's single `RLock` is structurally used by all store reads and writes, and an external in-memory probe confirmed 8 threads x 500 increments without lost updates, multi-warehouse key isolation, unchanged state after rejected reference/over-decrement operations, frozen models, and detached product/stock lists. Those core behaviors are not adequately retained as durable regressions: only concurrent duplicate-product insertion is tested; concurrent warehouse insertion, concurrent stock increments, mixed increments/decrements, oversubscribed decrements, distinct-key independence, and reads during writes were removed. The accepted handoff's `ThreadingHTTPServer` was replaced by the single-threaded default `wsgiref` server, so the runnable application no longer exercises the store's concurrency contract. The old 405/`Allow` wrong-method behavior now returns 404, query/request parsing support was removed, missing stock reads return `None` without reference validation instead of a zero-valued `StockLevel`, warehouse-code uniqueness and its atomic race test were removed, and no whole-store consistent snapshot remains. These are behavior and acceptance-evidence losses, not merely a lower test count.

The operator therefore recorded `rework_requested` for review `review_198992d64f2742938958ec2908460d60` as event `event_02c8c31cbd37465cb4b2af9b07f356ee`. The two rejected foundation snapshots were supplied only as comparison evidence; generation-4 workspace `workspace_9c4891ddafd948c2b0d21c3f14c487fb` was canonically based solely on accepted dependency snapshot `ff6787d1e92a78a6009332439f15940c75097726`. Neither rejected snapshot appears in its dependency list.

Attempt 4 restored the broad foundation behavior while retaining the three required corrections. It uses automatic filesystem endpoint discovery with no shared module list; rejects boolean, non-integer, and zero deltas without mutation; maps `ValidationError` to 400; uses `ThreadingHTTPServer`; implements 405 with `Allow`, query/path/request parsing, and shared 400/404/405/409/500 JSON errors; validates stock references; returns an immutable zero `StockLevel` for a valid sparse pair; atomically enforces case-insensitive warehouse-code uniqueness; and provides consistent whole-store snapshots and detached reads. Durable tests cover concurrent product/warehouse duplicate races, stock increments, mixed deltas, oversubscribed decrements, distinct keys, snapshots during writes, all three immutable models, and unchanged state on rejected adjustments.

Compared with the 140-test scope snapshot, package `warehouse` was intentionally renamed to `warehouse_inventory`; 413/415-specific errors were removed in favor of the required five-status contract and oversized bodies map to 400; `parse_delta` centralizes the non-zero rule; the former zero-row-creation behavior is inverted; endpoint discovery is dynamic and rejects malformed public modules; and concrete product/warehouse/stock endpoints from the 16-test snapshot were removed because those belong to downstream tasks. The new tree adds 836 lines and removes 306 relative to the broad snapshot, and full discovery contains 181 behavior-focused tests rather than targeting a count.

The first attempt-4 canonical validation encountered one socket-write error in the oversized-body test. With no workspace change and the same fingerprint, a full external rerun passed 181/181, the affected test passed 20/20 focused repetitions, and supported canonical revalidation passed 181/181. The failed validation remains immutable history; at that checkpoint validation `validation_007f26a63399492ea1b43112046f2566` was bound to then-pending review `review_bec0a00a6b454f0bab3193135ad5838b` and snapshot `0d262f0e100ff0e5b0edbdb6f0821ea809cb06da`. That review was later marked `rework_requested`.

The operator recorded narrow `rework_requested` event `event_34d94e5fc6a444049ef6a7968fffc95c` for that attempt-4 review. Canonical attempt 5 opened from the accepted dependency base `ff6787d1e92a78a6009332439f15940c75097726`; the rejected attempt-4 snapshot was used only to restore/compare implementation scope and is absent from dependency metadata. Relative to attempt 4, the final tree changes only `tests/test_server.py` and `tests/test_store_concurrency.py` (45 insertions, 8 deletions). The oversized-body test now sends only over-limit headers over real HTTP and asserts the returned 400 JSON contract without accepting transport errors. The mixed-delta test preloads the maximum possible decrement, retains simultaneous starts, surfaces worker errors, and asserts the calculated final balance without sleeps. Both targeted tests and canonical full discovery passed; validation `validation_9bd09b6b417349b2b9320a287f151492`, snapshot `f0b97dc21bbeed256da32c6e84eb4271e3364e2d`, and review `review_d230a8a366d04bd6bc068e41f95c7878` share fingerprint `sha256:3d75174871b0d063d76f83eb7f3992484daffdcf82b0116008f1c6b751aaabc4`. The human operator accepted that review as event `event_2f32db19d7eb42218f1b89852c878954`.

The no-op dependency-composition fix is correctly conditional on Git's staged diff: exit 0 reuses the base only when composition has no staged product change; exit 1 creates a distinct composed commit. Both the equal-base no-op regression and the existing two-distinct-snapshot composition regression pass.

Canonical `products_api` execution composed both the accepted transitive inspection snapshot and accepted foundation snapshot; composed commit `7888cd8af96514a43261bb0e80ef0686a11c055b` has the same tree as foundation snapshot `f0b97dc21bbeed256da32c6e84eb4271e3364e2d`. Claude attempt 1 failed on quota, and the configured fallback completed task attempt 2 with Codex in the same generation-1 workspace. The task adds isolated `warehouse_inventory/endpoints/products.py` plus endpoint-specific tests and removes only the now-redundant manually registered product route from the existing server fixture. Canonical validation passed all 191 discovered tests. Snapshot `c911dd4add8ead32878cbc52bea1467a6c998dad` and pending review `review_8434f41953fb47c6a5268bf76fabaa49` share fingerprint `sha256:80f14d50f681b1e47578fcd5defa75bdaff255bf149bb6c9e21d412865178eab`.

The operator marked that products review `rework_requested` as event `event_d8c0349c420a47ee80bb8093a08b438f`, limited to the concurrent duplicate-create test harness. Canonical attempt 3 used only accepted inspection and foundation snapshots as dependencies; the rejected products snapshot was comparison/restoration evidence only. Claude completed run `run_88745f595d134204a14a3b81101ae989` in isolated workspace `workspace_fcc57044f96f4f5bba8b1df35cede579`. Relative to the rejected products snapshot, the immutable result changes only `tests/test_product_endpoints.py` (32 insertions, 11 deletions): worker exceptions are collected under a lock, barrier and join waits have timeouts, daemon workers cannot hold the test process open, all workers must terminate, and the test retains exact assertions for eight results, one 201, seven 409 responses, and one stored product without sleep-based ordering. The targeted test passed, `git diff --check` passed, and canonical validation `validation_6f19898b32f240eb86c8c365b193e583` passed all 191 discovered tests. Snapshot `f30df23c2220a715acbfa6d5c93148b2e4ed4780` and pending review `review_aef2b87abf504fbeb315d2e4b6f476f7` share fingerprint `sha256:566e64cd8eec07a6dd7ecf3b7ba8d5d5d11992e47b67c21caaf838f0e211503d`.

The human operator accepted that products review as event `event_81bf1795b70c4196a9021b7277fc8d64`; its `review.accepted` outbox record was delivered in one attempt with all critical handlers complete. A separate scheduler reconciliation executed no agents and identified `warehouses_api` as the first ready endpoint in canonical plan order. Claude then completed warehouse task attempt 1 as run `run_8c451de60daa4b4a93906f23f5e3b8c3` in isolated workspace `workspace_195a5292cf0948e4a2725ac075a82372`. Its dependency list contains only the accepted inspection and foundation snapshots; the accepted sibling products snapshot is not a dependency. The task adds only `warehouse_inventory/endpoints/warehouses.py` and `tests/test_endpoint_warehouses.py` (379 lines), using the shared registration, parsing, error, validation, and synchronized-store contracts. Canonical validation `validation_683772f5890947b788b983191802693b` passed all 211 discovered tests. Snapshot `db5aa613ac0c050f882f5439419df1a9a8517b09` and review `review_236dae53bcbc486ba5fb8d22edd83263` share fingerprint `sha256:dc923a4328b6c227270c4d5d6d171f085de5a240af10c21872d683cba2af719a`. The human operator accepted that review as event `event_0f4e867bef5140e9a1754b206f853882`; the event was delivered successfully.

Canonical `stock_levels_api` attempt 1 produced snapshot `80e03dbffd71f9af3af6eaa57dca63e52249b5d2`, validation `validation_c4e67695f0a44607a54604ffec0a9e85`, and review `review_bbf548115976445dac8dd913f043a753`. The operator recorded the narrowly scoped `rework_requested` decision as event `event_3a570af6a1b34172ae1305c68ef8850d`. Its outbox delivery completed once without error. The rejected snapshot was supplied to attempt 2 only as comparison evidence and does not appear in the accepted dependency list.

Claude completed stock-level task attempt 2 as run `run_1b8bd8d006a74006af8ed977ef075b58` in isolated generation-2 workspace `workspace_51af97d6d52b42f7b6c09a0e5b2f8e1c`. The dependency list remains exactly the accepted inspection and foundation snapshots. The result changes only `warehouse_inventory/endpoints/stock_query.py` and `tests/test_stock_query.py`. Targeted discovery passed 68/68, an independent full discovery passed 249/249, canonical validation `validation_c54beb7c8c334885a9ab4c81e659ce98` passed 249/249, and `git diff --check` passed. Immutable snapshot `48d7ab6035fc4ee1bb1fb0afc4bae922a2b97926` is attached to pending review `review_79ebcaf4758c41f896af15dde966d6fe`; both share fingerprint `sha256:ead1ca395b989af3d334dda331c4bf4653bed28c27a5cb925f01ece9e1035d5d`.

The operator marked that attempt-2 review `rework_requested` as event `event_5d8ee9d25d544fe98299ef8504bdf882`, limited to translating the integer digit-limit `ValueError` into the shared 400 contract and adding the two required 5,000-digit boundary regressions. The event was delivered once with all critical handlers complete. Canonical attempt 3 used snapshot `48d7ab6035fc4ee1bb1fb0afc4bae922a2b97926` only as comparison evidence; its dependency metadata still contains only the accepted inspection and foundation snapshots.

Claude completed attempt 3 as run `run_781babd0ae7f460c820ce4ec8b679fad` in isolated generation-3 workspace `workspace_3f4208bfbc904fc3a88869910a9270ac`, with exit 0 and no fallback or retry. Relative to the comparison snapshot, only `warehouse_inventory/endpoints/stock_query.py` and `tests/test_stock_query.py` changed (80 insertions, 1 deletion). The required two boundary tests passed 2/2, stock-query discovery passed 73/73, independent full discovery passed 254/254, canonical validation `validation_fd3c12d2a6544b358ff45a7e45aa6224` passed 254/254, and immutable `git diff --check` passed. Snapshot `a74ca7573f53cf01e91c80c8f4bca0aa1bc8da40` and fingerprint `sha256:c05360f23301fd62c4d1a13cab1de01f701ab4c8c025e9670bae59b7805d50be` were accepted in review `review_d2e48aedc25b4a2e8cdfe676f7330b15` as event `event_9e76ae9323fe47db9e83bec3e5f2743e`; its outbox was delivered once with critical handlers complete.

One canonical scheduler/supervisor turn ran with `max_parallel_tasks=1`. It selected only `stock_adjustment_api`; `readme` remained queued at attempt 0 and no integration task started. Requirements resolution `requirement_74323e9860ec4c3dbee905ec0bc4dc37` and automatic routing `routing_b31f859604d048a6a38915148c5ded1c` selected Claude without fallback. Run `run_864ec5bc92044878bd2150a281ce8de9` succeeded with exit 0 in isolated generation-1 workspace `workspace_f019a79c910a44f6b4f63504a0bab637`. The workspace uses only accepted inspection and foundation snapshots, changes only `warehouse_inventory/endpoints/stock_adjustments.py` and `tests/test_stock_adjustments.py`, and canonical validation `validation_ff6db77cd60843ac9ba760b8e64e7685` passed 221/221. Immutable snapshot `ef7afb02179e517110a7e8eb4afcf83d1c74bf58` and fingerprint `sha256:896b53f6e45a32cfb9be5e6b95d23d5ffad6cf1fd0bb0a0033d3c5d7eb443867` were accepted in review `review_ad38da8ae10b4077bd7328db2ad95de3` as event `event_9ca262d63e654c178d1054acf0165cf9`; its outbox was delivered once with critical handlers complete.

The next and only canonical scheduler/supervisor turn, still under `max_parallel_tasks=1`, deterministically selected `integration_tests` before `readme`. Requirements resolution `requirement_9613b9161ffb41a28cccfa547dbc325e` and automatic routing `routing_c487d4f85e8743c8a7913dc0bc6ad9a3` selected Claude without fallback. Run `run_84795a34c74c4507a418e29d4959854a` succeeded with exit 0 in isolated generation-1 workspace `workspace_2c00f5be35ce420fac8c94cb3a6efac9`. Its composed base `28c14d7c23efe7bb5993818b1e38ee8f7bc37051` includes the six accepted inspection, foundation, stock-adjustment, products, warehouses, and stock-query snapshots. Only `tests/test_integration.py` changed. Canonical validation `validation_f7cd0c62e2004309bf7e988ff168d73a` passed 377/377. Immutable snapshot `9a200f78ce621ec2f8a4febf20ef4980ba81b982` and fingerprint `sha256:1770bf117fdfc4d8a25f6e609218f3157bbc55f26ab2a1a2bfa2f7004e152007` are attached to pending review `review_05fce0fbe86443e4937aaca08cd843ad`. `readme` remains untouched at attempt 0 with no run.

All current pilot configuration, project, goal, proposal, critic, and runtime records are rooted under the persistent pilot hierarchy. No current record points to the abandoned `/tmp` pilot.

## 7. Abandoned / Historical Pilot

`/tmp/virtuoso-v2-pilot` was an earlier isolated V2 warehouse pilot. It is now absent; its durable orchestration state was lost after reboot because it was stored under `/tmp`.

Historical diagnostic identifiers include:

- Goal: `goal_a06b6a0891164a7e8f99202727d5c420`
- Proposal: `plan_fa1fe9a8a80c49d38714e89b9282b123`
- Activated version: `plan_version_59f0808c0d0140ae825c2c6fff233076`
- `inspect_project` task: `task_plan_a5d88076325d17e4885c1595`

These identifiers are historical only. Do not reuse them as durable current state, recreate their missing records, or fabricate lost validation, review, or snapshot evidence. Do not copy partial `/tmp` state into the persistent pilot.

## 8. Last Verified Workflow Progress

- Current source full suite: 702 tests passed on HEAD `f58eaa5`, including external coordination-VCS containment, read-only immutable snapshots, no-op dependency composition and plan provenance, rework comparison evidence, late-orphan result rejection, conflicting-review serialization, and the isolated goal-to-publish acceptance scenario.
- Source tests validate schema-v2 planning, critic evidence, separate approval/activation, deterministic task materialization, dependency scheduling, human-review gating, and explicit publish boundaries.

### Historical checkpoint chronology

- Before `/tmp` state loss, local session records show the historical eight-node plan was approved and activated, its tasks were materialized, and Claude completed the read-only `inspect_project` architecture analysis with no project changes.
- Acceptance of that historical task could not safely continue after reboot because its durable validation/review/snapshot state disappeared.
- A new persistent project, goal, exact eight-node proposal, successful current critic result, structural checks, and scheduler-compatible execution-feasibility checks exist under `/var/lib/virtuoso/pilots/v2-warehouse`.
- Proposal `plan_24725f71e64c4664bbd8654bcb939307` was explicitly approved and version `plan_version_4a239290fc2d49cdb324b8af0d42bb44` was explicitly activated. Eight deterministic tasks were materialized.
- Claude completed `inspect_project` attempt 3 read-only with no workspace changes. Review `review_cb05b371fe994079bcbe9f7ca3a79265`, bound to the exact attempt-3 workspace and immutable snapshot, was explicitly accepted as event `event_1b4a4365976641ccba16d43258dee28b`.
- Separate scheduler reconciliation released `build_foundation`; its canonical retry and isolated attempt-1 execution completed with 23 product files changed. Validation `validation_998c4318389745368347b0932fcdae13` passed all 140 tests and snapshot `793a1854ef9a0df33135edb316a02457250f59c5` was attached.
- The operator recorded `rework_requested` for attempt-1 review `review_b63d33a015004eb8b39110c239a63926` as event `event_f9b07b0261544003bf47cfdc0aef95e2` with the three required contract corrections.
- In the new isolated workspace, Claude attempt 2 failed on quota without completion; scheduler-compatible fallback executed Codex as attempt 3. Run `run_2164c4905434455c98d0e6c7cf901825` succeeded with 18 product files changed.
- Validation `validation_a46eb4f51dca41ceb93e5dc4ee99e13c` and an independent test rerun each passed all 16 foundation tests. Snapshot `ee14f1ce02169756cacfe1e93177a78c5a95e3f7` was attached to review `review_198992d64f2742938958ec2908460d60`, which was current/pending at that historical checkpoint.
- Initial read-only inspection verified all three explicitly requested corrections. A later complete comparison with the prior 140-test snapshot found material loss of accepted concurrency, request/routing, sparse-stock, and regression coverage and recommended `REWORK`.
- The operator recorded that rework as event `event_02c8c31cbd37465cb4b2af9b07f356ee`. Claude attempt 4 completed the scope-restored foundation in isolated workspace `workspace_9c4891ddafd948c2b0d21c3f14c487fb` without adding either rejected snapshot as a dependency.
- Initial validation `validation_0990044a6c0d44dbb789c6278af53368` retained one socket-test failure. Without a workspace change, full discovery passed 181/181, the affected test passed 20/20 focused repetitions, and canonical revalidation `validation_007f26a63399492ea1b43112046f2566` passed 181/181.
- Immutable snapshot `0d262f0e100ff0e5b0edbdb6f0821ea809cb06da` was attached to attempt-4 review `review_bec0a00a6b454f0bab3193135ad5838b`; the operator later recorded `rework_requested` as event `event_34d94e5fc6a444049ef6a7968fffc95c`.
- Final attempt-4 technical inspection verified the requested foundation behavior but identified two persistent test-reliability defects. The oversized-body test races the server's immediate close against `urllib` still sending the unread body, so an expected transport error can precede the asserted HTTP 400. The mixed-delta test starts below the total possible decrements, so a valid thread schedule can raise `InsufficientStockError`. The technical recommendation is narrow `REWORK` to make both tests deterministic; no product redesign is indicated.
- Claude completed canonical attempt 5 as run `run_6839e2b6aa1040389378f7c653f8aeeb` in isolated workspace `workspace_d9337e94ab8341038dca2871beeb10f5`. Attempt-4 comparison proves that only the two intended test files changed; the product implementation and all other tests are identical.
- The two targeted tests passed, and canonical validation `validation_9bd09b6b417349b2b9320a287f151492` passed all 181 discovered tests. Immutable snapshot `f0b97dc21bbeed256da32c6e84eb4271e3364e2d` is attached to review `review_d230a8a366d04bd6bc068e41f95c7878`, which the human operator accepted as event `event_2f32db19d7eb42218f1b89852c878954`.
- A separate scheduler reconciliation ran without changing task attempts or run counts. It left `products_api`, `warehouses_api`, `stock_levels_api`, `stock_adjustment_api`, and `readme` queued/ready at attempt 0; `integration_tests` remains blocked/waiting at attempt 0.
- For `products_api`, Claude attempt 1 failed on quota and canonical Codex fallback succeeded as task attempt 2 in generation-1 workspace `workspace_2476127f4d6f4e219b6affa411bc6914`.
- Dependency composition contains accepted snapshots `ff6787d1e92a78a6009332439f15940c75097726` and `f0b97dc21bbeed256da32c6e84eb4271e3364e2d`; its resulting tree exactly matches the accepted foundation before product changes.
- Product changes are limited to `warehouse_inventory/endpoints/products.py`, `tests/test_product_endpoints.py`, and removal of the redundant manual product route in `tests/test_server.py`. Canonical validation `validation_9c671bb38a2d4ab78bf0b7d7c28e653c` passed 191/191.
- Immutable snapshot `c911dd4add8ead32878cbc52bea1467a6c998dad` was attached to review `review_8434f41953fb47c6a5268bf76fabaa49`; the operator marked it `rework_requested` as event `event_d8c0349c420a47ee80bb8093a08b438f` for the duplicate-create test reliability defect.
- Claude completed products attempt 3 as run `run_88745f595d134204a14a3b81101ae989` in generation-3 workspace `workspace_fcc57044f96f4f5bba8b1df35cede579`, composed exclusively from the accepted inspection and foundation snapshots.
- The new tree differs from the prior products snapshot only in `tests/test_product_endpoints.py`. The targeted concurrency test and canonical full discovery passed; validation `validation_6f19898b32f240eb86c8c365b193e583` reports 191/191 passing tests, and `git diff --check` passed.
- Immutable snapshot `f30df23c2220a715acbfa6d5c93148b2e4ed4780` was attached to products review `review_aef2b87abf504fbeb315d2e4b6f476f7`; the operator accepted it as event `event_81bf1795b70c4196a9021b7277fc8d64`, and the corresponding outbox event is delivered.
- A separate reconciliation selected `warehouses_api` as the first ready endpoint in plan order without changing any attempts or run counts.
- Claude completed warehouses attempt 1 as run `run_8c451de60daa4b4a93906f23f5e3b8c3`; only the warehouse endpoint module and its endpoint-specific test module changed. Canonical validation `validation_683772f5890947b788b983191802693b` passed 211/211.
- Immutable warehouse snapshot `db5aa613ac0c050f882f5439419df1a9a8517b09` was attached to review `review_236dae53bcbc486ba5fb8d22edd83263`; the operator accepted it as event `event_0f4e867bef5140e9a1754b206f853882`, and the corresponding outbox event was delivered.
- The operator marked stock-level attempt-1 review `review_bbf548115976445dac8dd913f043a753` `rework_requested` as event `event_3a570af6a1b34172ae1305c68ef8850d`. Canonical attempt 2 used rejected snapshot `80e03dbffd71f9af3af6eaa57dca63e52249b5d2` only as comparison evidence and retained only the accepted inspection and foundation dependency snapshots.
- Claude completed stock-level attempt 2 as run `run_1b8bd8d006a74006af8ed977ef075b58` in generation-2 workspace `workspace_51af97d6d52b42f7b6c09a0e5b2f8e1c`; the run succeeded with exit 0 and no fallback or retry.
- Changes remain limited to `warehouse_inventory/endpoints/stock_query.py` and `tests/test_stock_query.py`. Targeted tests passed 68/68, independent full discovery and canonical validation `validation_c54beb7c8c334885a9ab4c81e659ce98` each passed 249/249, and `git diff --check` passed.
- Immutable snapshot `48d7ab6035fc4ee1bb1fb0afc4bae922a2b97926` was attached to review `review_79ebcaf4758c41f896af15dde966d6fe`; the operator marked it `rework_requested` as event `event_5d8ee9d25d544fe98299ef8504bdf882` for the integer digit-limit 500 regression.
- Claude completed stock-level attempt 3 as run `run_781babd0ae7f460c820ce4ec8b679fad` in generation-3 workspace `workspace_3f4208bfbc904fc3a88869910a9270ac`, composed exclusively from the accepted inspection and foundation snapshots. The rejected attempt-2 snapshot was comparison evidence only.
- Relative to attempt 2, only `warehouse_inventory/endpoints/stock_query.py` and `tests/test_stock_query.py` changed. The two required boundary tests passed 2/2, stock-query discovery passed 73/73, independent full discovery and canonical validation `validation_fd3c12d2a6544b358ff45a7e45aa6224` each passed 254/254, and `git diff --check` passed.
- Review `review_d2e48aedc25b4a2e8cdfe676f7330b15` was accepted as event `event_9e76ae9323fe47db9e83bec3e5f2743e`; the review event is single and its outbox was delivered in one attempt with critical handlers complete.
- Review `review_ad38da8ae10b4077bd7328db2ad95de3` was accepted as event `event_9ca262d63e654c178d1054acf0165cf9`; its outbox was delivered once with critical handlers complete.
- One canonical scheduler/supervisor turn selected `integration_tests` under concurrency limit 1. Claude completed attempt 1 without fallback; validation passed 377/377 and snapshot `9a200f78ce621ec2f8a4febf20ef4980ba81b982` is attached to pending review `review_05fce0fbe86443e4937aaca08cd843ad`.
- A deterministic isolated acceptance test completed schema-v2 goal creation, critic, separate plan approval and activation, dependency-gated task execution, validation, snapshot-bound human decisions, integration, explicit idempotent publish, and a clean-clone run of the documented command. No production or persistent-pilot state was used.
- A separate real-agent smoke under `/tmp` used the persistent pilot's unchanged runtime registry and existing authorization policy with an isolated project/state root. Claude Code `2.1.270` completed task `task_70db7fdb42a94c94a43faaa422308a22` with validation passed, pending review, and snapshot `cfd8f4b4b96c83456cfa5f203e345f1af4d993e6`. Codex `0.147.0` completed task `task_1e2f8b5b663940d78208cfa7d1f1e2e0` with validation passed, pending review, and snapshot `e963fd0279e201f55f7b89101a79f68f44259672`. Both ran once with fallback disabled and left their isolated canonical repositories unchanged.
- Smoke evidence boundary: the temporary canonical root was deleted. The retained output does not include review IDs, literal `decision=null` fields, or fingerprint-link values, so those fields cannot be directly reverified today and must not be represented as verified canonical identities.
- The plan visualization now presents a current checkpoint with state counts, the exact mandatory human decision when one exists, the next operation, and the post-decision reconciliation step. It never auto-accepts or auto-publishes.
- The persistent pilot later completed README, integration, and local plan publish. No remote operation or production deployment executed.

## 9. Current Checkpoint

The Virtuoso source release candidate remains an uncommitted dirty working tree on `master` at `f58eaa58b9ef9e0ac8ad54a489dac5268a3ea086`. Source verification is complete and is waiting for intentional human diff review and approval. The separate persistent warehouse pilot is completed and locally published at `b11e4bc77774f4deb74338b261e0a3f935574e05`; it has no pending integration or README checkpoint.

## 10. Human Safety Boundaries

- No automatic publish or deploy.
- Fresh plan versions require explicit human approval.
- Approval and activation are separate operations.
- Human review/acceptance remains mandatory wherever policy requires it; downstream dependencies release only from accepted evidence.
- Never manually edit durable orchestration JSON or invent missing task/review/snapshot records.
- Never reconstruct or reuse lost `/tmp` pilot state as current authority.
- Do not weaken capability, executable identity, sandbox, environment, workspace, or runtime compatibility policy.
- Do not grant Antigravity mutation authority.
- Do not modify or stage `config/authorization.json` or `config/authorization.json.pre-pilot` without a separate explicit authorization task.
- Do not modify production runtime/configuration from an isolated pilot workflow.

## 11. Next Action

Perform human review of the exact Virtuoso source release allowlist and retained verification evidence before any staging or commit. Production deploy, service mutation, remote push, and any further publish remain separate explicitly authorized operations.
