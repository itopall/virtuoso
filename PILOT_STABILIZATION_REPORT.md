# PILOT STABILIZATION REPORT

## 1. Executive Summary

The controlled-pilot path is stabilized in source revision
`fe1dcb288445fe33bec55d27433f6464309b73b6`. The change closes the latest
graceful-shutdown gap, defines explicit launcher/supervisor/agent process
ownership, adds a read-only whole-host verifier, removes the false Web-port
warning for an already-running service, and extends regression coverage through
an auto-routed calculator task that reaches validation and pending human review.

This is source and fake-fixture evidence. It does not claim that the new release
has been deployed or that a real-agent pilot has passed. Remote delivery and
GitHub PR creation remain disabled by default.

## 2. Real Host Failure Matrix

| # | Real-host failure | Stabilized contract and regression evidence |
|---|---|---|
| 1 | `python3-venv` missing left a partial install | Prerequisite is checked before installation state; staging is incomplete until atomic commit; install hardening tests cover failure cleanup. |
| 2 | Root-only configuration | Runtime configuration is intentionally `root:virtuoso` `0640`, with traversable non-public config directory coverage. |
| 3 | Worktree/integration roots escaped projects root | Canonical paths are beneath `PROJECTS_ROOT/.virtuoso`; the Settings containment invariant remains unchanged. |
| 4 | Runtime `.virtuoso` was root-owned | Mutable project runtime state is service-owned; immutable app and privileged config remain separate. Host verification checks service writeability without world write. |
| 5 | Active authorization looked like an example by filename | Active `authorization.pilot.json` and template content are distinguished by content/fingerprint, not a permanent filename warning. |
| 6 | Agents depended on a developer home | Agent definitions use explicit service-safe executable/runtime probes and deterministic systemd PATH. Credentials are not copied. |
| 7 | Service HOME hid agent authentication | Unit fixes `HOME=/var/lib/virtuoso/service-home`; the host verifier checks the unit contract but does not read credentials. |
| 8 | Venv was unreadable to `virtuoso` | Symlink-safe normalization preserves executable intent and supplies service-group read/traverse access. |
| 9 | Recursive chmod followed Python symlink | Permission normalizer does not follow symlinks; external target mode preservation is tested. |
| 10 | Launcher depended on current directory | Both direct children use the release-local application root as explicit `cwd`; no ambient `PYTHONPATH` is required. |
| 11 | Agent prompt referenced canonical `.ai` outside sandbox | Frozen bounded context is delivered inline; canonical `.ai` remains authoritative and inaccessible to the agent. |
| 12 | Exit 0 plus zero diff became task success | `code.modify` requires product-effect evidence; zero effect is typed `no_required_changes`/incomplete and cannot reach validation/review/publish. |
| 13 | Claude lacked noninteractive bounded write | Vendor-neutral workspace access grants mutation only to the exact attempt worktree; unsupported adapters fail typed before execution. |
| 14 | Claude variadic `--allowedTools` consumed prompt | Claude argv has an explicit `--` boundary; exact mutation/read-only tool lists and markdown prompt delivery are tested. |
| 15 | Clean installer could not update existing deployment | Clean install remains fail-closed; immutable release preparation is a separate explicit lifecycle. |
| 16 | Pre-marker legacy install could not be adopted | Explicit bounded pre-marker evidence is supported while corrupt/present markers still fail closed. |
| 17 | Release validation read `/home/vest` | Probe executes from target release app with target venv; source checkout can be unreadable during validation. |
| 18 | systemd stop timed out and SIGKILLed supervisor | Launcher now signals supervisor first; supervisor shutdown reaches the active ProcessRunner; tracked process group terminates and drains before Web shutdown. `KillMode=mixed` leaves SIGKILL as the final exceptional cgroup bound. |
| 19 | Preflight warned when running Web owned the port | Preflight correlates bind failure with active `virtuoso.service` and reports expected use as PASS; host verification separately checks HTTP. |
| 20 | Historical attempts must remain immutable | Release/host verification tests compare shared history and deployment evidence byte-for-byte; no retry or update rewrites earlier attempts. |

## 3. Graceful Shutdown Root Cause

`run_pilot_service.py` sent SIGTERM to its supervisor and Web children, but the
supervisor's stop event was not connected to the active agent `ProcessRunner`.
The supervisor worker therefore remained blocked in the vendor process, the
launcher exhausted its deadline and returned 4, and systemd eventually killed
the remaining cgroup.

The fix passes a shutdown callback from `TaskSupervisor` through
`CoordinationService` and `DurableRunTracker` into `ProcessControl`. Shutdown is
now an explicit typed execution outcome, not an incidental timeout.

