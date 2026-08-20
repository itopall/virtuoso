# Production audit inventories

## Mutation method inventory

“Journal” names the mechanism when one exists; `atomic` means a single-record
atomic store operation plus immutable audit/outbox evidence.

| Domain | Public mutation boundary | Principal | Policy | Journal/recovery | Idempotence key |
|---|---|---:|---:|---|---|
| Task | submit, cancel, retry, resume, supervisor execute/finalize | Gateway paths yes; legacy embeds may omit for low-risk task lifecycle | execution/routing | task/run + outbox reconciliation | task/run/event IDs |
| Plan | generate/replan, decide, activate, cancel | Yes for operator decisions | planning/replan | exact transition records; reconcile project | goal/version/transition IDs |
| Review | snapshot, advisory run, human decide | Yes for human decision | validation/review | atomic review + outbox reconstruction | review/event IDs |
| Publish | propose, preflight, authorize, publish, cancel | Yes | publish | Git exact-merge reconciliation | publish ID + heads/fingerprint |
| Plan publish | integrate, validate, propose, preflight, publish | Yes | publish | exact commit/provenance reconciliation | integration/publish IDs |
| Artifact | manifest create, decide, handoff | Yes except internal agent manifest ingestion | artifact | immutable records; exact handoff identity | artifact/decision/handoff IDs |
| Delegation | decide/materialize, continue | Yes | delegation | filesystem operation journal | deterministic delegation/task/continuation IDs |
| Remote | propose, preflight, push, PR propose/create/refresh, cancel | Yes; human type for mutation | remote delivery | push/PR journals + exact observation | delivery/PR/operation IDs |
| Policy | draft, activate | Yes; agent hard denied | hard/system bounds | policy-activation journal | policy/version/fingerprint |
| Cleanup | discover, plan, execute | Yes; agent hard denied | retention/system | immutable cleanup plan/result | cleanup plan/candidate IDs |
| Observability | replay/support export, quarantine retry | Yes; agent export/retry denied | replay export | export event; exact supported retry | content/operation IDs |

Legacy `CoordinationService` task submit/cancel/retry/resume methods retain
optional principals for backward-compatible trusted in-process embedders. Every
Web/Telegram high-risk path supplies a server-resolved principal. This legacy
surface is not an untrusted API and is a documented pilot assumption.

## Crash-window inventory

| Window | Mechanism | Recovery behavior | Remaining risk |
|---|---|---|---|
| Task/run final state → event delivery flag | durable outbox | reconstruct/deduplicate exact event | corrupt partial records quarantine |
| Workspace create → workspace record | deterministic path + validation | observe/reuse exact workspace or block | orphan external worktree needs inspection |
| Snapshot Git commit → review/workspace record | exact commit/fingerprint | existing snapshot remains evidence; no blind recommit | ambiguous manual commits block |
| Publish merge commit → publish completion record | publish ID/message/parents/head checks | bind unique exact merge, never second merge | external target change makes stale |
| Plan transition → tasks/current version | transition/link identities | exact forward materialization/reconciliation | ambiguous hand-edited records quarantine |
| Artifact decision → handoff | immutable IDs + atomic create | repeated exact handoff returns same record | no multi-record journal; ambiguity fails closed |
| Delegation decision → support task/link | operation journal | deterministic task identity; exact forward reconcile | corrupt intent quarantined |
| Parent continuation → handoff/context | operation journal | exact handoff set and continuation ID | corrupt intent quarantined |
| Policy definition/activation → current pointer | operation journal | exact definition/version/fingerprint reconciliation | ambiguous pointer quarantined |
| Remote push intent → provider effect → local pushed record | operation journal + expected heads | observe exact branch head; never unsafe second push | unavailable provider leaves uncertainty |
| PR create intent → provider effect → local PR record | operation journal + identity lookup | bind exact existing PR; no duplicate create | provider without exact lookup cannot reconcile |
| Cleanup side effect → result record | eligibility plan + workspace inspection | records failure/preserved state | not journaled; operator inspection may be needed |

## Journal coverage decision

The filesystem journal intentionally covers only authoritative multi-record or
external-side-effect workflows needing exact forward recovery: delegation
materialization, parent continuation, remote push, PR create and policy
activation. Publish and plan transitions already have domain-specific exact
records/reconciliation. Extending the generic journal to every atomic store
write would duplicate evidence without reducing a demonstrated crash risk.

## Lock hierarchy and concurrency

1. Supervisor lease elects one local scheduler owner.
2. Project/task claim locks serialize lifecycle selection and claim.
3. Goal/policy/publish/remote operation locks serialize one subject transition.
4. Repository metadata locks serialize worktree and canonical ref changes.
5. Record/audit/outbox locks protect one append/replace.

