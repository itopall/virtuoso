# Pilot installation

## Host contract

- Linux host; Ubuntu 22.04 or 24.04 LTS is recommended.
- Python 3.10 or newer, Git, the matching Python venv package, and enough local disk/inodes.
- A dedicated non-root `virtuoso` service account.
- Local filesystem semantics; NFS, CIFS, SMB, and SSHFS are outside the pilot contract.
- Operator-owned project repositories, backup destination, process monitoring,
  disk/inode monitoring, and reviewed authorization/policy configuration.

On Ubuntu 22.04, install prerequisites and create the dedicated account before
running the installer:

```bash
sudo apt-get update
sudo apt-get install git python3 python3-venv
sudo adduser --system --group --home /var/lib/virtuoso --no-create-home virtuoso
```

If an explicit interpreter such as Python 3.10 is selected, its matching
`python3.10-venv` package must be installed. The installer probes a real
temporary venv before creating any installation state and prints the matching
package hint on failure. It does not create users, configure SSH, alter a
firewall, enable a service, or start it unless the corresponding explicit flag
is passed.

## Layout

| Path | Purpose | Ownership |
|---|---|---|
| `/opt/virtuoso/app` | immutable release tree | `root:root`, service-readable |
| `/opt/virtuoso/venv` | isolated dependencies; dirs 0750, files 0640/0750 by executable intent | `root:virtuoso`, service-readable, not writable |
| `/opt/virtuoso-agent-runtime` | externally provisioned agent binaries/runtimes | `root:root`, service-readable |
| `/etc/virtuoso` | privileged config directory, mode 0750 | `root:virtuoso` |
| `/etc/virtuoso/*` | runtime-readable config, mode 0640 | `root:virtuoso` |
| `/var/lib/virtuoso/projects/<project>` | canonical product repository and explicitly versioned project-authored `.ai` inputs | service user |
| `/var/lib/virtuoso/projects/.virtuoso/projects/<project>` | durable project task, audit, outbox, review, publish, policy and handoff state | `virtuoso:virtuoso`, non-world-writable |
| `/var/lib/virtuoso/projects/.virtuoso` | private mutable runtime state root | `virtuoso:virtuoso`, mode 0700 |
| `/var/lib/virtuoso/projects/.virtuoso/worktrees` | private task worktrees | `virtuoso:virtuoso`, mode 0700 |
| `/var/lib/virtuoso/projects/.virtuoso/integration` | private integration workspaces | `virtuoso:virtuoso`, mode 0700 |
| `/var/lib/virtuoso/projects/.virtuoso/pilot` | pilot release metadata shared with the privileged release lifecycle | `virtuoso:virtuoso`, mode 0750 |
| `/var/lib/virtuoso/projects/.virtuoso/pilot/deployment.json` | private deployment identity | `virtuoso:virtuoso`, regular file mode 0600 |
| `/var/lib/virtuoso/service-home` | private service CLI state, excluded from pilot backup | `virtuoso:virtuoso`, mode 0700 |
| systemd journal | stdout/stderr logs | host rotation policy |

Canonical `.ai` is project-authored input only. `CONTEXT.md`, `conventions.md`,
`routing.json`, `review-routing.json`, and `plan-validation.json` may be tracked
when deliberately maintained by the project. Virtuoso does not create mutable
task/audit/outbox state there. Durable service bookkeeping is under the matching
`.virtuoso/projects/<project>` root and is included in pilot backup/restore.
Ignoring `.ai` is not the state-isolation mechanism and new pilot projects do
not receive a blanket `.ai/` ignore rule.

## Install and validate

From a clean, known revision, first run the non-mutating prerequisite probe:

