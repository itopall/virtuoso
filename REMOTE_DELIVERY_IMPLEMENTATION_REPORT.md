# REMOTE DELIVERY IMPLEMENTATION REPORT

## 1. Summary

Phase 21 adds a disabled-by-default remote boundary from immutable local task or
plan publish commits to an explicitly authorized dedicated Git branch and an
independently authorized GitHub pull request. Virtuoso can observe a PR but has
no remote merge authority.

## 2. Files added

- `virtuoso/core/remote_delivery.py`
- `virtuoso/core/remote_delivery_service.py`
- `virtuoso/remote/__init__.py`
- `virtuoso/remote/base.py`
- `virtuoso/remote/git.py`
- `virtuoso/remote/github.py`
- `virtuoso/storage/remote_delivery_store.py`
- `tests/test_remote_delivery.py`
- `docs/decisions/0025-remote-delivery-github-pr.md`
- `REMOTE_DELIVERY_IMPLEMENTATION_REPORT.md`

## 3. Files modified

Configuration/bootstrap, authorization policy, event registration, operation
journal, task-service composition, observability projections, Web, Telegram,
`config/authorization.json`, and `ARCHITECTURE.md` were extended.

## 4. Remote delivery architecture

The sequence is local published record → immutable delivery proposal →
read-only preflight → human push authorization → exact dedicated-branch push →
separate PR proposal/preflight → human PR-create authorization → read-only
status. No stage implies the next.

## 5. Delivery subject

`RemoteDeliverySubject` has closed task/plan publish types and copies project,
publish ID, exact source commit, local target branch/head, and bounded publish
provenance.

## 6. Delivery record schema

Schema-v1 `RemoteDeliveryRecord` stores identity, subject, source proof, selected
remote/repository, dedicated branch, explicit target, status timestamps,
preflight heads/results, authorization, remote commit, failure, and stable event
identity.

## 7. Delivery lifecycle

The minimal lifecycle is `proposed`, `checking`, `ready`, `authorized`,
`pushed`, `failed`, or `cancelled`. Failed records require a new explicit
preflight; pushed/cancelled records are terminal.

## 8. Remote configuration

`VIRTUOSO_REMOTE_DELIVERY_ENABLED=false` and
`VIRTUOSO_GITHUB_PR_ENABLED=false` are safe defaults. Allowlisted/default
remotes and a positive operation timeout are separately validated.

## 9. Remote discovery

Git discovery enumerates configured remote names and obtains URLs without
mutation. Only allowlisted entries are returned to callers.

## 10. Remote allowlist

Every proposal, preflight, push, and reconciliation revalidates the named
remote against configuration. Missing/ambiguous selection or unknown names fail
closed.

## 11. Credential handling

Virtuoso creates no credential store. Git credential helpers/SSH agents and an
existing `gh` login remain external. Only normalized availability/errors are
recorded.

## 12. Remote URL redaction

HTTP userinfo/query and SSH user prefixes are removed before URLs enter records,
audit, or UI. Provider stderr is never persisted; credential-shaped PR text is
redacted.

## 13. Provider abstraction

`RemoteDeliveryProvider` separates generic Git discovery/inspection/push.
`PullRequestProvider` separates hosted PR verification, lookup, creation, and
read-only status. Neither interface contains remote merge.

## 14. Git transport implementation

The implementation uses bounded `ProcessRunner` argv calls and `git ls-remote`
for ref reads. Push is exactly
`git push --porcelain <remote> <source-commit>:refs/heads/<dedicated>` with no
shell, force, target-ref push, fetch, merge, or rebase.

## 15. GitHub provider

The optional `gh` provider uses exact repository/source/target queries and JSON
fields for PR identity/status. Human create output is ignored. Common HTTPS and
SSH GitHub remotes map to a strict host/owner/repository identity.

## 16. Provider contract verification

Runtime verification checks executable presence, version, required command
help, host-specific auth status, and structured JSON support before use. `gh`
was absent locally, yielding the expected fail-closed unavailable state; fake
provider tests cover the verified contract.

## 17. Remote branch naming

