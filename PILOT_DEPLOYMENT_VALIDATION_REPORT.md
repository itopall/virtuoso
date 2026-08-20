# PILOT DEPLOYMENT VALIDATION REPORT

## 1. Executive Summary

Phase 24 adds an operator-controlled Linux installation, health gate,
maintenance window, transparent backup/restore drill, and bounded offline pilot
smoke/soak boundary. It adds no planner, agent, reviewer, policy, provider, or
autonomous product behavior.

## 2. Pilot Readiness Status

Repository evidence supports **READY FOR CONTROLLED PILOT**. It does not support
`PILOT VALIDATED`: no real dedicated host, real operator workload, monitored
backup destination, or extended operator-run soak was available in this phase.

## 3. Pilot Scope

One Linux host, trusted operators, controlled Git repositories, reliable local
filesystem, bounded concurrency, reviewed authorization/project policy,
external disk/process monitoring, backups, and optional later remote delivery.

## 4. Supported Host Contract

Linux and Python 3.10+ are enforced by preflight. Ubuntu 22.04/24.04 LTS is
recommended. Windows, weak network filesystems, distributed workers, HA, and
multi-tenant operation are not claimed.

## 5. Installation Layout

`/opt/virtuoso` holds app/venv, `/etc/virtuoso` holds reviewed non-secret
configuration, `/var/lib/virtuoso` holds project/runtime state, and journald
collects process output. Project `.ai` remains beside the canonical repository.

## 6. Installation Workflow

`scripts/install_pilot.sh` exports an exact Git revision, builds an isolated
venv, installs repository requirements, installs examples only when absent, and
does not install/enable/start systemd without explicit flags.

## 7. Version/Build Identity

Typed `DeploymentIdentity` records random deployment ID, application version,
Git revision, architecture version 24, and install timestamp. `pilot_version.py`
reports installed state or an explicit uninstalled source-tree identity.

## 8. Production Configuration

`config/pilot.env.example` separates required, recommended, optional, and
disabled-by-default remote fields. No secret value is included.

## 9. Safe Defaults

Loopback Web, parallelism one, operator review, remote off, PR off, retries zero,
preserve-first retention, and no automatic publish/delegation/review/cleanup are
the initial contract.

## 10. Authorization Configuration

The pilot example contains explicit operator/agent principals and project scope,
not a wildcard administrator. `operations.maintenance` is human-only and is in
the agent hard-deny set.

## 11. Project Policy Setup

Project creation preserves legacy-safe behavior. `standard` is documented as
the recommended profile, but no script drafts or activates it automatically.

## 12. Host Preflight

`pilot_preflight.py` emits JSON or human PASS/WARN/FAIL checks for platform,
Python, Git, paths, permissions, disk/inodes, best-effort filesystem type,
configuration/policy, executables, service user, remote gates, and optional port
availability. It performs no remote network diagnostic.

## 13. Config Validation

`validate_pilot_config.py` strictly loads agent, authorization, validation,
retention, analyzer, reviewer, planner and policy records, reports safe-default
drift, and warns when example authorization remains selected without echoing
environment values.

## 14. System Service

`deploy/systemd/virtuoso.service` runs the supervisor and loopback Web launcher
as `virtuoso`, validates configuration before start, logs to journald, and uses
bounded restart limits.

## 15. Systemd Hardening

The unit uses non-root User/Group, `NoNewPrivileges`, `PrivateTmp`, strict system
protection, `/var/lib/virtuoso` write scope, and umask 0077. It deliberately does
not enable home restrictions that could silently break operator-managed Git/SSH.

## 16. Graceful Shutdown

The launcher forwards SIGTERM to child processes and waits through the existing
supervisor drain period. It contains no direct force-kill call. Existing
supervisor tests prove bounded drain, timeout visibility, lease safety, and no
new claims while draining.

## 17. Liveness

Liveness means the local supervisor reports active, standby, or draining. It
does not imply readiness or healthy backup evidence.

## 18. Readiness

Readiness fails for unavailable storage, unreadable/corrupt records, quarantine,
unfinished authoritative operations, missing Git, offline configured
supervisor, failed preflight/config/smoke, or maintenance. Remote provider
absence is not a local readiness failure when remote is off.

## 19. Health

Phase 23 `SystemHealthReport` remains the operator-attention view. Phase 24 does
not turn health warnings into automatic repair.

## 20. Maintenance Mode

Typed maintenance state plus immutable runtime event requires explicit operator
capability. It blocks new task execution claims without killing active work and
leaves read/health/export paths available. Backup additionally requires the
service/supervisor stopped, closing the supported-pilot write race.

## 21. Backup Architecture

The backup is a transparent directory finalized from a visibly incomplete
temporary directory. Each selected repository gets an all-refs Git bundle and
separate symlink-safe `.ai` copy.

## 22. Backup Data Classification

