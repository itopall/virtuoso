# Pilot update and application rollback

Application updates use the controlled lifecycle in [RELEASES.md](RELEASES.md).
The clean installer remains a clean-install tool and must not bypass an existing
deployment identity.

## Update sequence

1. Enter maintenance and wait for all work to settle.
2. Create and verify a backup; complete a restore drill when due.
3. Stop `virtuoso.service` and confirm it is inactive.
4. Prepare an exact full Git revision into a new immutable release directory.
5. Validate that release against shared configuration and authoritative state.
6. Activate the exact release ID and revision. Activation only switches the current
   pointer; it never starts the service.
7. Start explicitly, then verify version, configuration, preflight, liveness, health
   and readiness while maintenance remains enabled.
8. Exit maintenance only after operator review.

## Rollback boundary

Rollback is explicit activation of the recorded previous release. First run
`rollback-plan` and prove reader/schema compatibility with current shared state.
Rollback does not restore `.ai`, repositories, configuration, backup evidence,
attempts, or deployment identity. There is no automatic rollback or schema downgrade
guess. If compatibility is not proven, keep the service stopped and recover forward.

A failed update is never permission to delete journals, `.ai`, worktrees, or unknown
records. Reconcile an interrupted activation by its exact operation ID.
