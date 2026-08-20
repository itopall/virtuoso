# Pilot installation

## Host contract

- Linux host; Ubuntu 22.04 or 24.04 LTS is recommended.
- Python 3.10 or newer, Git, venv support, and enough local disk/inodes.
- A dedicated non-root `virtuoso` service account.
- Local filesystem semantics; NFS, CIFS, SMB, and SSHFS are outside the pilot contract.
- Operator-owned project repositories, backup destination, process monitoring,
  disk/inode monitoring, and reviewed authorization/policy configuration.

The installer does not create users, change ownership, configure SSH, alter a
firewall, enable a service, or start it unless the corresponding explicit flag
is passed. Create the account and directories using the host's normal
configuration-management process, granting ownership only for the application,
`/var/lib/virtuoso`, and any intentionally local logs.

## Layout

| Path | Purpose | Ownership |
|---|---|---|
| `/opt/virtuoso/app` | immutable release tree | root-managed, service-readable |
| `/opt/virtuoso/venv` | isolated dependencies | root-managed, service-readable |
| `/etc/virtuoso` | non-secret config; env permissions 0600 | root/service controlled |
| `/var/lib/virtuoso/projects` | canonical repos and authoritative project `.ai` | service user |
| `/var/lib/virtuoso/runtime` | worktrees/integration scratch | service user |
| systemd journal | stdout/stderr logs | host rotation policy |

Authoritative `.ai` metadata stays beside each project. Phase 24 does not move
the data model.

## Install and validate

From a clean, known revision:

```bash
sudo -u virtuoso python3 scripts/pilot_preflight.py --json --expected-user virtuoso
sudo scripts/install_pilot.sh
sudoedit /etc/virtuoso/virtuoso.env
sudoedit /etc/virtuoso/authorization.json
sudo -u virtuoso /opt/virtuoso/venv/bin/python /opt/virtuoso/app/scripts/validate_pilot_config.py --env-file /etc/virtuoso/virtuoso.env
```

The installer exports the exact Git revision, creates a venv, installs bounded
requirements, copies examples only when targets do not exist, and writes a
random deployment ID plus build identity. The current dependency metadata uses
bounded ranges, not a fully hashed wheel lock; preserve a tested wheelhouse or
release artifact for stronger byte-for-byte reproducibility.

To install the unit explicitly, use `--install-systemd`. `--enable` and
`--start` are separate opt-ins. Inspect `systemctl status virtuoso` and
`journalctl -u virtuoso` after start.
