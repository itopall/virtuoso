# ADR 0025: Remote delivery and GitHub pull-request boundary

## Context

Virtuoso can validate, review, integrate, and publish accepted changes to a
local repository. Sending those changes to a remote repository introduces a
new credential, network, mutable-ref, hosted-collaboration, and crash boundary.
Treating local publish as implicit permission to push or create a pull request
would collapse independent human decisions and give agents indirect remote
authority.

## Decision

Add a disabled-by-default, operator-controlled remote-delivery subsystem. It
accepts only exact commits proven by published task or plan records. Generic Git
transport pushes that commit to a dedicated validated branch after read-only
preflight and explicit authorization. A separate optional GitHub provider can
propose, preflight, explicitly create, and read a pull request. The subsystem
has no merge, approval, auto-merge, branch-delete, CI mutation, or repository
administration operation.

## Why local publish precedes remote delivery

Local publish proves validation, human acceptance, source snapshot, and local
integration provenance through existing records. Worktree content, snapshots,
review-pending changes, and publish-ready proposals lack that complete boundary
and are ineligible. The remote record copies the immutable publish commit; a
later local branch movement cannot silently change delivery content.

## Why dedicated branch

Every delivery uses a deterministic `virtuoso/task/...` or
`virtuoso/plan/...` branch, or a strictly validated override under
`virtuoso/`. The explicit PR target is never a push destination. This prevents
the first remote feature from bypassing hosted review or directly changing a
protected branch.

## Why no force

The Git provider sends the exact `<commit>:refs/heads/<dedicated-branch>` refspec
without `--force` or `--force-with-lease`. An absent branch may be created; an
exact existing commit is idempotent; any other head is a collision. Virtuoso
does not overwrite, rewrite, rebase, or resolve a remote history.

## Why push is separate authorization

Proposal and preflight are evidence-building operations. Push is the external
mutation, so it requires `remote.delivery.push`, an authenticated human
operator, an enabled feature flag, a durable exact journal intent, and a fresh
remote-state recheck. Agent, planner, reviewer, and service principals are
denied regardless of policy mistakes.

## Why PR creation is separate from push

A branch is Git transport state; a pull request is a hosted collaboration
object with title/body, target, review, checks, and external lifecycle. A
successful push creates neither a PR proposal nor a PR. The operator separately
reviews and may edit bounded redacted PR text, runs PR preflight, and explicitly
authorizes one create.

## Why PR merge is excluded

Merge changes the remote target and normally depends on organization-specific
review and CI policy. It is beyond the local acceptance and delivery authority
established here. The provider interface deliberately has no merge, review
approval, or auto-merge method. Virtuoso may observe an externally merged state
without claiming it authorized or performed that merge.

## Credential model

Virtuoso stores no GitHub token, password, private key, or credential material.
Git uses an externally configured credential helper or SSH agent; GitHub uses
existing verified `gh` authentication. Preflight exposes only normalized
available/unavailable/insufficient state. Credential-bearing remote URLs are
redacted before durable records, audit, or UI; provider stderr is reduced to a
bounded normalized error.

## Provider abstraction

`RemoteDeliveryProvider` owns generic remote discovery, ref inspection, and
dedicated-branch push. `PullRequestProvider` owns verified contract checks,
exact branch-pair lookup, creation, and status observation. The latter contains
no merge mutation. Common GitHub HTTPS and SSH URLs must resolve to a proven
host/owner/repository identity before PR operations; custom Git remotes remain
eligible only for generic delivery.

The `gh` implementation verifies the installed executable, required help
contracts, auth status, and JSON fields. Human-formatted create output is
ignored. `gh` was absent in the implementation environment, so the real
provider correctly failed closed and a contract-faithful fake exercised PR
side effects in tests.

## Freshness

Delivery preflight records exact source-branch and target-branch heads. Push
re-reads both and rejects unexpected state. PR preflight records its target
head; create rechecks the dedicated source commit and target head. Divergence is
reported to the operator and is never automatically fetched, merged, rebased,
or resolved. `git ls-remote` avoids mutating local remote-tracking refs.

## Idempotence

Delivery and PR IDs derive from immutable subjects and ref tuples. Repeating a
push when the remote dedicated branch already contains the exact source commit
is successful without another meaningful mutation. Before PR create, exact
repository/source/target lookup binds one existing PR; multiple matches are
ambiguous and zero permits one create.

## Crash reconciliation

Before an external side effect, `FilesystemOperationJournal` records the exact
intended remote, refs, commit, and expected heads. If the remote mutation
succeeds but local finalization crashes, explicit forward reconciliation only
inspects: exact branch commit finalizes delivery, and one exact branch-pair PR
binds its identity. Missing intents, conflicting heads, unsafe URLs, or multiple
PRs create uncertainty issues. Reconciliation never force-updates, creates a
second PR, or rolls back remote state. Stable event IDs allow missing terminal
outbox records to be rebuilt.

## Offline behavior

Remote and GitHub features are independently disabled by default. Unavailable
network, credentials, CLI, provider, or rate limit yields a bounded remote
failure and no automatic retry. Local execution, review, planning, publishing,
observability, and replay continue normally.

## Remote divergence

When the remote target object is locally available, ancestry is classified as
synchronized, remote-behind, remote-ahead, or diverged. Otherwise it is
unknown. Unsafe or unprovable delivery preflight fails closed. PR preflight
exposes the classification and freezes the observed target head for the create
recheck. No fetch/merge workflow is hidden inside a read page.

## Rejected alternatives

- Push immediately after local publish: conflates local acceptance and remote
  authority.
- Create a PR immediately after push: removes a separate hosted-object decision.
- Push the target branch directly: bypasses the dedicated review boundary.
- Force or force-with-lease: permits remote history replacement in the first
  version.
- Parse human `gh` output or arbitrary owner/repository input: unverified and
  injection/error prone.
- Store credentials in project JSON: creates a secret-management subsystem and
  leaks provenance.
- Automatic retries, fetch/rebase, merge, CI rerun, or branch deletion: mutates
  remote state without a fresh bounded operator decision.
- GitHub API merge/approval/auto-merge methods: exceed this phase's authority.

## Consequences

Virtuoso can prove exactly which locally published commit was proposed, checked,
authorized, pushed, and associated with a hosted PR. Dedicated branches,
freshness checks, normalized errors, explicit capabilities, and journal-backed
forward reconciliation limit remote risk. Operators must configure credentials,
allowlisted remotes, targets, and feature flags externally, and must resolve
divergence or ambiguous remote state outside Virtuoso before retrying. Remote
merge remains an external action visible only as observed history.
