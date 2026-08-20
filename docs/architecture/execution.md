# Execution boundary

Tasks move through the durable lifecycle in `TaskStore`. The supervisor claims
through project/task locks, freezes requirements, routing, accepted handoffs and
effective policy in an `ExecutionContextManifest`, creates or validates the
workspace, then delegates only process execution to an agent adapter.

For isolated worktrees the application renders the frozen context as a bounded,
redacted `ExecutionContextDelivery` and supplies it inline. Agents do not need or
receive canonical `.ai` paths, and no context copy is added to the product tree.

Running context is immutable. A retry creates a new run/attempt and may resolve
new policy; it does not edit the prior attempt. Output capture, time, retries,
parallel tasks, diff and context all have system or policy bounds. In worktree
mode the canonical repository is never an agent CWD.

Exit code zero is recorded as process success only. Mutation-required
capabilities also require a non-empty product diff before the task can become
successful; otherwise the durable outcome is `no_required_changes`. Read-only
requirements can explicitly complete with no repository mutation.

The supervisor can recover local lifecycle state and outbox delivery. It does
not approve plans, reviews, artifacts, delegation, publish or remote actions.