Defaults are `virtuoso/task/<publish-id>` and
`virtuoso/plan/<publish-id>`. Strict validation rejects target-like, traversal,
control, whitespace, lock-suffix, and `refs/` inputs; overrides must remain
dedicated.

## 18. Remote preflight

Preflight verifies the immutable local commit, configured/allowlisted remote,
target existence, credentials/reachability, dedicated-branch state, exact
remote heads, repository identity, and locally provable divergence. It performs
no remote mutation or local fetch.

## 19. Branch collision

Absent is eligible, exact source commit is idempotent, and any different head is
`remote_branch_collision`. No overwrite or conflict resolution occurs.

## 20. Remote freshness

Expected delivery and target heads are frozen at preflight and re-read before
push/PR creation. Changes produce `remote_state_stale`. Divergence is surfaced,
not automatically resolved.

## 21. Push authorization

Push requires enabled configuration, `remote.delivery.push`, an authenticated
human operator, a ready record, exact journal intent, and a fresh remote state.
Proposal and preflight capabilities cannot push.

## 22. Push implementation

Only the recorded source commit is passed to Git. Main/master/current target is
never a push destination. The UI requires an explicit confirmation POST.

## 23. Push idempotence

An already-pushed record returns unchanged. An exact already-present remote
branch completes without a second meaningful mutation when target freshness
also matches.

## 24. Push crash recovery

If the remote accepted the ref but local finalization crashed, forward
reconciliation observes the exact branch commit and finalizes once. Missing
intent/conflicting state is quarantined; reconciliation never calls push.

## 25. Pull request architecture

PR is a distinct durable object bound to one pushed delivery, proven repository,
dedicated source branch, explicit target, and exact source commit.

## 26. PR record schema

`PullRequestRecord` stores proposal text, source/target, preflight target,
authorization, remote number/safe URL, create/observation timestamps, remote
state/checks, failure, and stable event identity.

## 27. PR proposal

Only a pushed delivery with proven GitHub repository identity is eligible.
Deterministic bounded defaults reference publish, commit, and delivery IDs and
state that Virtuoso does not merge.

## 28. PR authorization

PR proposal/preflight requires `remote.pr.propose`; create separately requires
`remote.pr.create`, enabled GitHub configuration, and a human operator. The Web
create action requires explicit confirmation.

## 29. PR creation

Create rechecks source and target heads, queries the exact branch pair, and
creates only when none exists. The returned URL must be HTTPS on the proven
provider host before persistence/display.

## 30. PR idempotence

One existing exact PR is bound; repeated local create returns the same record.
Multiple matches are `remote_pr_uncertain` and never trigger creation.

## 31. PR crash recovery

An authorized journaled record with one exact remote PR is rebound without a
second create. Zero remains pending manual action; multiple/invalid state is
quarantined.

## 32. PR status observation

Explicit refresh records open/closed/merged/unknown plus bounded check status.
An externally merged state is observation only and never alters Virtuoso human
review.

## 33. Remote merge prohibition

No provider/service/gateway method merges, approves, enables auto-merge, deletes
branches, or mutates CI. Remote branches are preserved.

## 34. Remote target divergence

Known ancestry is classified as synchronized, remote-behind, remote-ahead, or
diverged; missing local remote objects are unknown. Delivery fails closed where
safe integration cannot be proven. No fetch/merge/rebase is implicit.

## 35. Offline behavior

Network/auth/provider unavailability produces a bounded remote failure while
all local workflow and read pages remain functional. Retries are manual only.

## 36. Error normalization

Timeout, unavailable, auth, permission, and rate-limit failures map to stable
codes. Raw credential-bearing command errors are excluded from durable state.

## 37. Authorization

New capabilities are `remote.read`, delivery propose/preflight/push, and PR
propose/create/read. Agents are hard-denied all remote mutations even under a
misconfigured role; service/planner/reviewer principals fail the human-operator
guard.

## 38. Audit/events/outbox

Eight remote events cover proposal, ready, pushed/failed, PR proposal,
created/failed, and observed state. Stable pushed/created event IDs use the
existing outbox; reconciliation rebuilds a missing terminal outbox record.

