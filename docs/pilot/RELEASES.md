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
