# Pilot update and application rollback

Update is an explicit operator sequence:

1. Enter maintenance and wait for quiescence.
2. Create, verify, and if due restore-test a backup.
3. Export a bounded support bundle and record current build identity.
4. Stop `virtuoso.service` and confirm the supervisor drained.
5. Install the exact new revision into a new empty application prefix or release directory.
6. Validate configuration and schema/read compatibility.
7. Start and inspect liveness/health while maintenance still blocks claims.
8. Exit maintenance, then require readiness and run the quick pilot smoke.

Rollback changes application code/config only; it never resets a project Git
repository. Stop, preserve evidence, install the previous known release, check
that its readers support every schema written by the newer release, start, and
re-run health. There is no implicit mass migration and no automatic schema
downgrade. If compatibility cannot be proved, keep the service stopped, inspect
the support bundle, and recover forward with operator review.

A failed update is not permission to delete journals, `.ai`, worktrees, or
unknown records. Use the general recovery runbook and exact reconciliation
paths.

The Phase 24 installer intentionally implements clean install only. It refuses
`INSTALLATION.json`-marked prefixes, unknown non-empty prefixes, and orphaned
deployment identities. Reinstall/upgrade must not be simulated by deleting an
active prefix. A future release mechanism must preserve the immutable app,
privileged config, mutable project state, and external agent-runtime boundaries
and prove schema compatibility before pointer switching.