Authoritative: all Git refs/objects, `.ai`, selected reviewed config.
Reconstructable: clean worktrees/integration checkouts. Ephemeral: locks/temp.
Dirty recorded workspaces and dirty canonical source block backup.

## 23. Backup Manifest

Strict `BackupManifest` schema v1 records ID/time, build/deployment, projects,
repository strategy, `.ai` counts/bytes, config metadata, exact checksums,
warnings, and canonical SHA-256 fingerprint. Unknown top-level data fails closed.

## 24. Backup Consistency

Maintenance, stopped service, no active tasks/publish/integration/remote work,
no unfinished/ambiguous journal, readable records, and clean Git/workspaces are
mandatory. Trusted operators must run no other mutation embedder during copying.

## 25. Backup Integrity

Every file is SHA-256 checked and every bundle is verified from a temporary bare
repository. Checksums are integrity evidence, not authenticity or signing.

## 26. Backup Verification

Verification is read-only against the backup, checks the exact file set, rejects
symlinks/path escape, and creates a typed `BackupVerificationRecord` only on
success.

## 27. Restore Architecture

Restore is a separate command and inspection-first workflow. It never restores
over a live root, calls a provider, or automatically resumes backed-up work.

## 28. Restore Path Safety

Only an empty, non-symlink destination is accepted. Absolute or `..` manifest
paths, symlink components, unexpected files, and checksum mismatch fail closed.

## 29. Restore Verification

Restore repeats backup verification, clones bundles, runs `git fsck --full`,
copies `.ai`, compares authoritative checksums, scans typed task/workspace/plan/
policy data, and reads a bounded audit prefix without replay execution.

## 30. Restore Drill

The offline clean-pilot smoke creates, verifies, tampers negatively, restores to
an empty root, and proves Git plus `.ai` readability. Real-host restore evidence
is still required for pilot validation.

## 31. Backup/Restore Runbook

`docs/pilot/BACKUP_RESTORE.md` defines maintenance → settle → stop → backup →
verify → empty restore → inspect → start → health → exit maintenance → readiness.

## 32. Update Procedure

Update requires maintenance, verified backup, support evidence, stop, exact
release install, config/schema check, start, health, exit maintenance, readiness,
and quick smoke.

## 33. Application Rollback

Rollback changes application/config versions only. It never resets project Git
and is allowed only when older readers support every newer-written schema; no
automatic downgrade exists.

## 34. Pilot Workflow — Single Task

The clean smoke reuses the existing fake-agent worktree, validation, immutable
snapshot, advisory/human review, and explicit local-publish path. No remote call
is made.

## 35. Pilot Workflow — DAG

The DAG smoke exercises human-approved A+B→C, dependency composition, review
gates, completion, and no automatic publish.

## 36. Pilot Workflow — Delegation

The delegation smoke exercises proposal → human approval → support task → typed
artifact → human acceptance/handoff → explicit parent continuation.

## 37. Remote Disabled-First Policy

Initial remote and GitHub PR system flags are false. Presence of provider config
or credentials does not enable delivery.

## 38. Remote Enablement Checklist

Runbooks require known remote/target allowlists, dedicated branch, external
credentials/host keys, project policy, human capabilities, healthy readiness,
recent restore-tested backup, and optional `gh` provider verification.

## 39. Quick Soak

The final quick profile repeated five offline fake evidence groups: 10/10 tests
passed in 4.687 seconds. It reported failures, reconciliation, disk bytes,
durations, no-cleanup/no-network flags, and content fingerprint
`sha256:0fd8b926d899bf423446b124c2078610dccf27bb0a6571d222c61b1ee72c1c22`.

## 40. Extended Soak

The operator-invoked extended command defaults to 100 iterations and permits
bounded pause, task count, DAG/delegation cadence, and failure-injection cadence.
It is not required in CI and was not run as real-host evidence here.

## 41. Failure Injection

Fake recovery tests cover agent failure, durable outbox/journal interruption,
provider-disabled/unavailable behavior, record corruption, and exact forward
reconciliation without damaging a real repository.

## 42. Disk/History Growth

Quick soak reports project bytes before/after and never cleans. The initial fake
run observed zero persistent project-tree growth because test roots are
temporary; this does not predict real pilot retention growth.

## 43. Incident Drill

Recovery smoke injects unfinished journal/outbox cases, inspects issues, and
reconciles exact identities without duplicate side effects. Runtime-event
corruption now exposes a stable structured issue reference without editing the
source JSONL.

## 44. Support Bundle

Recovery smoke exports the existing bounded, redacted, fingerprinted Phase 23
support bundle. The soak result notes that fake evidence is not a retained
host-specific support artifact unless the operator writes the result explicitly.

## 45. Pilot Readiness Report

