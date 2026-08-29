# Controlled pilot releases

## Layout and boundaries

```text
/opt/virtuoso-releases/<full-revision>/   immutable app + venv
/opt/virtuoso-current                    atomic symlink to active release
/etc/virtuoso                            shared privileged configuration
/var/lib/virtuoso/projects               shared authoritative state
/opt/virtuoso-agent-runtime              shared agent runtime
```

Release directories are root-owned and not writable by `virtuoso`. The venv uses
the existing symlink-safe service-group normalizer. Configuration, project state,
agent authentication and deployment identity are never copied into or replaced by
a release. Commands require the configured human operator and never start/stop
systemd.

Durable release pointer, release records, and activation journal files are
root-owned, service-group-readable `0640`; their known directories are `0750`.
Release mutations restore that group/mode contract before reading legacy
records because root-created atomic JSON files otherwise inherit private `0600`
temporary-file modes. This reconciliation changes only group/mode metadata: it
never rewrites records, project/task history, deployment identity, or infers an
active release from `/opt/virtuoso-current`. Host verification reports
pointer-read, release-record, and operation-journal errors separately and
requires all durable identities to agree with the filesystem pointer.

## Single-command deployment

New systemd-enabled installs include the fixed launcher
`/usr/local/sbin/virtuoso-pilot`. It follows `/opt/virtuoso-current` and exposes
only defined Virtuoso operator subcommands. It is itself the `sudo` privilege
boundary: caller-supplied executable, source, service, configuration and state
paths are rejected. Every revision must have an exact record in the root-owned,
non-writable `/etc/virtuoso/release-trust.json`. The record fixes the source
identity selected by the administrator and binds embedded commit bytes, tree and
a separately installed root-owned Git archive with SHA-256. The root process never
opens the user-writable checkout or its Git configuration/object database. Dirty
working-tree files are therefore neither trusted nor copied. The launcher
reconstructs a root-only temporary Git snapshot and passes only that snapshot to
the orchestrator with Python isolated mode, a sanitized environment and bounded
argv execution (`shell=False`).

```bash
sudo install -o root -g root -m 0755 \
  /path/to/verified/virtuoso/deploy/virtuoso-pilot \
  /usr/local/sbin/virtuoso-pilot
```

For an existing host, render a candidate trust record as the unprivileged
reviewer, inspect its fixed source and digests, and have the administrator install
that exact reviewed file. Never grant the launcher a subcommand that writes its
own trust policy: code promotion and deployment authorization remain separate
boundaries.

```bash
/usr/bin/python3 -I scripts/render_pilot_release_trust.py \
  --source /path/to/verified/virtuoso \
  --revision <full-40-character-revision> \
  --output /tmp/release-trust.json \
  --archive-output /tmp/release-<full-40-character-revision>.tar
python3 -m json.tool /tmp/release-trust.json
sudo install -d -o root -g root -m 0700 /var/lib/virtuoso/release-trust
sudo install -o root -g root -m 0400 \
  /tmp/release-<full-40-character-revision>.tar \
  /var/lib/virtuoso/release-trust/<full-40-character-revision>.tar
sudo install -o root -g root -m 0600 \
  /tmp/release-trust.json /etc/virtuoso/release-trust.json
```

The initial bootstrap uses the target snapshot's orchestrator when the active
release predates `scripts/virtuoso_pilot.py`. That code is executed as root only
after all three trust bindings pass and only from the root-only snapshot. Once an
active entrypoint exists, the same trust gate remains in front of it. A writable
checkout alone can never nominate new root-executed code.

Always inspect the read-only transaction plan first:

```bash
sudo virtuoso-pilot --json deploy <full-40-character-revision> --plan
```

Plan mode verifies the exact commit, active/previous release identities, service
and maintenance state, verified-backup evidence, target agent-policy compatibility,
and rollback compatibility. It does not acquire a lock, write audit state, enter
maintenance, stop a service, prepare a release, or change configuration.
JSON output includes `status`, `stage`, `release_id`, `previous_release_id`,
`revision`, service and maintenance state, compatibility/migration evidence,
verification status, and recovery status. It never includes configuration bodies,
credentials, prompts, or raw subprocess output.

