# Architecture decision record index

All listed decisions are **Accepted** and implemented. Their original files are
immutable historical rationale; newer ADRs refine but do not silently rewrite
older decisions.

| ADR | Decision | One-line outcome | Related components |
|---|---|---|---|
| [0001](0001-incremental-package-and-ai-v1.md) | Incremental package and `.ai` v1 | Add typed package boundaries without rewriting legacy projects. | metadata, project/task stores |
| [0002](0002-filesystem-events-and-script-plugins.md) | Filesystem events and script plugins | Use local durable records and manifest-declared hooks. | events, audit, scripts |
| [0003](0003-agent-process-registry-and-fallback.md) | Agent process registry and fallback | Normalize bounded agent execution and deterministic fallback. | agents, process, orchestrator |
| [0004](0004-locking-vcs-gateways-and-audit.md) | Locking, VCS, gateways and audit | Serialize local mutations and keep gateways thin. | locks, VCS, web, Telegram |
| [0005](0005-standard-library-tests-and-example-plugin.md) | Standard-library tests | Keep core verification local and non-destructive. | tests, example plugin |
| [0006](0006-persisted-supervisor-and-recovery.md) | Persisted supervisor lifecycle | Persist attempts, heartbeats, cancellation and recovery. | supervisor, task/run stores |
| [0007](0007-independent-supervisor-lease-and-takeover.md) | Supervisor lease and takeover | Elect one local supervisor owner with stale takeover. | lease, supervisor runtime |
| [0008](0008-durable-event-outbox.md) | Durable event outbox | Separate authoritative transitions from retriable event delivery. | outbox, audit dispatcher |
| [0009](0009-git-worktree-isolation.md) | Git worktree isolation | Run tasks in validated isolated worktrees with bounded parallelism. | workspaces, Git worktrees |
| [0010](0010-review-validation-and-snapshot.md) | Review, validation and snapshot | Bind human review to fresh validation and an exact immutable snapshot. | validation, reviews, snapshots |
| [0011](0011-publish-merge-boundary.md) | Publish and merge boundary | Make canonical merge an explicit, authorized, recoverable action. | publish service, Git publish |
| [0012](0012-principal-capability-authorization.md) | Principal/capability authorization | Require server-resolved principals and project-scoped capabilities. | authorization, identity |
| [0013](0013-preserve-first-retention-cleanup.md) | Preserve-first cleanup | Plan and authorize narrowly scoped cleanup without automatic deletion. | retention, cleanup |
| [0014](0014-agent-capability-routing.md) | Agent capability routing | Select only capability-eligible agents deterministically. | agent registry, router |
| [0015](0015-task-requirement-resolution.md) | Task requirement resolution | Freeze typed requirements and project routing policy before execution. | requirements, routing |
| [0016](0016-advisory-requirement-analyzer.md) | Advisory requirement analyzer | Let AI propose bounded requirement changes without mutation authority. | analyzers, suggestions |
| [0017](0017-advisory-reviewer.md) | Advisory reviewer | Store snapshot-bound AI review suggestions while humans decide. | reviewers, advisory review |
| [0018](0018-advisory-planner-task-dag.md) | Planner and task DAG | Validate planner proposals and require human approval/activation. | planning, scheduler, plan store |
| [0019](0019-plan-level-integration-publish.md) | Plan integration and publish | Compose accepted DAG snapshots and publish explicitly. | plan publish, integration |
| [0020](0020-deterministic-reviewer-selection.md) | Reviewer selection | Route advisory review deterministically and exclude implementers. | reviewer router/policy |
| [0021](0021-controlled-replanning.md) | Controlled replanning | Version plans, preserve accepted provenance and block unsettled activation. | plan evolution, transitions |
| [0022](0022-typed-artifact-handoff.md) | Typed artifact handoff | Treat agent artifacts as bounded untrusted records until acceptance. | artifacts, handoffs |
| [0023](0023-controlled-delegation.md) | Controlled delegation | Require human-approved, budgeted, non-recursive support tasks. | delegation, continuation |
| [0024](0024-observability-replay-accounting.md) | Observability and replay | Derive read-only traces, bounded replay and usage accounting. | observability, replay |
| [0025](0025-remote-delivery-github-pr.md) | Remote delivery and GitHub PR | Separate no-force branch push, PR creation and remote observation. | remote service/providers |
| [0026](0026-project-policy-workflow-profiles.md) | Project policy and profiles | Add typed versioned project governance that only narrows authority. | project policy service/store |
| [0027](0027-controlled-pilot-deployment.md) | Controlled pilot deployment | Make install, health, backup/restore and soak explicit operator evidence. | pilot operations, deployment, backup/restore |
| [0028](0028-pilot-release-activation.md) | Pilot release activation | Activate immutable releases through an atomic pointer and exact recovery journal. | release manager, systemd, pilot operations |
| [0029](0029-agent-box.md) | Agent execution containment (agent-box) | Run agents and tools inside a bubblewrap box with fail-closed semantics and user-mode networking. | agent-box, sandbox, bubblewrap, slirp4netns |
| [0030](0030-read-only-skill-bundle.md) | Read-only skill bundle — **Accepted (conditional)** | Deliver selected, hash-pinned skills to boxed runs read-only, default off; Codex skill runs accepted, Claude skill runs refused until a tested CLI version passes a live check. | agent home, agent-box, Claude/Codex adapters, orchestrator fallback |
| [0031](0031-remote-delivery-prepush-enforcement.md) | Remote delivery pre-push enforcement | Apply the shared pre-push rules to the delivery push in process (remote default branch, main/master, push URL, fast-forward only); optional operator-verified hook directory, default off; repository hooks never run. | remote git provider, remote delivery service, git_command |
| [0032](0032-desktop-agent-policy-baseline.md) | Desktop agent policy baseline — **Accepted (operator exception)** | Desktop install keeps `desktop`; env file states it explicitly so preflight matches the service; `agent_policy_baseline` FAIL is expected on desktop. | pilot operations, desktop installer, configuration |
| [0033](0033-known-stale-event-delivery-quarantine.md) | Known stale quarantine record — **Accepted (operator exception)** | Keep the 2026-11-17 `event_delivery` lock-timeout issue (event delivered, lock gone); its `operator_attention` is expected until a resolve action exists. | runtime issues, health/readiness, pilot operations |
| [0034](0034-desktop-unix-socket-default.md) | Desktop control API on a Unix socket by default | New desktop installs serve the control API on a `SO_PEERCRED`-checked Unix socket; loopback TCP only with `--web`; existing TCP installs switch with `migrate-to-unix`, which restores on failure. | desktop installer, Web gateway, peer gate |
| [0035](0035-antigravity-command-allowlist.md) | Antigravity run-home command allowlist — **Accepted** (agents.json enabling pending) | Narrow `permissions.allow` (read-only inspection + validation commands) and git `deny` rules in every agy run home; agy always runs `accept-edits`, read-only via the read-only box bind; verified live in #207. | agent home, Antigravity adapter |
