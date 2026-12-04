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
   - Host-level agent configuration does not reach the box. The run home carries no global rules, hooks or plugins, and `/etc/claude-code` (Claude Code's managed settings, which outrank the run home's empty `settings.json`) is covered by an empty tmpfs like `/etc/virtuoso`. Host hooks that assume root-owned paths fail closed in the box, whose `/` is owned by the agent's user inside its user namespace (#173); the box's binds, not those hooks, are the boundary there. With `VIRTUOSO_AGENT_BOX=off` the managed settings and their hooks apply as on the host.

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

## Codex Inner Sandbox Inside the Box (`VIRTUOSO_CODEX_BOXED_NETWORK`)

When OpenAI Codex runs inside the bubblewrap box (`VIRTUOSO_AGENT_BOX=required`), Codex itself reaches its model API over the box's `slirp4netns` network, while its own inner `--sandbox workspace-write` sandbox still closes network access a second time for shell commands executed by the agent.

1. **Default Off (`VIRTUOSO_CODEX_BOXED_NETWORK=off`)**:
   - `VIRTUOSO_CODEX_BOXED_NETWORK` accepts `off` or `on` and defaults to `off`.
   - When `off` (or when `VIRTUOSO_AGENT_BOX=off`, or when `mutation_required=False`), Virtuoso passes the exact baseline Codex `argv` without any network override.
   - Only when all three conditions hold — `VIRTUOSO_AGENT_BOX=required` (box active), `mutation_required=True`, and `VIRTUOSO_CODEX_BOXED_NETWORK=on` — does `CodexAdapter` add `-c sandbox_workspace_write.network_access=true` (keeping `--sandbox workspace-write`).
   - `danger-full-access` (and `--dangerously-bypass-approvals-and-sandbox`) is never used on any path.

2. **Exfiltration Risk**:
   - Allowing outbound internet access to agent-executed commands opens a **data exfiltration channel**: any file readable inside the box (the task workspace, staged changes, or anything in the per-run home) can be transmitted over outbound HTTPS/DNS by a prompt-injected or misbehaving command.
   - Although `bwrap` and `slirp4netns` still block the host home, `/etc/virtuoso`, other projects, host loopback, and internal LAN addresses, outbound internet to agent commands remains an explicit risk. That is why `VIRTUOSO_CODEX_BOXED_NETWORK` stays `off` by default and requires deliberate operator opt-in.

3. **Limits of the `detect()` Probe**:
   - When `VIRTUOSO_AGENT_BOX=required` and `VIRTUOSO_CODEX_BOXED_NETWORK=on`, `CodexAdapter.detect()` runs a `--version` probe with `-c sandbox_workspace_write.network_access=true`.
   - This probe **only verifies that the Codex CLI parses the `argv`** (`--version` exits before execution). It is **not** proof that network access is actually opened for agent commands at runtime.

## Read-Only Runtime Binds for Boxed Validation and Plugins

1. **Validation Service Python (`@VIRTUOSO_SERVICE_PYTHON@`)**:
   - Canonical validation checks resolve `@VIRTUOSO_SERVICE_PYTHON@` by canonicalizing only `Path(sys.executable).parent` (without following the `bin/python` file symlink), preserving PEP 405 `pyvenv.cfg` and venv `site-packages` semantics inside the box.
   - When the active service Python prefix (`os.path.realpath(sys.prefix)`) lies outside `SYSTEM_PATHS` (for example a desktop user release venv under `~/.local/share/virtuoso/releases/<commit>/venv`), `CoordinationService` binds only that canonical `sys.prefix` directory read-only (`--ro-bind`) into the validation box.
   - This bind never grants write access, never exposes host `$HOME` or sibling `app/` directories, and is refused (fail-closed) if the prefix lies under `projects_root` or overlaps a writable path.

2. **Plugin Script Directory (`manifest.plugin_dir`)**:
   - When `ScriptRunner` executes a plugin through `BoxedProcessRunner`, it passes only that plugin's own `manifest.plugin_dir` as a per-call `extra_read_only` (`--ro-bind`) path.
   - Binding the individual plugin directory (rather than all `plugin_roots`) follows least privilege: sibling plugins, parent `app/` directories, and host `$HOME` remain unmounted, and `BoxSpec._mounts()` still refuses any overlap with protected paths, `projects_root`, or writable binds.