When the plan is ready and no policy migration is needed:

```bash
sudo virtuoso-pilot deploy <full-40-character-revision>
```

The command takes the global deployment lock, re-runs the plan to close the race,
then composes the existing maintenance, release prepare/validate/activate, build
identity, and host-verification boundaries. It controls only
`virtuoso.service`, using argv execution with `shell=False`. Apply requires UID 0;
the service continues to run as the dedicated non-root user. A minimal sudo rule
may authorize the exact `/usr/local/sbin/virtuoso-pilot deploy` command for the
operator group. The launcher still requires a separately installed root-owned
trust record and archive for the exact revision. Keep the command tagged
`NOSETENV`; do not authorize arbitrary Python, shell, `systemctl`, or wildcard
commands.

The lock is the existing tokenized, process-aware `FileLock` at
`<releases-root>/.virtuoso-deployment.lock`, inside the root-owned release
boundary. A live peer is never displaced;
a crashed peer can be recovered only after its bounded stale interval and a failed
process-liveness check. Transaction records live under
`.virtuoso/pilot/deployments/` and the global audit JSONL records start, success,
and failure without prompts, policy contents, credentials, or subprocess output.

### Explicit agent-policy narrowing

`/etc/virtuoso/agents.json` remains operator-owned. A deploy never replaces it
with a release template. If it exceeds the target release's immutable security
upper bound, the unapproved deploy stops without entering maintenance and prints
the exact semantic removals. An operator may authorize that reviewed plan with:

```bash
sudo virtuoso-pilot deploy <full-40-character-revision> \
  --approve-config-migration
```

The automatic plan can only disable an agent, remove capabilities, remove fallback
targets, remove fallback triggers, or neutralize an agent absent from the release
baseline. It never enables an agent, adds a capability, adds a fallback (including
Codex), adds a trigger, changes executable/adapter/probe trust, weakens a minimum
version, or guesses a new default. Those cases require a manual operator change and
a new plan. For example, replacing stale `fallback=[antigravity]` narrows to `[]`;
the operator may separately configure an allowed Codex fallback after review.

Before replacement, the candidate must be compatible with both the target and
the active previous release. The command creates a non-overwriting backup under
`/etc/virtuoso/backups/` whose name contains the deployment transaction and both
release revisions. The backup and replacement preserve owner, group, and mode.
The candidate is schema/semantics checked before writing, written through a
same-directory fsynced temporary file, atomically replaced, parent-fsynced, and
checked again. Configuration files and backup directories that are symlinks are
rejected. The backup subdirectory is deliberately outside the direct-file config
fingerprint set.

### Failure and recovery states

The machine-readable terminal state is one of:

- `success`: target is active, service/build/host verification passed, and
  maintenance entered by the transaction was exited.
- `failed_recovered`: the recorded previous release is running and verified. A
  safely narrowed config remains narrowed; the permissive backup is never restored
  automatically.
- `failed_maintenance_required`: pointer, journal, service, rollback, or host state
  could not be proven. Maintenance remains enabled for explicit reconciliation.

After target activation, recovery stops the target, reconciles only its exact
journal if needed, revalidates the recorded previous release against the current
narrowed configuration, checks the existing rollback plan, explicitly reactivates
it, starts it, and runs host verification. If the configuration candidate is not
safe for both releases, mutation is refused before maintenance. Pre-existing
maintenance is preserved rather than silently cleared.

The launcher never creates a backup of all project state. The existing verified
pilot-backup prerequisite remains mandatory. It never publishes product changes,
pushes a remote, changes project repositories, or relaxes disabled-first remote
delivery.

## One-time legacy adoption

With maintenance enabled, a verified backup available, and the service stopped:

```bash
sudo /opt/virtuoso/venv/bin/python /path/to/verified/virtuoso/scripts/release_pilot.py \
  adopt-current --legacy-prefix /opt/virtuoso
```

