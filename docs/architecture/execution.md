# Execution boundary

Tasks move through the durable lifecycle in `TaskStore`. The supervisor claims
through project/task locks, freezes requirements, routing, accepted handoffs and
effective policy in an `ExecutionContextManifest`, creates or validates the
workspace, then delegates only process execution to an agent adapter.

Running context is immutable. A retry creates a new run/attempt and may resolve
new policy; it does not edit the prior attempt. Output capture, time, retries,
parallel tasks, diff and context all have system or policy bounds. In worktree
mode the canonical repository is never an agent CWD.

The supervisor can recover local lifecycle state and outbox delivery. It does
not approve plans, reviews, artifacts, delegation, publish or remote actions.