## 4. Process Tree Model

```text
systemd (final cgroup safety boundary)
  `-- run_pilot_service.py (main process; owns two direct children)
      |-- python -m virtuoso.supervisor
      |    `-- one tracked POSIX process group per active agent/validation process
      `-- server.py
```

The launcher does not detach children. `ProcessRunner` starts each managed
external command in a new POSIX session so cancellation targets the exact process
group without broadening filesystem access. All descendants remain in the
systemd cgroup. `shell=False` is explicit.

## 5. Signal/Drain Lifecycle

1. systemd `KillMode=mixed` sends normal SIGTERM to the launcher only.
2. The launcher stops launching work and SIGTERMs its supervisor child.
3. The supervisor sets its stop event before any further claim.
4. An active `ProcessRunner` observes shutdown, SIGTERMs its tracked process
   group, waits `cancel_grace_seconds`, and only then uses SIGKILL for a process
   that ignores termination.
5. The run is finalized as `supervisor_shutdown`; durable evidence is retained.
6. The supervisor releases its lease and exits.
7. The launcher SIGTERMs and waits for the Web child, then exits 0.
8. `TimeoutStopSec=45` remains the exceptional final cgroup bound.

Configuration validation rejects a drain/cancel/launcher budget that cannot fit
inside the packaged 45-second systemd timeout. A failed bounded shutdown is not
silently reported as success and is not retried twice by the launcher.

## 6. Agent Invocation Contracts

- Claude mutation argv: noninteractive `--print`, `acceptEdits`, bounded
  `Read,Glob,Grep,Edit,Write,Bash`, explicit `--`, then one intact prompt.
- Claude read-only argv: `plan` with only `Read,Glob,Grep`.
- Codex mutation argv: `exec --cd <exact-worktree> --sandbox workspace-write
  --approve-for-me --ephemeral --ignore-user-config`; read-only selects
  `read-only` and omits approval.
- Antigravity mutation argv: print/sandbox mode `accept-edits`; read-only selects
  `plan`.

Exact markdown prompts are one argument for all three adapters. Execution cwd is
the exact worktree, HOME/PATH come from the service unit, no adapter path refers
to a developer home, and timeout/cancellation uses the common ProcessRunner.

## 7. Workspace Access Model

`WorkspaceAccessPolicy` remains vendor-neutral. Mutation-required capabilities
receive one read root and one write root, both equal to the resolved isolated
attempt worktree. Read-only tasks receive no write root. An adapter unable to
honor bounded noninteractive write is ineligible and returns
`workspace_write_unavailable`; it is never allowed to run and fake success.

Canonical project `.ai`, shared configuration, release directories, other
projects, and service credentials are not added to the access policy.

## 8. Execution Context Model

Canonical `.ai` remains the source of truth. Each attempt freezes a bounded,
redacted `ExecutionContextDelivery` and supplies it inline to the adapter. It
contains task description, project context, conventions, handoff, accepted
dependency/artifact evidence and rework feedback within existing byte limits.
Authorization data, secrets, audit history and unrelated tasks are excluded.
No derived context file can enter the product diff or snapshot.

## 9. Completion Evidence

Process success, workspace effect and effective task outcome remain distinct.
For `code.modify`, exit 0 plus zero product diff becomes
`process_success=true`, `workspace_effect=no_changes`,
`effective_outcome=incomplete`, `error_type=no_required_changes`. Validation is
not created, review is not created, snapshot acceptance is denied and publish
remains impossible. Read-only requirements may still complete with zero diff.

## 10. Release Lifecycle Audit

The existing lifecycle was re-executed in focused tests:

- `adopt-current`: strict marker-era and bounded pre-marker evidence; ambiguity
  rejected.
- `status`: read-only durable/pointer/service/backup view.
- `prepare`: exact revision, new immutable prefix, existing identity/config/state
  preserved, service-readable venv.
- `validate`: target venv and release-local probe, arbitrary cwd, no source-home
  dependency, no pointer/state mutation.
- `activate`: maintenance, stopped service, verified backup, validated exact
  release and atomic pointer required; previous release preserved.
- `reconcile`: exact journal intent and filesystem pointer only; no guessing.
- `rollback-plan`: explicit previous target and compatibility evidence; no project
  data rollback.

Remote gates remain false throughout the fixtures.

## 11. Host Verification Tool

`scripts/verify_pilot_host.py` produces human or JSON PASS/WARN/FAIL evidence.
It correlates current symlink containment, BUILD/deployment identity, durable
release pointer, unfinished release operations, maintenance, systemd state,
configuration, HOME/PATH/KillMode, agent executable versions, runtime ownership,
venv readability, launcher cwd/shell contract, backup verification, disabled
remote gates, local HTTP, stale supervisors and escaped descendant PIDs.

It is read-only except version/HTTP/process inspection. Authentication is not
inferred from executable availability and is intentionally a WARN requiring an
operator-safe vendor check. No credential value is read or emitted.

## 12. Security Review

The service remains non-root. No `chmod 777`, developer-home exposure,
credential copy, `shell=True`, broad projects-root sandbox, canonical `.ai`
agent access, remote enablement, auto-publish, auto-approval, history rewrite or
deployment-identity overwrite was introduced. `ProtectSystem=strict`,
`PrivateTmp=true`, `NoNewPrivileges=true`, deterministic HOME/PATH and
`ReadWritePaths=/var/lib/virtuoso` remain.

POSIX process-group termination changes process ownership, not authorization,
filesystem policy or human approval. The final systemd cgroup kill remains
available only after the bounded graceful path fails.

## 13. Tests Added

- ProcessRunner supervisor-shutdown/process-group termination.
- Supervisor active-agent drain with no live child afterward.
- Launcher direct-child ordering, arbitrary cwd, exit 0 and no orphan children.
- systemd `KillMode=mixed` and bounded shutdown configuration.
- Claude exact argv boundary; Codex/Antigravity exact markdown prompt delivery.
- Auto-routed calculator implementation with non-empty changed files, passing
  validation and pending human review.
- Running-service Web port preflight behavior.
- Read-only host verification with byte-identical project history, config,
  deployment identity and release pointer.
- Existing install, venv, symlink, release adoption/prepare/validate/activate,
  zero-effect and context-boundary tests retained.

## 14. Focused Test Results

Command:

```text
PYTHONPATH=tests VIRTUOSO_AUTHORIZATION_CONFIG=config/authorization.json.pre-pilot \
VIRTUOSO_WEB_PRINCIPAL=operator:local python3 -m unittest \
test_process test_supervisor test_agents test_worktree_execution \
test_pilot_deployment test_pilot_installation_hardening test_pilot_releases -q
```

Result: **115 tests passed**, 0 failures, 0 errors, in 18.038 seconds.

## 15. Full Test Results

Command:

```text
VIRTUOSO_AUTHORIZATION_CONFIG=config/authorization.json.pre-pilot \
VIRTUOSO_WEB_PRINCIPAL=operator:local \
python3 -m unittest discover -s tests -q
```

Result: **463 tests passed**, 0 failures, 0 errors, 1 environment skip
(loopback sockets unavailable in the test sandbox), in 182.430 seconds.

The pre-pilot policy was selected only as a test-process input so the user's
modified `config/authorization.json` remained untouched and unstaged.

## 16. Invariant Results

Command:

```text
VIRTUOSO_AUTHORIZATION_CONFIG=config/authorization.json.pre-pilot \
VIRTUOSO_WEB_PRINCIPAL=operator:local python3 scripts/run_invariant_tests.py
```

Result: **208 invariant tests passed**, 0 failures, 0 errors, in 112.413 seconds.
`bash -n`, `py_compile`, `git diff --check` and cached diff checks also passed.

## 17. Git Commits

- `fe1dcb288445fe33bec55d27433f6464309b73b6` — `fix: stabilize pilot runtime lifecycle`
- The evidence report is committed separately so it can name the exact tested
  source revision.

No push or pull request was performed.

## 18. Remaining Risks

1. The new revision has not yet been prepared, activated or exercised under the
   real Ubuntu systemd cgroup; source evidence alone cannot close that host test.
2. Real Claude/Codex/Antigravity authentication and current vendor CLI behavior
   remain operator-host checks. The verifier deliberately does not read or copy
   credentials.
3. The loopback HTTP smoke was skipped by this sandbox; the real-host procedure
   must prove HTTP 200.
4. A vendor that deliberately daemonizes into a separate process group can exceed
   ProcessRunner's normal group contract, although it cannot escape the service
   cgroup without additional privilege; systemd's final timeout remains the
   exceptional containment boundary.
5. Restricted `/proc` or systemd inspection policies may produce host-verifier
   WARN/FAIL diagnostics that require operator interpretation.

These are real-host verification items, not reasons to weaken safety.

## 19. Exact Operator Deployment Procedure

Use a trusted readable checkout whose HEAD is the tested revision. Do not use a
developer credential directory as service runtime input.

```bash
SOURCE_CHECKOUT=/path/to/verified/virtuoso
REVISION=fe1dcb288445fe33bec55d27433f6464309b73b6
ACTIVE_PYTHON=/opt/virtuoso-current/venv/bin/python