## 39. Operation journal interaction

The narrow journal adds only `remote_delivery_push` and `remote_pr_create` exact
intents. It is forward-only and cannot roll back an external system.

## 40. Observability integration

Task and goal timelines expose remote proposal, preflight, authorization, push,
PR create, and observed-state records. Task decision trace resolves local
publish → delivery → PR.

## 41. Replay interaction

Replay adds only local publish, delivery, and PR record IDs under durable
references. Export performs no provider call and includes no remote secret,
source blob, or live status.

## 42. Web changes

`/remote/{project}` provides escaped status, exact heads/divergence, authority,
safe external links, proposal/preflight/push/PR/status controls, and explicit
confirmations. Offline state is rendered normally.

## 43. Telegram/CLI changes

Telegram adds read-only `/remote <task-id>` counts/state. It cannot push or
create a PR. No mutation CLI was added.

## 44. Tests added

Seventeen focused tests cover source eligibility, disabled defaults, allowlist/ref
safety, collisions/freshness, exact/idempotent push, journal recovery, agent
denial, plan provenance, PR separation/idempotence/recovery/observation, URL
safety, offline behavior, escaped Web output, and three smokes.

## 45. Full test results

Baseline: 346 tests passed with one expected loopback socket smoke skip. Final
gate: 363 tests passed with the same one expected skip. Focused Phase 21: 17
tests passed, including all three remote smokes.

## 46. Task remote-delivery smoke

A real temporary Git project and bare remote proved that the exact published
commit reaches only the dedicated branch while the target remains unchanged.
A fake GitHub provider received no create call until the later explicit PR
action boundary.

## 47. Plan remote-delivery smoke

A published plan record retained goal/version/integration/source provenance,
then moved through explicit preflight and dedicated-branch push to a separate PR
proposal with zero automatic creation.

## 48. Collision smoke

An unrelated remote delivery-branch head yielded a failed preflight. No push,
force, target mutation, or PR call occurred.

## 49. Git commits

- `0a7011b feat: add remote delivery proposal boundary`
- `025b33c feat: add authorized remote push and github PR boundary`
- `d22d2cc feat: expose remote delivery status and trace`
- `27a0405 test: verify remote idempotence and no-force safety`
- `docs: define remote delivery boundary` (this report/ADR/architecture commit)

No repository push or PR creation was performed as part of implementation
delivery.

## 50. Backward compatibility

Remote records live under a new `.ai/remote-delivery` namespace. New dataclass
fields have defaults, existing configuration defaults disable all remote
mutation, legacy publish/replay records require no rewrite, and the prior 346
tests remain authoritative.

## 51. Remaining risks

There is an unavoidable network TOCTOU interval between `ls-remote` and ordinary
no-force push because force-with-lease is deliberately forbidden. Server-side
non-fast-forward rules and post-push exact verification contain it; ambiguous
results are quarantined. GitHub Enterprise host behavior depends on an
externally configured compatible `gh` installation.

## 52. Deliberately not implemented

Automatic delivery/PR, force/direct target push, merge/approval/auto-merge,
branch deletion, CI retry, issues/admin/permissions, credential/OAuth/App
management, fetch/rebase/conflict resolution, remote workers, external queues,
databases, or autonomous planner/agent delivery were not implemented.

## 53. NEXT_FIXES

- Add a dedicated operator view that correlates remote uncertainty issues with
  their exact journal intent and last normalized provider response.
- Add explicit cancellation records for still-proposed/ready local remote
  records without touching remote refs.

## 54. NEXT_ARCHITECTURE

- Define a provider-neutral immutable remote review evidence contract if
  multiple hosted Git services are required.
- Consider a server-supported atomic create-only ref protocol only if it can
  preserve the no-force invariant across providers.

## 55. NEXT_FEATURES

- Optional bounded `PlanReplayBundle` with local integration/publish and remote
  record references only.
- Read-only structured PR check/review summaries where the verified provider
  contract exposes them consistently.
- Explicit operator workflow for a new delivery record after remote divergence
  is resolved externally.
