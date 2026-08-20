# Feature matrix

`Yes (explicit)` means an authenticated human action is required; it never means
automatic approval. “Policy-controlled” always intersects authorization and
domain state.

| Feature | Default | Human approval? | Agent authority? | Remote effect? | Policy-controlled? | Observable? | Replayable? |
|---|---|---:|---:|---:|---:|---:|---:|
| Task submission | Enabled | Operator action | No authority expansion | No | Routing bounds | Yes | Attempt evidence |
| Task execution | Supervisor enabled, one parallel | Approved plan where planned | Execute only | No | Yes | Yes | Yes |
| Requirements/routing | Deterministic | Amendment only | Advisory/eligible execution | No | Yes | Yes | Yes |
| Validation/snapshot | Validation profile | Snapshot precedes acceptance | Produce work only | No | Yes | Yes | Yes |
| Advisory review | Profile-dependent | No decision authority | Suggest only | Provider may be external | Yes | Yes | Yes |
| Human review | Required | Yes (explicit) | Denied | No | Cannot disable hard requirement | Yes | Yes |
| Task publish | Available when worktree stack configured | Yes (explicit) | Denied | No | Yes | Yes | Yes |
| Planning/DAG | Available when planner configured | Approve + activate | Propose only | No | Yes | Yes | Plan replay |
| Plan publish | Available when publish stack configured | Yes (explicit) | Denied | No | Yes | Yes | Plan replay |
| Artifacts/handoffs | Enabled | Accept + handoff | Draft only | No | Yes | Yes | Yes |
| Delegation | Explicit and bounded | Approve + continue | Propose only | No | Yes | Yes | Yes |
| Controlled replanning | Enabled by legacy-safe policy | Decide + activate | Propose only | No | Yes | Yes | Plan replay |
| Cleanup | Preserve-all default | Plan + execute | Denied | No | System retention | Yes | Summary only |
| Remote delivery | Off | Preflight + exact push | Denied | Dedicated branch push | System AND project | Yes | IDs/evidence |
| GitHub PR | Off | Explicit create | Denied | PR create/read | System AND project | Yes | IDs/evidence |
| Remote merge | Not implemented | Outside Virtuoso | Denied | Never | Hard invariant | Observation only | State evidence |
| Project policy | Legacy-safe when absent | Draft + activate | Explain/read only if authorized | No | System upper bounds | Yes | Fingerprint |
| Timeline/analytics | Enabled | Read authorization | Read if granted | No | Retention/export only | N/A | N/A |
| Replay export | Enabled unless narrowed | Export authorization | Hard denied | No | Yes | Audited | Evidence only |
| System health | Enabled, local-only | Read authorization | Read if granted | No network probe | No mutation | N/A | Support evidence |
| Support bundle | On-demand | Export authorization | Hard denied | No | Redaction invariant | Export event/state | Fingerprinted |
| Pilot preflight/readiness | On-demand, read-only | Read authorization | Read only if granted | No | System configuration only | Local evidence | Fingerprinted reports |
| Maintenance | Off | Explicit operator capability | Hard denied | No | No profile grants it | Immutable runtime event | Status evidence |
| Pilot backup/restore | Operator CLI only | Trusted OS operator + maintenance | Denied through application authority | No provider call | Quiescence narrows execution | Verification record | Restore drill evidence |
| Pilot soak | Quick fake mode | Operator invocation | No decision authority | Disabled by default | Existing policies remain authoritative | Machine report | Existing replay/support tests |
