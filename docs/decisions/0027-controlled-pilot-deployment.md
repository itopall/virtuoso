# ADR 0027: Controlled pilot deployment

Status: Accepted

## Context

Phase 23 found Virtuoso pilot-ready under single-host, trusted-operator,
reliable-local-filesystem, bounded-concurrency assumptions. Installation scripts
alone cannot prove health or recoverability, and a copied backup is not evidence
that restoration works.

## Decision

Adopt an operator-run Linux pilot boundary with typed PASS/WARN/FAIL preflight,
strict configuration validation, explicit deployment identity, a conservative
systemd unit, separate liveness/readiness/health, human-controlled maintenance,
transparent quiescent backups, empty-target restore drills, and bounded offline
smoke/soak evidence.

## Pilot scope and host assumptions

One Linux host, Python 3.10+, Git, dedicated non-root service user, controlled
repositories, reliable local filesystem, external disk/process/backup-age
monitoring, reviewed authorization and policy, and concurrency one initially.
Ubuntu 22.04/24.04 LTS is recommended; Windows, weak network filesystems, and
multi-host operation are not claimed.

## Install layout and safe defaults

Application and venv live under `/opt/virtuoso`, non-secret configuration under
`/etc/virtuoso`, and projects/runtime under `/var/lib/virtuoso`. Project-authored
`.ai` inputs remain beside the repository; mutable coordination state is under
the projects-root `.virtuoso/projects/<project>` boundary. Installation does not start or
enable the service without explicit flags. Web is loopback-only, remote and PR
gates are false, parallelism is one, human review remains authoritative, and no
cleanup/publish/delegation/policy action becomes automatic.

## System service and maintenance

Systemd runs as `virtuoso`, uses SIGTERM, bounded drain time, conservative restart
limits, `NoNewPrivileges`, `PrivateTmp`, strict system protection with only the
state tree writable, and journald output. Maintenance requires a dedicated
human capability, stops new claims/releases through the existing admission
boundary, permits reads, and never kills running work.

## Backup consistency and restore strategy

Backup requires maintenance, a stopped supervisor/service, and proven quiescence:
no active task/publish/
integration/policy/remote mutation, no ambiguous journal, and no dirty recorded
workspace or canonical source. All Git refs are bundled; external per-project
state is copied without symlink traversal; selected non-secret JSON config is copied; temporary output
is marked incomplete until atomically finalized. Every file and the manifest are
SHA-256 fingerprinted. Restore repeats verification and only targets a new empty,
non-symlink root, then runs Git and typed-record checks. It never resumes work or
overwrites live state.

## Health, readiness, and soak

Liveness is process response. Readiness gates accepting new work. Health reports
operator attention. Local readiness ignores provider absence when remote is off.
Quick and extended soak profiles use deterministic fakes by default, exercise
existing human gates/recovery, measure bounded operational evidence, never clean
history, and make no network call.

## Remote disabled-first and no remediation

Remote configuration is not enablement. Initial delivery and PR flags stay off;
later enablement requires a separate checklist and explicit human actions.
Virtuoso reports failures and evidence but never auto-repairs, auto-updates,
auto-backs-up, auto-deletes, or auto-restores.

## Pilot exit criteria

Actual-host preflight/readiness, real disposable-repository workflows, verified
backup plus restore drill, acceptable extended soak/disk growth, no critical/high
findings, no unexplained journal ambiguity, monitored backup age/capacity, and
operator-reviewed runbooks are required before considering controlled production.

## Rejected alternatives

- Containers, orchestration, distributed workers, databases, and HA: outside the pilot scope.
- Live in-place restore: destructive and ambiguous.
- Copying active `.ai` or dirty worktrees: inconsistent.
- Automatic user/service creation, start, backup deletion, or remediation: hidden authority.
- Backup signing/encrypted credential capture: valuable but not required for this bounded phase.
- Automatic standard-profile activation: profile selection is an explicit human governance act.

## Consequences

Operators receive repeatable deployment and recovery evidence with deliberately
strict stop conditions. Backups consume space and require downtime/quiescence;
clean worktrees are reconstructed rather than copied. The result can be ready
for a controlled pilot, but is not validated production evidence until a real
operator-run soak and restore drill are completed.