Typed `PilotReadinessReport` uses `not_ready`, `ready_with_warnings`, or `ready`,
never a magic score. It combines health, preflight, config, backup/restore,
smoke evidence, and explicit warnings.

## 46. Monitoring Contract

Virtuoso supplies local evidence. External monitoring owns systemd state,
readiness execution, free disk/inodes, verified-backup age, and destination
capacity. No monitoring stack was deployed.

## 47. Operator Runbooks

Eight focused documents cover scope, install, configuration, operations,
backup/restore, update/rollback, soak, and acceptance. ADR 0027 records the
boundary and rejected automatic/destructive alternatives.

## 48. Tests Added

Twenty focused Phase 24 tests cover preflight, configuration, maintenance auth
and admission, backup quiescence/dirty state/checksums, restore/path safety,
readiness, runtime corruption references, systemd shutdown contract, invariant
runner deduplication, and escaped Web evidence.

## 49. Full Test Results

Baseline before changes: 395 tests, 1 environment skip, 0 failures. Final:
415 tests in 164.945 seconds, 1 loopback-socket environment skip, 0 failures.
No pre-existing failure was bypassed.

## 50. Invariant Test Results

Baseline: 196/196. The curated runner now filters imported test classes, retains
their inherited subclass coverage, adds Phase 24 tests, and guarantees unique
test IDs. Final: 202/202 in 101.794 seconds, 0 failures.

## 51. Clean Pilot Smoke

PASS in the offline selected suite: preflight, single-task review flow,
backup/verify/empty-target restore. The complete five-group runner passed 10/10
tests in 4.690 seconds with no skips, network, LLM, or remote mutation.

## 52. DAG Pilot Smoke

PASS: human-approved A+B→C with no automatic publish.

## 53. Delegation Pilot Smoke

PASS: proposal, explicit approval, artifact/handoff, continuation.

## 54. Recovery Smoke

PASS: exact delegation/outbox reconciliation and sanitized support export.

## 55. Remote-Disabled Smoke

PASS: system gate prevents proposal/mutation and no provider/network is used.

## 56. Git Commits

Logical commits are grouped as pilot preflight/service, backup/restore,
smoke/tests, and deployment/runbook documentation. Exact hashes appear in Git
history; no force operation is used.

## 57. Findings — Critical

None in repository/fake evidence.

## 58. Findings — High

None in repository/fake evidence.

## 59. Findings — Medium

- Real dedicated-host installation, monitored backup destination, service stop/
  start drill, and extended workload soak remain operator evidence gaps.
- Dependency ranges are bounded but not fully hash-locked; preserve a tested
  release artifact/wheelhouse for stronger reproducibility.

## 60. Findings — Low

- Filesystem type detection is best-effort and cannot prove all storage semantics.
- `systemd-analyze` in the sandbox reports expected missing installed paths and
  system-bus restrictions; actual-host unit verification remains required.
- Backup integrity is unsigned; trusted storage/operators are assumed.

## 61. Fixed During Pilot Preparation

Added strict pilot types, preflight/config validators, build identity,
human-only maintenance, stopped-service/quiescent backups, checksum/bundle
verification, empty-target restore scans, readiness/UI/Telegram visibility,
stable runtime-event corruption references, and duplicate-free invariant
selection.

## 62. Remaining Risks

Single-host/process/filesystem dependence, manual quiescence, preserve-first
growth, operator-controlled credential/host-key setup, no signed backups, no
automatic backup scheduler, and no evidence yet from real LLM/provider/remote
pilot operation.

## 63. Pilot Exit Criteria

Actual-host PASS, real disposable-repository workflows, no critical/high issue,
successful monitored restore drill, acceptable extended soak/disk growth, no
unexplained journal ambiguity, current backup-age monitoring, reviewed runbooks,
and a separate remote pilot if remote will be used.

## 64. Deliberately Not Implemented

No new domain feature, autonomy, database, distributed worker, container
orchestrator, HA, monitoring stack, auto-update, auto-backup deletion,
auto-restore, secret generator/backup, signing, policy auto-activation, remote
auto-enablement, or optional-principal untrusted lifecycle interface.

## 65. NEXT_FIXES

- Validate the installed systemd unit and SIGTERM drain on the actual pilot host.
- Capture backup-age policy/alert evidence from external monitoring.
- Add an explicit release/wheel lock procedure if installation reproducibility
  must be byte-for-byte rather than revision-and-bounded-dependency based.

## 66. NEXT_ARCHITECTURE

Retain the deferred pure-domain package separation. Consider a global read-only
maintenance admission interface for future embedders only if new trusted
mutation entry points are introduced; do not broaden current authority.

## 67. NEXT_FEATURES

After real pilot measurements only: consider a derived observability index or
signed backup manifests if demonstrated operational need justifies them. Do not
add distributed infrastructure or automatic remediation from this report.

## FINAL VERDICT

READY FOR CONTROLLED PILOT
