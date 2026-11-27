# Controlled pilot boundary

Phase 24 prepares Virtuoso for a controlled pilot; it does not validate a real
pilot by itself. The supported contract is one Linux host, trusted operators,
controlled Git repositories, reliable local storage, bounded concurrency, and
external process/disk/backup-age monitoring. Ubuntu 22.04 and 24.04 LTS are the
recommended host families. The automated suite exercises Linux with Python
3.10; this is not a claim of certification for every distribution or Windows.

The initial pilot is local and offline: Web binds to loopback, remote delivery
and GitHub PR creation are off, concurrency is one, review is operator-owned,
retention preserves records, and no cleanup, publish, policy activation, backup,
restore, or maintenance transition happens automatically.

Start with a disposable repository. Follow [INSTALL.md](INSTALL.md),
[CONFIGURATION.md](CONFIGURATION.md), [AGENT_RUNTIME.md](AGENT_RUNTIME.md), and
[ACCEPTANCE_CHECKLIST.md](ACCEPTANCE_CHECKLIST.md).
Backup is not accepted until the restore drill in [BACKUP_RESTORE.md](BACKUP_RESTORE.md)
passes.
The optional skill bundle (ADR 0030, default off) is switched on only through
[SKILL_BUNDLE_ACTIVATION.md](SKILL_BUNDLE_ACTIVATION.md) (Codex-only).

Production-readiness status remains **PILOT READY**. Passing local fake smokes
can establish **READY FOR CONTROLLED PILOT**, never `PILOT VALIDATED`.
