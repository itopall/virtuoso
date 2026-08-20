# Controlled pilot acceptance checklist

- [ ] Preflight PASS on the actual dedicated host.
- [ ] Config validator PASS; example authorization warning resolved.
- [ ] Full unit suite PASS.
- [ ] Curated invariant suite PASS without duplicate test IDs.
- [ ] Systemd service starts as the dedicated non-root user.
- [ ] Liveness responsive, readiness PASS, health acceptable.
- [ ] Single-task fake and disposable-repo pilot workflow PASS.
- [ ] Human-approved DAG workflow PASS.
- [ ] Controlled delegation/artifact/continuation workflow PASS.
- [ ] Maintenance prevents new claims and does not kill active work.
- [ ] Quiescent backup created with all required projects/config metadata.
- [ ] Backup exact-file/checksum/bundle verification PASS.
- [ ] Empty-target restore drill and record/Git reads PASS.
- [ ] Replay read/export PASS without executing work.
- [ ] Sanitized bounded support bundle PASS and fingerprint recorded.
- [ ] Synthetic recovery incident inspected and reconciled exactly.
- [ ] No critical or high issue remains open.
- [ ] Disk and inode monitoring configured.
- [ ] Backup destination capacity and verified-backup age monitored.
- [ ] Operators reviewed recovery and backup/restore runbooks.
- [ ] Initial remote delivery and PR gates remain disabled.
- [ ] If remote is later enabled, its separate checklist and backup evidence PASS.
- [ ] Real pilot workload and extended soak evidence reviewed before any production-status change.

Meeting this checklist permits an operator to mark the deployment ready for a
controlled pilot. `PILOT VALIDATED` requires real operator-run pilot and soak
evidence; repository tests alone cannot establish it.
