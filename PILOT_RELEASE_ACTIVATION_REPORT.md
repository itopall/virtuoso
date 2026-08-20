# PILOT RELEASE ACTIVATION REPORT

## 1. Executive Summary

Virtuoso now has a first-class, human-controlled application release boundary. The
clean installer remains fail-closed, while an explicit release tool prepares exact
Git revisions in new immutable directories, validates them against shared pilot
state, atomically switches a current-release symlink, and reconciles interrupted
activation exactly. No implementation or test touched the running installation,
shared project state, backup evidence, or systemd service.

## 2. Why Clean Install Was Insufficient

The clean installer intentionally refuses an orphan durable deployment identity.
Reusing it for update would require deleting evidence, overwriting an installed
prefix, or weakening this check. Release update is therefore a separate operation
with distinct prerequisites and recovery semantics.

## 3. Release Architecture

`PilotReleaseManager` separates prepare, validate, activate, reconcile, legacy
adoption, status and rollback planning. `PilotReleaseStore` persists strict typed
records and a global exact operation journal below the existing pilot state root.
`scripts/release_pilot.py` is the explicit operator interface and never starts or
stops the service.

## 4. Filesystem Layout

```text
/opt/virtuoso-releases/<full-revision>/
    app/                 exact Git archive plus generated BUILD.json
    venv/                root-owned, service-group-readable runtime
    INSTALLATION.json

/opt/virtuoso-current -> /opt/virtuoso-releases/<active-revision>
/etc/virtuoso                         shared configuration
/var/lib/virtuoso/projects            shared authoritative state
/opt/virtuoso-agent-runtime           shared agent runtime
```

The clean installer also creates its explicit current pointer only after the staged
payload is committed. It still rejects an existing prefix, pointer, or orphan
deployment identity.

## 5. Release Record

`PilotReleaseRecord` schema version 1 records exact release ID/revision/prefix,
preparer, application and architecture versions, compatibility state and reason,
configuration fingerprint, prior release, activation time and minimal status:
`prepared`, `active`, `superseded`, or `rejected`. Unknown fields, invalid revisions,
ID/revision mismatches and architecture versions other than 24 fail closed.

## 6. Prepare

Prepare requires a human operator with `operations.maintenance`, enabled maintenance,
an exactly inactive/failed service, verified backup evidence, and a full exact Git
commit. It builds in a temporary sibling directory, installs an isolated venv,
normalizes service-readable permissions without following symlinks, writes a release
BUILD linked to the existing deployment ID, and atomically places the new directory.
Failure removes only the recognized incomplete staging directory. Prepare never
changes the deployment identity, configuration, project data, current pointer, or
service state.

## 7. Compatibility Validation

Validation uses the target venv as the service account and verifies Python, FastAPI
and Virtuoso imports; BUILD/deployment/architecture agreement; venv access; active
typed configuration; project, task, workspace, plan, policy and execution-context
readability; agent/runtime probes; remote-disabled-first gates; and launcher
`cwd`/`shell=False` behavior. It requires no migration. A temporary `0640`
service-group-readable environment snapshot supplies the target application path and
is deleted afterward; active configuration is not rewritten. A standalone probe can
inspect a target revision that predates the release mechanism itself.

## 8. Current Pointer

The current pointer is an absolute symlink to one direct child of the release root.
Activation creates a unique temporary symlink and uses `os.replace` for atomic
replacement, then verifies the exact target. Non-symlink pointers, escaped targets,
missing releases and ambiguity are rejected.

## 9. Activation

Activation rechecks human authorization, maintenance, stopped service, verified
backup, exact release ID/revision, passing validation, unchanged configuration
fingerprint, prepared/superseded status, exact current pointer and settled project and
release journals. It never starts the service. The previous release is retained and
recorded.

## 10. Activation Journal / Recovery

Before switching, an immutable intent records the target and previous release IDs,
revisions and prefixes plus rollback intent. After pointer switch, release metadata
and the typed pointer are written and the operation is committed. Reconciliation is
forward-only: it accepts only the journaled previous or target pointer and otherwise
fails as ambiguous. Tests inject a crash after the pointer switch and prove exact,
non-duplicating completion.

## 11. Legacy Adoption

`adopt-current` is explicit and applies the same authorization/maintenance/service/
backup gates. It compares legacy `INSTALLATION.json`, application `BUILD.json`, and
durable deployment identity, copies the known immutable prefix into its revision
directory, journals adoption, and creates the current pointer. It preserves the
legacy prefix and fails closed on unknown identity, pre-existing destination, current
metadata, or ambiguous pointer.

## 12. Rollback Boundary

`rollback-plan` is read-only. Rollback activation requires the explicitly selected
recorded previous release, `superseded` status, passing compatibility for the current
configuration, stopped service, maintenance and backup. It switches application code
only. Project Git, `.ai`, attempts, policy, configuration, deployment identity and
backup evidence are never rolled back. There is no automatic rollback or downgrade
guess.

## 13. systemd Changes

The unit now uses `/opt/virtuoso-current/app` and its venv for `WorkingDirectory`,
`ExecStartPre`, and `ExecStart`. It retains `User=virtuoso`, `Group=virtuoso`,
deterministic agent PATH and HOME, `NoNewPrivileges=true`, `PrivateTmp=true`,
`ProtectSystem=strict`, `ReadWritePaths=/var/lib/virtuoso`, and `UMask=0077`. The
unit does not add writable access to release directories.

## 14. Shared State Guarantees

Tests byte-compare durable deployment identity, active configuration and a fixture
representing historical attempts 1–3 before and after prepare/activation/rollback.
Release operations do not call project initialization and use read-only project
views for record and journal scans.

## 15. Deployment Identity Behavior

