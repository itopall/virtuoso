# Pilot backup and restore

## Data classification

| Class | Data | Treatment |
|---|---|---|
| A — authoritative | all Git refs/objects, project-authored `.ai`, external per-project `.virtuoso` state, reviewed JSON config | required in recovery copy |
| B — reconstructable | clean physical worktrees and integration checkouts | records/refs backed up; filesystem copy omitted |
| C — ephemeral | locks, temporary files, caches, process state | excluded |

An active or dirty preserved workspace is not reconstructable enough for this
pilot workflow, so backup fails. SSH keys, credential stores, GitHub tokens,
secret environment values, and hardware identifiers are never copied.

## Consistency and creation

Enter maintenance, wait for all work to settle, stop the pilot service so no
other mutation entry point remains live, then create:

```bash
python3 scripts/pilot_maintenance.py enter --reason "backup"
sudo systemctl stop virtuoso
python3 scripts/backup_pilot.py create --destination /backup/virtuoso --project pilot-project \
  --include-config /etc/virtuoso/authorization.pilot.json
```

The command refuses an active/standby/draining supervisor as well as
running/cancel-requested tasks, active publish/integration/
remote mutations, unfinished or corrupt journal records, corrupt typed records,
dirty canonical Git content, and dirty recorded workspaces. It writes an
`.incomplete` directory, creates a Git bundle with all refs, copies external
`.virtuoso/projects/<project>` state without following symlinks, checks allowed
non-secret JSON configuration, hashes
every file with SHA-256, then atomically renames the directory. Incomplete
directories remain visibly incomplete for inspection; there is no auto-delete.

SHA-256 proves integrity, not authenticity. Signing and encrypted secret backup
are non-goals.

## Verify and restore drill

```bash
python3 scripts/backup_pilot.py verify /backup/virtuoso/backup_ID
python3 scripts/restore_pilot.py /backup/virtuoso/backup_ID \
  --destination /var/lib/virtuoso-restore-test --project pilot-project
```

Verification strictly reads the manifest, rejects unknown/path-escaping data,
compares the exact file set and every checksum, and verifies each bundle from a
temporary bare repository. Restore first repeats verification, rejects symlink
or non-empty destinations, clones the selected bundles, runs `git fsck --full`,
copies project state outside the cloned canonical repository, compares durable
state checksums, scans task/workspace/
plan/policy records, and reads a bounded event-log prefix. It never calls a
provider, resumes a task, copies credentials, or overwrites a live project.

Successful verification writes a typed `BackupVerificationRecord`. Only a
successful restore drill adds `restore_drill_at`. Exit maintenance after the
copy, verification record, restored read checks, and backup destination checks
are reviewed: start the service, inspect liveness/health while maintenance still
blocks claims, exit maintenance, then require readiness. No other CLI or embedder
mutation may run during the stopped-service backup window. A backup without a
successful restore drill is not accepted.

For transition safety, backup also recognizes an old project-local `.ai` state
tree when no external project state exists. It labels the payload
`legacy_runtime_state` and restore places it at the new external boundary. This
compatibility never deletes or rewrites the source repository.