git -C "$SOURCE_CHECKOUT" rev-parse HEAD
git -C "$SOURCE_CHECKOUT" status --short

sudo -u virtuoso /bin/bash -c 'set -a; . /etc/virtuoso/virtuoso.env; set +a; exec /opt/virtuoso-current/venv/bin/python /opt/virtuoso-current/app/scripts/pilot_maintenance.py enter --reason "stabilization release"'

sudo systemctl stop virtuoso.service
systemctl is-active virtuoso.service

sudo "$ACTIVE_PYTHON" "$SOURCE_CHECKOUT/scripts/release_pilot.py" \
  --source "$SOURCE_CHECKOUT" --principal operator:pilot \
  prepare --revision "$REVISION"

sudo "$ACTIVE_PYTHON" "$SOURCE_CHECKOUT/scripts/release_pilot.py" \
  --source "$SOURCE_CHECKOUT" --principal operator:pilot \
  validate --release-id "release_$REVISION" --revision "$REVISION"

sudo "$ACTIVE_PYTHON" "$SOURCE_CHECKOUT/scripts/release_pilot.py" \
  --source "$SOURCE_CHECKOUT" --principal operator:pilot \
  activate --release-id "release_$REVISION" --revision "$REVISION"

sudo install -o root -g root -m 0644 \
  /opt/virtuoso-current/app/deploy/systemd/virtuoso.service \
  /etc/systemd/system/virtuoso.service
