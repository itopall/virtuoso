# Pilot operations

## Service and health

```bash
sudo systemctl enable virtuoso
sudo systemctl start virtuoso
systemctl status virtuoso
journalctl -u virtuoso --since today
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/pilot_healthcheck.py --mode readiness
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/verify_pilot_host.py
```

Liveness means the supervisor process reports a responsive local state.
Readiness means authoritative stores, policy pointers, projects root, Git,
supervisor, and critical journals are safe enough to accept new work. Health
indicates operator attention across the larger system. A remote provider warning
does not block local readiness when remote is disabled. Readiness fails for
unreadable stores, critical quarantine, unfinished authoritative operations,
invalid policy state, missing Git, unavailable projects root, offline configured
supervisor, or maintenance mode.

The systemd unit uses `KillMode=mixed`: normal SIGTERM is delivered to the
launcher, which stops the supervisor first and the Web child after the supervisor
drains. The supervisor stops claims and passes shutdown into its tracked agent
process runner; that runner terminates the exact POSIX process group, waits the
configured cancellation grace, and uses a final kill only for a child that ignores
termination. The 45-second service timeout remains a final cgroup safety bound,
not the routine shutdown path. Configuration validation rejects a drain/cancel
budget that cannot fit inside this bound. Do not shorten the timeout without a
shutdown drill.

`verify_pilot_host.py` is a read-only correlation check across the active release,
durable deployment identity, release journal, maintenance and backup evidence,
service state/cgroup, configuration, HOME/PATH, agent probes, state permissions,
venv readability, launcher contract, disabled remote gates, canonical repository
runtime hygiene and local HTTP status.
It performs no network authentication probe and reports agent authentication as an
operator warning rather than reading credentials.

The `canonical_repository_runtime_hygiene` result is `PASS` when canonical Git
status contains no known Virtuoso runtime path, `WARN` when only unrelated user
or project-authored changes exist, and `FAIL` when legacy task/outbox/log/handoff,
managed-policy, lock, or atomic-temp paths dirty canonical Git. The verifier
never resets, cleans, stashes, restores, moves, or deletes a repository path.

## Canonical repository and runtime-state boundaries

Normal task, execution-context, audit, validation, review, publish, remote and
cleanup records live at:

```text
<projects-root>/.virtuoso/projects/<project>/
```

Worktrees remain under `.virtuoso/worktrees` and integrations under
`.virtuoso/integration`. The canonical repository changes only through an
explicit product publish commit or a separate user action. Snapshot, review,
proposal and preflight do not write it. Publish preflight treats any existing
tracked or untracked canonical change—including a project-authored `.ai`
change—as user state and fails without resetting or stashing it.

On first access to a legacy project, known mutable `.ai` paths are copied under
a project lock into the external state root. `legacy-adoption.json` records file
SHA-256 values. Source paths remain untouched. Restart is idempotent; an existing
different destination fails closed as `legacy_state_conflict` instead of
choosing a winner. Operators must inspect and separately archive/reconcile old
canonical runtime paths after verifying the copy. Never remove `.ai` wholesale:
`CONTEXT.md`, `conventions.md`, and routing/validation inputs may be authored and
tracked.

## Product changes, validation, and review

Workspace accounting applies one orchestrator-owned product artifact filter even
when a project has no `.gitignore`. Paths below `__pycache__/` and files ending in
`.pyc` or `.pyo` are generated Python runtime artifacts. They remain available in
the preserved worktree for diagnosis, but they do not count as completion
evidence, changed files, diff lines, validation fingerprints, snapshots, review
diffs, integration staging, or publish content. A task that produces only these
files is `no_required_changes` when mutation was required.

Review displays the filtered product paths, insertion/deletion totals, validation
state, summary, and each check that actually ran. It also labels generated runtime
artifacts as excluded. A `pending` review is not approval, and validation never
accepts or publishes automatically.

Tracked text modifications and deletions use Git numstat. A new untracked regular
text file contributes its newline-based added-line count. Binary files and
symlinks contribute no invented line count. Untracked content inspection is
bounded to 1 MiB per file; larger text statistics are a bounded lower count and
review diffs remain subject to the configured byte limit. Parent containment is
checked before reading, symlink targets are never traversed for line accounting,
and a symlink escaping the workspace causes fingerprint validation to fail
closed.

The launcher gives both the supervisor and Web child an explicit working
directory equal to the configured installed application root. Package discovery
therefore does not depend on the operator's launch directory, systemd's
`WorkingDirectory`, or an ambient `PYTHONPATH`; `shell=False` remains mandatory.

The unit retains `NoNewPrivileges=true`, `PrivateTmp=true`, and
`ProtectSystem=strict`. Its deterministic `PATH` begins with
`/opt/virtuoso-agent-runtime/bin` and contains only host-wide system paths; it
does not inherit a developer login shell or home. The agent runtime is read-only
under `ProtectSystem=strict`; only `/var/lib/virtuoso` is writable. Do not add a
developer home to `ReadWritePaths`, do not use `safe.directory=*`, and do not
relax the unit merely to expose an agent installed for another account.
`HOME=/var/lib/virtuoso/service-home` is explicit and mode 0700 for supported
service-user CLI state. It is not part of the default Virtuoso backup scope.

## Maintenance

```bash
python3 scripts/pilot_maintenance.py enter --reason "quiescent backup"
python3 scripts/pilot_maintenance.py status
python3 scripts/pilot_maintenance.py exit --reason "backup and verification complete"
```

Maintenance requires `operations.maintenance` and a human operator. Agents are
hard-denied. It prevents new execution claims but does not kill running work;
therefore backup still verifies full quiescence. Reads, health, replay, and
support evidence remain available. The Web page requires a POST confirmation;
Telegram is read-only.

## Monitoring and logging

Virtuoso logs to stdout/stderr for systemd journal collection. Configure host
journal retention externally. Monitor systemd active state, readiness exit code,
disk bytes, free inodes, verified-backup age, and backup destination capacity.
Virtuoso does not deploy Prometheus or remediate alerts.

Logs and support evidence should use IDs (task, goal, run, trace, operation)
where available. They must not persist full prompts, artifacts, tokens,
credentials, or unbounded provider stderr.

The Pilot Operations Web page is minimal and local-only initially. It displays
readiness, health, maintenance, backup/restore evidence, and warnings; it has no
restore button. Never expose the unauthenticated Web gateway to the public
internet.
