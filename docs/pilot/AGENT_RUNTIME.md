# Pilot agent runtime provisioning

Agent executable availability, runtime dependencies, vendor authentication,
Virtuoso authorization, and routing capability are separate contracts. Passing
one never implies another.

## Service-safe layout

The packaged pilot configuration uses:

```text
/opt/virtuoso-agent-runtime/
  bin/
    claude
    agy
    codex
  node/bin/node
```

This tree is `root:root`, directories are 0755, and executable files are 0755.
It is readable/executable but not writable by `virtuoso`. It is outside the
developer's home and outside mutable project data. The systemd unit gives it no
write exception; `ProtectSystem=strict` keeps it read-only.

The unit sets `HOME=/var/lib/virtuoso/service-home`, a mode-0700 directory owned
by `virtuoso`. Vendor-supported service authentication may store private CLI
state there. It is separate from agent binaries and excluded from pilot backup
by default.

The installer creates only the empty root and `bin` directory. It deliberately
does not download vendor programs, inspect `/home`, copy an NVM tree, copy CLI
configuration, or copy credentials. Acquire supported vendor artifacts through
the operator's approved release/package process and verify them before install.
For a standalone staged executable, the installation shape is:

```bash
sudo install -o root -g root -m 0755 /operator/staging/claude /opt/virtuoso-agent-runtime/bin/claude
sudo install -o root -g root -m 0755 /operator/staging/agy /opt/virtuoso-agent-runtime/bin/agy
```

Do not substitute paths below a developer account. `/operator/staging/...` is a
placeholder for a reviewed, non-home release staging location.

Codex is commonly a JavaScript package. Install a supported Node runtime (the
pilot template requires Node 16 or newer) at
`/opt/virtuoso-agent-runtime/node/bin/node`, install the reviewed Codex package
under the same root, and place a root-owned launcher named `codex` in `bin` that
execs those two absolute paths. The configuration-driven runtime probe catches
the Ubuntu 22.04 system Node 12 mismatch even if a wrapper happens to exist.

## Extensible configuration contract

Each enabled `agents.json` entry declares its adapter, executable, routing
capabilities and roles, `provisioning_mode`, and zero or more
`runtime_requirements`. A requirement supplies a name, executable, version argv,
and optional minimum version. There is no Claude/Codex/Antigravity branch in the
installer or preflight. A future CLI agent is added through an adapter and one
typed config entry; an externally provisioned standalone binary needs no
installer rewrite.

Absolute executable paths are recommended for pilot service configuration.
`external` means the operator/package system owns the executable. `managed`
means the deployment release process owns a verified artifact under the agent
runtime root; Phase 24 does not download or update either mode automatically.

Run the probes in the exact service identity and environment:

```bash
sudo -u virtuoso env PATH=/opt/virtuoso-agent-runtime/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/bin \
  /opt/virtuoso/venv/bin/python /opt/virtuoso/app/scripts/pilot_preflight.py \
  --env-file /etc/virtuoso/virtuoso.env --expected-user virtuoso --json
```

An enabled agent that is missing, returns a non-zero version probe, or fails a
runtime minimum makes preflight FAIL. Disable an optional agent explicitly in
`/etc/virtuoso/agents.json`; never fake availability.

## Authentication boundary

CLI authentication is vendor-specific and belongs to the `virtuoso` service
account or an external credential helper/agent. Follow the vendor's supported
non-interactive service-account procedure. Do not copy developer dotfiles,
tokens, SSH private keys, NVM state, or credential databases. Authentication is
not included in pilot backup by default and is not granted by the agent registry.
After authentication, Virtuoso authorization, project policy, hard invariants,
domain state, and explicit human action still apply.

## Antigravity mutation status

Status 2026-12-06 (#207, ADR 0035): the **desktop** policy
(`config/agents.json`, the `desktop` baseline's upper bound) enables
Antigravity. The live checks passed on the pinned 1.5.25: in headless
`--print` a command that needs approval is auto-denied (bounded, no hang), the
run-home allowlist of ADR 0035 is honoured (chaining denied, deny wins, no
absolute-path bypass), writes stay in the workspace, the timeout kills the
process group, and a read-only task answers in `accept-edits` under a
read-only box bind. Desktop capabilities: code and test writing,
documentation, `research.perform`, `architecture.analyze`, `review.suggest`;
never `shell.execute` (agy runs only the allowlisted commands). Claude Code
falls back to Antigravity; Codex is disabled there (no file login).

agy learns the run-home command rules only when one refuses a command, and in
headless `--print` that first refusal ends the run. The first live tasks
through the service (#207) failed that way: after a correct edit agy asked for
`rm -rf __pycache__ && python3 -m unittest … && git status --short`. The
adapter therefore appends the allowed commands and the one-command-per-call
rule to every agy prompt, including leaving generated files such as
`__pycache__` alone (Virtuoso already excludes bytecode from product changes).
The run-home rules remain the enforcement. An adapter's fixed environment never
carries a denied name (`PYTHON*`, `LD_*`, …): `8ebea5e` briefly set
`PYTHONDONTWRITEBYTECODE` for agy, the controlled process runner refused it
and every task's routing failed, so that release was rolled back.

The **pilot** policy (`config/agents.pilot.example.json`) is unchanged: the
decision below still applies to it and Antigravity stays disabled there.

Antigravity `agy` 1.1.12 can be installed, discovered, authenticated, sandboxed,
and bound to an exact task worktree while still being unsuitable for controlled
headless mutation. In print mode it may request a command such as `agy --help`
even when instructed to use only file editing. Its permission system then
correctly refuses the command because no bounded non-interactive command
approval contract is available.

The controlled pilot therefore keeps the Antigravity adapter and CLI contract
probes in the source tree but disables the agent in pilot routing and declares
no Antigravity task capabilities. This is a security policy decision, not an
installation or authentication failure. Explicit Antigravity mutation requests
fail during capability routing before a workspace or process is created.

`/etc/virtuoso/agents.json` remains operator-owned and is not silently replaced
by release activation. It must nevertheless remain within the active release's
immutable agent-policy upper bound. A stale file that enables Antigravity or
restores its mutation capabilities/fallback eligibility blocks release
validation, activation, and service registry initialization; host verification
reports the actual runtime path and semantic mismatch.

Claude Code and Codex remain the mutation-capable pilot agents. Claude's bounded
fallback chain uses Codex for configured quota or availability failures; it does
not fall back to Antigravity. Do not compensate with
`--dangerously-skip-permissions`, broad command allow rules, or reduced
sandboxing. Antigravity can be reconsidered when a future CLI supplies a tested,
bounded, non-interactive permission contract.