sudo systemctl daemon-reload
sudo systemctl start virtuoso.service

sudo -u virtuoso /bin/bash -c 'set -a; . /etc/virtuoso/virtuoso.env; set +a; exec /opt/virtuoso-current/venv/bin/python /opt/virtuoso-current/app/scripts/pilot_version.py'
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/validate_pilot_config.py \
  --env-file /etc/virtuoso/virtuoso.env \
  --repository-root /opt/virtuoso-current/app
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/pilot_preflight.py \
  --env-file /etc/virtuoso/virtuoso.env \
  --repository-root /opt/virtuoso-current/app --expected-user virtuoso
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/verify_pilot_host.py
curl --fail --silent --show-error http://127.0.0.1:8000/
```

Before admitting work, execute the real shutdown drill while maintenance still
blocks claims:

```bash
sudo systemctl stop virtuoso.service
systemctl show virtuoso.service --property=ActiveState,SubState,Result
pgrep -af 'virtuoso.supervisor|run_pilot_service.py|server.py'
sudo systemctl start virtuoso.service
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/verify_pilot_host.py
curl --fail --silent --show-error http://127.0.0.1:8000/

sudo -u virtuoso /bin/bash -c 'set -a; . /etc/virtuoso/virtuoso.env; set +a; exec /opt/virtuoso-current/venv/bin/python /opt/virtuoso-current/app/scripts/pilot_maintenance.py exit --reason "stabilization checks passed"'
```

Expected shutdown evidence is inactive/dead with successful result and no matching
processes. If any step fails, keep maintenance enabled, do not submit work, inspect
`release_pilot.py status`, journal and support evidence, and recover forward by
exact operation ID. There is no automatic rollback.

## 20. Exact Real Calculator Retest Procedure

After the update, shutdown drill, host verification and maintenance exit:

```bash
curl --fail --silent --show-error --request POST \
  --form selected_project=pilot-project \
  --form 'description=Create a small Python module named calculator.py with two functions: add(a, b) and subtract(a, b). Add unit tests for both functions. Do not modify unrelated files.' \
  --form agent=auto \
  --form required_capabilities=code.modify,test.write \
  http://127.0.0.1:8000/upload

curl --fail --silent --show-error \
  'http://127.0.0.1:8000/tasks?project=pilot-project'
```

Inspect the returned new task ID in Control Center. Required evidence is:

1. automatic routing selects an eligible authenticated coding agent;
2. the new attempt uses a distinct isolated worktree and inline frozen context;
3. workspace access evidence names only that exact worktree;
4. `calculator.py` and its unit-test file are non-empty product changes;
5. validation is `passed`;
6. review is `pending` and no snapshot is accepted/published automatically;
7. the operator performs the human review decision explicitly.

Do not retry or rewrite attempts 1–3. Submit/retry only through the existing
forward lifecycle so attempt 4 (or the next durable attempt number) remains new
historical evidence.