The durable deployment ID and installed architecture identity are preserved.
Generated release BUILD records reuse the deployment ID and record the exact release
revision. Release-aware `pilot_version.py` prefers the active application BUILD while
cross-checking deployment ID and architecture against durable state.

## 16. Backup Requirement

Prepare, adopt, activate and reconcile require the latest durable verification result
to be `verified` or `restore_verified`. Absence/failure blocks. The mechanism does not
create, delete, or rewrite backup records and does not claim a backup freshness SLA.

## 17. Authorization

Mutations reuse the existing human-only `operations.maintenance` capability and also
require `PrincipalType.OPERATOR`. Agents cannot acquire the capability even through a
misconfigured role. Status/rollback planning require authorized observability reads.
Authorization remains independent from maintenance, backup, compatibility and state
preconditions.

## 18. Security Review

- No `shell=True`, force Git, remote delivery, PR creation, service start, credential
  copy, project reset, or in-place release overwrite was added.
- Git content comes from an exact verified full revision using argv subprocesses.
- Target validation runs with deterministic HOME/PATH and no ambient `PYTHONPATH`.
- Config contents are fingerprinted, not persisted in release metadata.
- Temporary validation config is service-group readable, removed after use, and does
  not become part of the release.
- Remote delivery and GitHub PR gates remain false in the pilot template and must
  pass the disabled-first preflight check.

## 19. Tests Added

Ten release lifecycle tests cover orphan clean-install refusal, preparation with an
existing identity, staging cleanup, shared-state/config/history immutability, venv
service access, schema failure, all activation gates, atomic pointer switching,
previous-release preservation, crash reconciliation, explicit rollback, ambiguous
legacy adoption, systemd pointer use and remote safe defaults. Existing installation
and deployment tests were updated for the pointer-based repository root.

Focused pilot/release tests: **44 passed**.

## 20. Full Test Results

Command (the environment override preserves and avoids mutating the user's active
pilot authorization file):

```bash
VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot \
  python3 -m unittest discover -s tests
```

Result: **442 passed, 1 skipped**, 0 failures, in 157.366 seconds. The skip is the
existing sandbox loopback-socket smoke.

## 21. Invariant Results

```bash
VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot \
  python3 scripts/run_invariant_tests.py
```

Result: **205 passed**, 0 failures, in 102.891 seconds.

Additional checks passed:

```bash
bash -n scripts/install_pilot.sh
python3 -m py_compile <changed Python modules and scripts>
git diff --check
```

## 22. Git Commits

- `434a28f feat: add controlled pilot release activation`
- Documentation/report commit: this report's commit.

The pre-existing user files `config/authorization.json` and
`config/authorization.json.pre-pilot` were not staged or modified by this work.

## 23. Remaining Limitations

- No real-host adoption or activation was executed in this source-only task.
- Compatibility is bounded to architecture version 24 and read-compatible records;
  there is no migration framework.
- Release retention/deletion is manual; active releases are never automatically
  removed.
- Backup verification has no configured maximum age in this mechanism.
- The historical raw `d5252a9` target predates release-aware `pilot_version.py`.
  Its application can be prepared/validated by the standalone probe, but that old
  script reports the durable original install revision. To satisfy the requested
  version output as well as carry all `d5252a9` execution fixes, the recommended
  first controlled target is descendant release commit `434a28f`.

## 24. Exact Real-Host Update Procedure

These commands are documentation only and were **not** run during implementation.
They assume the stated maintenance, stopped-service and verified-backup evidence.
Review each command and the current status before proceeding.

```bash
cd /home/vest/virtuoso
git status --short
git rev-parse 434a28f

# Inspect current evidence using the known legacy venv and new source-only tool.
sudo /opt/virtuoso/venv/bin/python scripts/release_pilot.py status

# One-time explicit adoption; preserves /opt/virtuoso and deployment.json.
sudo /opt/virtuoso/venv/bin/python scripts/release_pilot.py \
  adopt-current --legacy-prefix /opt/virtuoso

# Operator edits only VIRTUOSO_REPOSITORY_ROOT to:
# /opt/virtuoso-current/app
sudoedit /etc/virtuoso/virtuoso.env

# Install the pointer-aware unit; this does not enable or start it.
sudo install -o root -g root -m 0644 \
  deploy/systemd/virtuoso.service /etc/systemd/system/virtuoso.service
sudo systemctl daemon-reload

# Prepare and validate the exact implementation release.
revision=$(git rev-parse 434a28f)
sudo /opt/virtuoso/venv/bin/python scripts/release_pilot.py \
  prepare --revision "$revision"
sudo /opt/virtuoso/venv/bin/python scripts/release_pilot.py \
  validate --release-id "release_${revision}" --revision "$revision"
sudo /opt/virtuoso/venv/bin/python scripts/release_pilot.py status

# Explicit atomic activation. This still does not start the service.
sudo /opt/virtuoso/venv/bin/python scripts/release_pilot.py \
  activate --release-id "release_${revision}" --revision "$revision"

# Operator-controlled start and verification while maintenance remains enabled.
sudo systemctl start virtuoso.service
sudo systemctl status --no-pager virtuoso.service
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/pilot_version.py
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/validate_pilot_config.py \
  --env-file /etc/virtuoso/virtuoso.env
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/pilot_preflight.py \
  --env-file /etc/virtuoso/virtuoso.env --expected-user virtuoso
curl --fail --silent --show-error http://127.0.0.1:8000/ >/dev/null

# Exit maintenance only after version, health/readiness, history and agent review.
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/pilot_maintenance.py exit \
  --reason "controlled release verified"
```

After operator evidence is reviewed, retry the calculator task as attempt 4. Attempts
1–3 remain immutable historical evidence.
