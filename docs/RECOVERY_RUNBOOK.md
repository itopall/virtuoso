# Recovery runbook

This runbook is inspection-first and forward-only. Back up the canonical
repository and authoritative `.ai` metadata before any manual host-level work.
Do not edit durable JSON, journal intents, accepted snapshots or policy pointers
by hand.

## Common inspection sequence

1. Open Operations → System health and note `operator_attention` checks.
2. Inspect Issues/Quarantine, the project operation journal and recent timeline.
3. Export a bounded support bundle if authorized; record its fingerprint.
4. Inspect the relevant task/goal replay without executing anything.
5. Use only an existing explicit reconcile/retry action when exact identities
   match. If evidence is ambiguous, preserve it and escalate rather than guess.

## Stuck task

Inspect task state, active run, supervisor health, lease and workspace record.
For a live process, wait or request the existing cancellation action. For an
orphan, allow supervisor recovery to classify it according to configured orphan
policy. Retry/resume is a separate operator action and creates new attempt
history; it must not edit the old run.

## Supervisor takeover

Confirm the old lease is expired and the recorded PID is not alive. Start the
normal independent supervisor entry point; its lease logic performs takeover.
Do not delete a live lease file. Verify no duplicate run/provider action appears
in timeline and outbox after startup.

## Quarantine or corrupt local record

Inspect the issue path/type and nearby immutable evidence. Corruption is local
to that record/project scan. Do not “fix” JSON in place. Restore an exact file
from a known backup or repair the external prerequisite, then use the existing
authorized exact retry only for supported journal ambiguity. Otherwise retain
the issue and escalate.

## Journal ambiguity

Compare intent operation ID/type/subject/fingerprint with authoritative records.
The journal UI exposes only forward reconciliation for supported exact cases.
If two candidate records or pointers could match, do not retry: preserve and
escalate.

## Conflict workspace

Inspect integration/workspace status and conflict paths. Canonical target should
remain unchanged. Resolve by creating a new controlled attempt/replan/publish
flow; do not run reset/clean against the canonical repository.

## Stale publish

Compare stored target head, source snapshot and current target. A stale target
must be preflighted again through a new valid flow. Existing published history
remains immutable. A merge commit with a missing record is reconciled only when
its exact subject/message/parents match.

## Remote uncertainty

Use the Remote uncertainty view to correlate the issue, journal intent, local
delivery/PR record and normalized provider response. Do not repeat push/create
until the safe reconciliation path establishes missing vs exact-existing state.
Local cancellation is allowed only for proposed/ready records before a remote
side effect; it never deletes a branch, closes a PR or rolls back a push.

## Corrupt policy pointer

Inspect immutable policy definitions, activation records and policy-activation
journal. Reconciliation may set the exact current pointer only when definition,
version, superseded ID and fingerprint agree. Ambiguity stays quarantined. Never
select “latest file” by guess or auto-activate a draft.

## Backup/restore boundary

Back up canonical repositories, every project `.ai` authoritative tree, the
projects-root `.virtuoso` runtime evidence needed for open operations, and
configuration files/environment management. Worktrees and integration
workspaces are normally reconstructable only when no active/conflicted evidence
depends on them; preserve active/conflicted workspaces during incident handling.