Application paths do not intentionally acquire the hierarchy in reverse. Locks
are filesystem/POSIX-process based with timeouts and stale-owner checks; they are
not distributed locks. Same-project tasks may run in parallel only in distinct
validated worktrees and within configured/policy ceilings.

## Git command inventory

Observed command families are `rev-parse`, `symbolic-ref`, `check-ref-format`,
`status`, `diff`, `ls-files`, `cat-file`, `show`, `merge-base`, `add`, `commit`,
`cherry-pick --no-commit`, `merge --no-commit --no-ff`, `merge --ff-only`,
`update-ref <ref> <new> <expected-old>`, `worktree add/list/remove`, `remote`,
`ls-remote` and `push --porcelain <remote> <commit>:refs/heads/<dedicated>`.

No production argv contains `reset --hard`, `clean`, `stash`, `prune`, force,
force-with-lease, remote delete or direct target push. Worktree removal exists
only behind explicit cleanup eligibility/authorization. `update-ref` is the
local exact compare-and-swap publish step under repository locking.

## Configuration inventory and precedence

| Category | Keys |
|---|---|
| Paths/integration | `VIRTUOSO_REPOSITORY_ROOT`, `PROJECTS_ROOT`, `AGENT_CONFIG`, `PLUGIN_ROOT`, `WORKTREE_ROOT`, `INTEGRATION_ROOT`, validation/auth/retention/analyzer/reviewer/planner config paths |
| Safe feature gates | `VIRTUOSO_REMOTE_DELIVERY_ENABLED`, `GITHUB_PR_ENABLED`, `SUPERVISOR_ENABLED`, `ALLOW_EXTERNAL_WEB` |
| Hard/system bounds | upload/diff/artifact/handoff/delegation/parallel/retry/output-related limits and remote timeout |
| Routing/review defaults | workspace mode, review mode, orphan policy, allowed remotes, publish targets, default remote |
| Gateway identity | Web host/port/principal, Telegram token/user/default agent |
| Accounting | token cost rates and currency |

Exact key spellings live in `Settings.from_environment`; unknown environment
variables are naturally unused. Precedence is: hard invariant → validated
system config/upper bound → project policy narrowing → authorization → runtime
state/provenance → explicit action. No later layer can enable a false system
gate or grant a capability.

Fresh defaults keep remote delivery and PR creation off, external Web off,
review mode human-operator only, publish/plan/review/delegation non-automatic,
cleanup preserve-all, and all force behavior absent.

## Durable schema compatibility

| Record family | Legacy/default | Current writer | Read behavior | Migration |
|---|---|---:|---|---|
| project metadata/task Markdown | missing metadata = v0 | v1 | legacy readable | metadata added; Markdown not rewritten |
| task/run/workspace/validation/review/publish | missing later optional fields | v1 | explicit defaults in typed readers | none by default |
| routing/requirements/advisory | no record = legacy safe/default | v1 | absent history allowed; malformed local record isolated | none |
| plans/transitions/integration | old plan fields default to no policy binding | v1 | typed enum/schema parsing; corrupt record reported | none |
| artifacts/delegation | absence = feature unused | v1 | strict schemas; corruption quarantined | none |
| remote delivery/PR/cancellation | absence = remote unused | v1 | strict typed records; unsafe ambiguity reported | none |
| project policy | absence = legacy-safe effective policy | v1 | unknown schema/profile/field fails closed | explicit new version only |
| replay/health/support | derived, not authoritative | v1 | current exporter only | regenerate |
| operation journal | absence = no journaled operation | v1 | supported type + exact intent/commit | no rewrite |

Future schemas require: a reader that explicitly accepts known old/current
versions; the writer emits only the current version; unknown versions fail
closed; reads never rewrite by default; any migration is explicit, backed up,
idempotent and separately tested.

## Resource and growth bounds

Bounded paths include process stdout/stderr, provider/planner output, uploads,
diffs, artifact count/size/list/text, handoff context, delegation count/depth,
plan nodes/output, task attempts/parallelism, timeline pages, replay/support
exports and remote timeouts. Audit JSONL, task/routing/review/plan/artifact/
remote histories remain append-only and can grow without an automatic deletion
policy. Preserve-first retention is intentional; disk monitoring, backups and
operator-selected archival are deployment responsibilities.

The current observability implementation scans project-local histories and
sorts in memory. A 1,000-record synthetic timeline page is cheap in the audit
environment, so no derived index was justified. Add a rebuildable index only
after real project-local measurements show scan latency or memory pressure; the
authoritative history must remain the source of truth.

## Portability boundary

The audited platform is Linux with Python 3.10 and Git. `pathlib` and argv-based
subprocess calls are portable in principle, but file locks use atomic POSIX-like
filesystem semantics and cancellation uses terminate/kill behavior. Windows is
not claimed as production tested. Network filesystems with weak lock/rename
semantics are outside the current contract.
