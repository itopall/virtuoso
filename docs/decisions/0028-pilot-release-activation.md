# ADR 0028: Controlled pilot release activation

Status: Accepted

## Context

The clean installer correctly rejects a durable deployment identity, so it cannot
also be the update mechanism. Deleting identity or overwriting `/opt/virtuoso` would
break provenance and create unsafe crash windows.

## Decision

Use root-owned immutable revision directories, one atomic current symlink, typed
release records and an exact activation journal. Release mutation is human/operator
authorized by `operations.maintenance` and requires maintenance, inactive service
and verified backup evidence.

## Immutable releases and shared state

Application and venv live under `/opt/virtuoso-releases/<revision>`. Configuration
in `/etc/virtuoso`, canonical repositories under `/var/lib/virtuoso/projects`,
external mutable project state under its `.virtuoso/projects` subtree, and the
agent runtime remain shared. Releases never recreate deployment identity or rewrite state.

## Current pointer, activation and recovery

`/opt/virtuoso-current` is atomically replaced. Exact target, prior release and
revision are journaled before switching. Reconciliation accepts only recorded old or
new targets and never guesses. Activation never starts systemd.

## Legacy adoption

An explicit one-time operation compares legacy `BUILD.json`, `INSTALLATION.json` and
durable identity, copies the known immutable prefix, and creates the pointer. For a
verified install that predates `INSTALLATION.json`, absence of the marker is accepted
only when BUILD identity, application version, known app files and venv shape match
the durable deployment. A present invalid marker always fails. The legacy prefix
remains; pointer or release-metadata ambiguity is rejected.

## Rollback and schema compatibility

Rollback explicitly activates the recorded previous release after compatibility and
operational gates pass. Project Git, `.ai`, attempts, policy and backup evidence are
not rolled back. Records must be readable at architecture version 24 without implicit
migration. General migration and schema downgrade are outside this decision.

## systemd

The hardened unit executes through `/opt/virtuoso-current` and retains the dedicated
user, deterministic HOME/PATH, `ProtectSystem=strict`, and narrow writable root.

## Rejected alternatives

- In-place overwrite: non-atomic and destroys rollback evidence.
- Identity recreation: breaks provenance.
- Per-release shared-state copies: creates competing authorities.
- Automatic rollback/start: bypasses operator judgment.
- General migrations: outside the bounded pilot contract.

## Consequences

Updates are exact and recoverable on one host. Preserved releases consume disk and
require operator-managed retention. Compatibility stays intentionally bounded until
an explicit migration architecture exists.
