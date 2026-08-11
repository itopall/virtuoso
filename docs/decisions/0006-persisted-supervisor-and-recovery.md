# 0006: Persisted supervisor and recovery lifecycle

## Context

Virtuoso persisted task state but executed tasks from gateway-local background
callbacks. A gateway or orchestrator crash could leave a task `running` without
enough durable process ownership data to decide whether execution was still
alive. Blind restart would risk applying agent code changes twice.

## Decision

Add a single-owner local `TaskSupervisor` that polls the existing project-local
filesystem state. Each agent attempt receives an immutable run ID and an atomic
`.ai/tasks/<task-id>/runs/<run-id>.json` record containing task, attempt, agent,
owner PID, child PID, status, heartbeat, timestamps, exit code, and normalized
error type.

The supervisor is separate from `Orchestrator`: it decides when a durable task
may run or recover, while the orchestrator retains vendor-neutral adapter
attempts and fallback policy. Gateway submission only persists `queued` work.

## Why persisted filesystem

The `.ai` tree is already Virtuoso's local source of truth, works without a
service dependency, remains inspectable by humans/agents, and preserves v0/v1
project portability. Atomic writes, filesystem locks, and append-only audit are
sufficient for the current single-machine scope. A database or broker would add
failure modes without solving a current requirement.

## Why blocked is the default orphan policy

A dead owner does not prove that an agent made no source changes before dying.
Automatically launching the same task may duplicate edits. Therefore orphan
detection requires a dead/missing child PID, stale heartbeat, and no live
project-lock owner, then resolves to `blocked` by default. `retry` requires
explicit configuration and an available retry budget.

## Retry semantics

Orchestrator fallback remains an adapter choice inside one execution. Supervisor
retry is a later execution with new attempt/run records. Automatic retry is
limited to the centralized temporary error taxonomy, fixed delay, and
`max_retries`. Manual Retry is an explicit operator requeue for failed/blocked
tasks and never overwrites history.

## Cancel semantics

Cancel is durable and two-stage: `running -> cancel_requested -> cancelled`.
The process runner observes durable state, attempts terminate, then kill after a
grace period. Final task/run state is serialized with the task lock so success
and cancellation cannot silently overwrite one another. POSIX restart recovery
may terminate an orphan child by PID; unsupported Windows behavior remains
pending and visible.

## Resume semantics

Resume is not an OS checkpoint. It moves a blocked/cancelled task to `queued` so
the supervisor may create a new attempt. Existing attempt, run, and audit records
are retained. Failed tasks use Retry.

## Alternatives rejected

- Blindly re-executing every `running` task: unsafe duplicate source changes.
- Treating heartbeat age alone as orphan proof: false positives during a live,
  slow process.
- Moving fallback into the supervisor: mixes adapter selection with persisted
  task scheduling.
- Redis/Celery/Kafka/database/distributed workers: outside the local-first scope.
- OS-specific process supervisor framework: unnecessary dependency and
  portability cost for this reliability phase.

## Consequences

- Only one supervisor owns a projects root; project execution remains serialized.
- Crash state is observable and recoverable without rewriting legacy `.ai` data.
- New state/run fields are optional on read, so old v1 tasks remain compatible.
- Automatic retry is disabled by default and orphan recovery blocks by default.
- Active shutdown can wait for the current synchronous execution thread; a full
  persisted process manager remains future work.