```bash
scripts/install_pilot.sh --check-prerequisites-only
sudo scripts/install_pilot.sh
sudoedit /etc/virtuoso/virtuoso.env
sudoedit /etc/virtuoso/authorization.pilot.json
sudo -u virtuoso /opt/virtuoso/venv/bin/python /opt/virtuoso/app/scripts/pilot_preflight.py --env-file /etc/virtuoso/virtuoso.env --expected-user virtuoso
sudo -u virtuoso /opt/virtuoso/venv/bin/python /opt/virtuoso/app/scripts/validate_pilot_config.py --env-file /etc/virtuoso/virtuoso.env
```

With `--install-systemd`, the installer also installs the fixed root-owned
`/usr/local/sbin/virtuoso-pilot` launcher and root-only
`/etc/virtuoso/release-trust.json` plus the matching mode-0400 archive under
`/var/lib/virtuoso/release-trust/`. The launcher accepts only the deployment
grammar, snapshots the exact static trusted archive into a root-only temporary
repository, and dispatches to the active release's `scripts/virtuoso_pilot.py`.
It never runs Git against the caller-writable source and does not accept an
executable, service name, source path, or configuration path. See
[RELEASES.md](RELEASES.md) for deploy planning, explicit configuration-migration
authorization, and recovery states.

The installer exports the exact Git revision into a prefix-adjacent staging
directory, builds and relocates the venv launchers, renders the canonical
contained paths, then atomically commits the prefix. Staging is removed on
failure. It never overwrites an existing prefix. Config files are copied only
when absent, while their secure `root:virtuoso`/0640 read contract is enforced.
The `.virtuoso` runtime tree and deployment identity are deliberately owned by
the service account; no project tree is recursively chowned.

The runtime root, worktrees, and integration workspaces are owner-private 0700.
The `pilot` directory remains 0750 because privileged release operations create
root-owned metadata below it and deliberately publish that metadata to the
service group as directory mode 0750 and file mode 0640. That separate read
contract does not apply to `deployment.json`, which remains service-owned 0600.

Before the atomic commit, venv permissions are normalized separately from the
application payload. Real directories become `root:virtuoso` 0750. Real files
become 0640, or 0750 when any original execute bit records executable intent.
The normalizer opens entries with no-follow semantics, never traverses or
chmods/chowns symlinks, and rejects unexpected sockets/devices/FIFOs. This keeps
`pyvenv.cfg`, site-packages, native helpers, and console entry points usable by
the service without changing `/usr/bin/python*` symlink targets.

The installed authorization file has the active name
`authorization.pilot.json`. It initially contains the example policy, so the
validator reports WARN until an operator customizes and reviews it. Merely
renaming the example does not make it production-ready: detection compares
canonical content to the installed template.

Agent executables are not copied from the invoking user's home. Provision them
using [AGENT_RUNTIME.md](AGENT_RUNTIME.md), or disable optional unavailable
agents in `/etc/virtuoso/agents.json`. At least the configured default agent
must remain enabled and pass its real version/runtime probes.

To install the unit explicitly, use `--install-systemd`. `--enable` and
`--start` are separate opt-ins. Inspect `systemctl status virtuoso` and
`journalctl -u virtuoso` after start.

## Failure, reinstall, upgrade, and uninstall boundary

- A venv/prerequisite failure happens before persistent paths are created.
- A later build failure removes only the uniquely generated staging directory.
- `INSTALLATION.json` identifies a completed prefix. The installer refuses an
  already-installed prefix and does not implement reinstall or upgrade.
- A prefix without `INSTALLATION.json`, or a deployment identity without a
  prefix, is treated as incomplete/ambiguous and refused. Inspect it first;
  preserve it by moving it to an operator-chosen quarantine path before retry.
- Secure pre-created config is preserved and not overwritten. Validate its
  contents after retry.
- There is no automatic uninstall. Before any operator removal, stop the unit,
  take and restore-verify a backup, preserve `/var/lib/virtuoso/projects` and
  `/etc/virtuoso`, and distinguish immutable app files from authoritative data.
- Future upgrades require an explicit release workflow; the clean installer
  must not be used to overwrite an installed prefix.
