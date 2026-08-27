# Production readiness checklist

The evidenced target is a controlled single-host pilot, not distributed or
internet-scale production. Mark every applicable item before enabling operators.

## Host

- [ ] Supported Linux host, stable clock, adequate disk/inodes and restricted OS account.
- [ ] `python3`, Git and configured provider CLIs are pinned/available.
- [ ] Projects root is readable/writable only by intended operators/services.

## Git

- [ ] Each canonical repository is healthy and has operator-approved identity/config.
- [ ] `canonical_repository_runtime_hygiene` passes; any warning is reviewed as user/project-authored dirtiness.
- [ ] Worktree/integration roots are contained under the configured projects root.
- [ ] Publish targets and remote allowlist contain only intended names.

## Agents and providers

- [ ] Agent/planner/reviewer/analyzer manifests pass strict startup validation.
- [ ] Process time/output/context limits are appropriate for host capacity.
- [ ] Provider credentials are supplied outside repositories and `.ai` records.
- [ ] Remote provider availability is tested explicitly; local health does not call network.

## Authorization

- [ ] Production authorization config replaces development authorization.
- [ ] Operator/service/viewer scopes follow least privilege.
- [ ] Agent hard-denial matrix and server-side gateway identity tests pass.

## Project policy

- [ ] Each governed project has an operator-selected profile or documented legacy default.
- [ ] Draft/diff/activation permissions are separated and policy history is backed up.
- [ ] System gates remain upper bounds; no safety-relaxing override is accepted.

## Storage and backups

- [ ] Canonical repositories, project-authored `.ai`, external `.virtuoso/projects/<project>` state and config are backed up.
- [ ] Restore procedure is tested in an isolated location.
- [ ] Filesystem supports required atomic create/replace and lock semantics.
- [ ] Append-only growth and disk alert thresholds are configured externally.

## Limits

- [ ] Active tasks and per-project concurrency remain within measured local envelope.
- [ ] DAG, diff, upload, artifact, delegation, output and replay limits are reviewed.
- [ ] Timeline/history scans are monitored; no production-scale claim relies on synthetic timings.

## Remote

- [ ] `VIRTUOSO_REMOTE_DELIVERY_ENABLED` and PR gate remain false unless explicitly approved.
- [ ] Dedicated branch, no-force, no-target-push and no-merge tests pass.
- [ ] Operators understand uncertainty inspection and no-repeat recovery.

## Monitoring

- [ ] Supervisor lease/heartbeat, disk, quarantine, unfinished journals and outbox are monitored.
- [ ] Health page and sanitized support export authorization are verified.
- [ ] Audit/outbox/replay retention meets local policy without automatic deletion.

## Recovery

- [ ] `docs/RECOVERY_RUNBOOK.md` is accessible to operators.
- [ ] Clean-install, strict-policy, crash-recovery, security and support-bundle smokes pass.
- [ ] A responsible operator and escalation path exist for ambiguous/quarantined evidence.
