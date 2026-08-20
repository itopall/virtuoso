# Observability and readiness boundary

Timeline, decision trace, analytics and replay are derived from authoritative
records and never feed routing or state machines. Replay is bounded evidence and
cannot execute. Project policy may disable export but not required redaction.

`SystemHealthReport` has only `healthy`, `degraded` and
`operator_attention`; it checks local path/store readability, quarantine,
unfinished journals, remote uncertainty, supervisor state, Git presence and
configuration-only provider status. It performs no provider network probe and
no repair.

`SupportBundle` is schema-versioned, bounded and fingerprinted. It contains a
sanitized configuration summary, health, versions, issue/journal summaries and
recent bounded runtime events. It excludes source, repository blobs, artifacts,
full `.ai` data and secrets; export requires `observability.export` and is hard
denied to agents.
