# Recovery boundary

Recovery is forward-only and evidence driven. Atomic store writes cover single
records. Outbox identity covers audit delivery. Filesystem operation journals
cover delegation materialization, parent continuation, remote push intent, PR
create intent and policy activation. Publish and plan transitions use exact
stored identities and Git/state inspection.

Ambiguous or corrupt records are quarantined for operator inspection. Read-only
health, issue, journal, timeline, replay and support views do not repair state.
Only existing explicitly authorized reconcile/retry actions may advance a known
operation; source history is not edited.
