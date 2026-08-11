# 0004: Project locks, scoped VCS snapshots, thin gateways, and audit JSONL

One project writer is allowed at a time through an atomic lock file containing
owner, PID, timestamp, and token. A lock is recovered only after its age limit
and a dead owner check. Task locks remain available for future finer-grained
parallelism.

VCS is an adapter. The Git implementation commits only explicit coordination
paths with `git commit --only`, preserving unrelated staged user work. Automatic
agent code commits are deliberately disabled until a workspace policy exists.

Web and Telegram are thin transport adapters over `CoordinationService`. Web
binds to loopback by default and external bind requires explicit configuration.
Audit remains append-only JSONL with a normalized v1 record and a v0 reader;
legacy records are never rewritten.