Marker-era adoption requires matching `INSTALLATION.json`, application `BUILD.json`,
and durable deployment identity. A pre-marker install may omit `INSTALLATION.json`
only when its BUILD identity, application version, known application files and venv
shape match the durable deployment. A present corrupt or mismatched marker never
falls back to pre-marker recognition. Adoption copies the known immutable install,
preserves the legacy directory, journals the exact adoption, and creates the current
pointer. Existing release metadata or pointer ambiguity fails closed. Install the
updated packaged unit explicitly and run
`systemctl daemon-reload`; neither action enables or starts the service.

For a legacy install, explicitly change only `VIRTUOSO_REPOSITORY_ROOT` in
`/etc/virtuoso/virtuoso.env` to `/opt/virtuoso-current/app` after adoption and
before validation. Preserve every other shared setting. Prepare and activate never
edit this file.

## Prepare and validate

Use a full commit revision and exact `release_<revision>` ID:

```bash
sudo python3 scripts/release_pilot.py prepare --revision <full-revision>
sudo python3 scripts/release_pilot.py validate \
  --release-id release_<full-revision> --revision <full-revision>
```

Preparation requires maintenance, inactive service and verified backup evidence. It
stages a Git archive and venv before atomic placement and does not change the current
pointer. Validation runs target Python as `virtuoso`, imports the application, loads
active configuration through a temporary service-readable environment snapshot with
the target root, probes agents and disabled remote gates, reads project/policy records,
and checks the cwd-independent launcher. Before agent probes, it semantically compares
the actual `VIRTUOSO_AGENT_CONFIG` with the prepared release's immutable pilot
agent-policy upper bound. A stale operator file that enables a forbidden agent,
expands capabilities or fallback behavior, or changes an adapter/executable contract
rejects the release; validation never rewrites `/etc`. The compatibility probe is
executed from the prepared release's own `app/scripts` directory with that release's venv; validation
never reads a developer checkout or ambient `PYTHONPATH`. Validation deletes the
temporary snapshot and reports incompatibility instead of migrating. A target that
predates the release-local probe contract must be superseded by a compatible release
rather than borrowing tooling from an operator source tree.

## Activate and reconcile

```bash
sudo python3 scripts/release_pilot.py activate \
  --release-id release_<full-revision> --revision <full-revision>
```

Activation rechecks maintenance, inactive service, backup, config fingerprint,
semantic agent-policy compatibility against the exact target, validation, exact
pointer and settled journals. The fingerprint is a canonical hash of the names and
SHA-256 content digests of every regular file directly in the shared config directory;
it detects byte changes between validation and activation but does not itself express
semantic compatibility or include release-local templates. It writes intent,
atomically replaces `/opt/virtuoso-current`, records active/previous releases, then commits. It never
starts the service. Startup validation and registry construction repeat the semantic
policy check to close the post-activation/restart drift window. After an interruption:

```bash
sudo python3 scripts/release_pilot.py status
sudo python3 scripts/release_pilot.py reconcile --operation-id <exact-operation-id>
```

Reconciliation accepts only the journaled old or new target.

## Start and verify

```bash
sudo systemctl start virtuoso.service
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/pilot_version.py
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/validate_pilot_config.py \
  --env-file /etc/virtuoso/virtuoso.env \
  --repository-root /opt/virtuoso-current/app
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/pilot_preflight.py \
  --env-file /etc/virtuoso/virtuoso.env \
  --repository-root /opt/virtuoso-current/app --expected-user virtuoso
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/verify_pilot_host.py
```

When the service is already active, preflight treats the configured Web port as
expected-in-use instead of producing the stopped-service availability warning.
The host verifier still performs the local HTTP check and correlates the
supervisor PID with the service cgroup.

## Rollback

```bash
sudo python3 scripts/release_pilot.py rollback-plan \
  --release-id <previous-release-id> --revision <previous-full-revision>
sudo python3 scripts/release_pilot.py activate --rollback \
  --release-id <previous-release-id> --revision <previous-full-revision>
```

The target must be the recorded superseded previous release with a current passing
compatibility result. Arbitrary downgrades and migrations are deliberately absent.
