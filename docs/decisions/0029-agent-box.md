# ADR 0029: Agent execution containment with bubblewrap box

Status: Accepted

## Context

Virtuoso invokes external AI agents (e.g., Claude Code, OpenAI Codex), validation checks, plugin scripts, and advisory tools. Without containment, an agent process runs with the full filesystem permissions and network access of the daemon host user. This exposes the host home, daemon internal state, credential files, and other projects to exfiltration or corruption by prompt injection or autonomous agent actions.

## Decision

Introduce an operating system isolation box powered by `bubblewrap` (`bwrap`) and `slirp4netns` user-mode networking.

1. **Scope**:
   - The containment applies to agent runs, task validation checks, plugin scripts, and advisory CLI invocations.
   - Filesystem isolation restricts the process view to only its dedicated workspace and its per-execution run home.
   - Network isolation ensures the process cannot access the host network namespace, host loopback, or internal LAN addresses. DNS is served through a dedicated slirp4netns resolver.
   - Git operations inside the box are confined to the task worktree: worktree index/stage operations are allowed, but refs, repository configuration, hooks, and commit objects cannot be written.

2. **Default Off**:
   - `VIRTUOSO_AGENT_BOX` defaults to `off` for backwards compatibility and ease of local evaluation.
   - Warning in host preflight and documentation:
     > `VIRTUOSO_AGENT_BOX=off → ajan dosya sistemi ve ağ izolasyonu yok`

3. **Required = Fail-Closed (No Fallback)**:
   - When configured as `VIRTUOSO_AGENT_BOX=required`, the agent box is mandatory.
   - If bubblewrap, unprivileged user namespaces, or slirp4netns networking are missing, misconfigured, or fail to attach, execution fails closed immediately.
   - There is NO fallback to unboxed execution. No agent process or command runs unboxed when `required` is set.

## Known Residual Risks

1. **slirp4netns `--enable-sandbox` absent**:
   `slirp4netns` is executed without `--enable-sandbox` on distributions where the flag or seccomp filter support is unavailable or causes startup failures in unprivileged containers. A vulnerability in slirp's packet parser could potentially compromise the user-mode helper process.

2. **Race condition between repository config check and git execution**:
   While Virtuoso enforces `GIT_CONFIG_NOSYSTEM=1` and `GIT_CONFIG_GLOBAL=/dev/null` and verifies worktree link integrity, a concurrent file replacement or symlink swap between the verification check and git execution could attempt to abuse local repository settings.

3. **bubblewrap 0.6.1 lacking `--disable-userns`**:
   Older bubblewrap versions (such as 0.6.1 found on Ubuntu 22.04 LTS) do not provide `--disable-userns` / `--disable-userns-regular`. Processes inside the container may attempt to create nested user namespaces unless restricted by host-level kernel sysctls (`kernel.unprivileged_userns_clone=0` or user namespace limits).
