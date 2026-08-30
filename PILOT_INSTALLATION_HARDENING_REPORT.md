# PILOT INSTALLATION HARDENING REPORT

## 1. Executive Summary

The controlled-pilot installation path was hardened from the first Ubuntu
22.04 deployment evidence without changing Virtuoso domain authority. A clean
install now probes real venv/ensurepip capability before persistent mutation,
builds the application in prefix-adjacent staging, refuses existing or
ambiguous installations, establishes explicit application/config/runtime
ownership, renders valid contained workspace paths, and distinguishes an
unchanged authorization template from a customized active policy.

Agent deployment is now config-driven rather than developer-session-driven.
Enabled agents support absolute executable paths, provisioning metadata, typed
runtime/version requirements, and real service-context probes. The packaged
systemd environment has deterministic `PATH` and `HOME` values with its existing
hardening intact. Remote delivery and GitHub PR creation remain disabled by
default. No authorization, policy, review, publish, supervisor, audit, recovery,
or human-approval boundary was relaxed.

Repository evidence supports a fresh controlled-pilot retry. It does not by
itself establish a second real-host installation or `PILOT VALIDATED` status.

## 2. Real Host Failures Reproduced / Understood

All reported failure mechanisms were traced to source:

- Ubuntu's missing matching `python3.x-venv` package caused `python -m venv` to
  fail after the old installer had already created `/opt`, `/etc`, and `/var`
  state.
- Config was installed root-only (0600), while ExecStart/ExecStartPre run as
  `virtuoso`.
- The example worktree and integration roots contradicted the existing Settings
  containment invariant.
- Deployment identity creation ran as root and implicitly created the runtime
  `.virtuoso` tree as root-owned.
- Example authorization detection treated the ordinary filename
  `authorization.json` as proof of template status.
- Agent lookup inherited a developer login `PATH`, and had no runtime-version
  contract for a JavaScript CLI backed by an old system Node.
- The systemd unit did not publish an explicit service-safe agent `PATH` or
  private service `HOME`.
- Prefix existence was treated as a single undifferentiated error and failure
  cleanup had no transaction marker/contract.

The original installed paths and running service were not inspected, changed,
stopped, or restarted during this work.

## 3. Root Cause Matrix

| Issue | Observed symptom | Root cause | Affected files | Fix | Tests | Remaining risk |
|---|---|---|---|---|---|---|
| 1. venv prerequisite | `ensurepip` unavailable, then retry refused | venv creation followed persistent directory creation | `scripts/install_pilot.sh` | exact temporary venv/pip probe before state; staged payload; actionable Ubuntu package hint | missing-venv/no-state test, shell syntax | Dependency download can still fail, but only staging is removed |
| 2. config permissions | service could not read `/etc/virtuoso/*` | root:root 0600 files | installer, install docs | config dir root:virtuoso 0750; runtime config root:virtuoso 0640 | ownership-intent/static installer tests | Requires operator-created `virtuoso` group |
| 3. invalid layout | Settings rejected worktree/integration roots | template placed them outside projects root | pilot env, renderer, docs | `.virtuoso/worktrees` and `.virtuoso/integration` under projects root | rendered Settings containment test | Custom layout is still fail-closed |
| 4. runtime ownership | `audit.lock` permission denied | root executed identity store creation | installer, layout helper | only exact mutable dirs are service-owned; identity installed 0600 as service owner | ownership contract and identity persistence tests | Existing legacy root-owned trees require operator inspection, not recursive automatic repair |
| 5. auth detection | customized `authorization.json` always warned | basename heuristic | `pilot_operations.py`, env, installer | canonical active name `authorization.pilot.json`; example filename plus canonical JSON-content comparison | unchanged-template WARN and customized-content PASS test | A substantive but unsafe policy is still rejected/limited by typed auth and hard invariants, not by “example” detection |
| 6. agent executables | developer preflight passed; service preflight failed | inherited developer PATH and no runtime dependency probe | agent registry, pilot preflight, pilot agent template | absolute executable support, provisioning mode, typed runtime requirements, real adapter/version probes | absolute executable, Node 22 pass/Node 12 deny, unavailable-agent diagnostics | Vendor binaries and auth remain operator-provisioned |
| 7. systemd contract | manual runtime paths needed | no deterministic agent environment | systemd unit, operations docs | explicit root-managed runtime PATH and private service HOME; hardening retained | systemd static contract test | Vendor-specific authentication must be tested under service identity |
| 8. recovery semantics | partial prefix blocked retry | no staging/completion distinction | installer, update/install docs | prefix-adjacent staging, `INSTALLATION.json`, explicit complete/incomplete refusal | complete/incomplete no-overwrite test | Upgrade/reinstall intentionally not implemented |

## 4. Installation Architecture After Changes

```text
source repository (exact Git revision)
          |
          v
installer: prerequisite probe + private staging
          |
          +--> immutable app        /opt/virtuoso/app       root:root
          +--> Python runtime       /opt/virtuoso/venv      root:virtuoso
          +--> privileged config    /etc/virtuoso           root:virtuoso
          +--> mutable runtime      projects/.virtuoso      virtuoso:virtuoso
          +--> agent runtime        /opt/virtuoso-agent-runtime root:root
          +--> systemd              virtuoso.service        User=virtuoso
```

The application payload is created outside the final prefix and committed with
a same-filesystem rename. Generated venv launcher paths are rewritten before
commit. External config and runtime roots are deliberately separate. Existing
recognized config is not overwritten; its access mode is normalized. Existing
application prefixes and orphaned deployment identities fail closed.

## 5. Filesystem Ownership Matrix

| Path | Owner | Group | Mode | Writable by service? | Purpose |
|---|---|---:|---:|---:|---|
| `/opt/virtuoso` | root | root | 0755 dirs | no | completed immutable installation |
| `/opt/virtuoso/app` | root | root | read/execute | no | exact source revision and BUILD identity |
| `/opt/virtuoso/venv` | root | virtuoso | dirs 0750; files 0640/0750 | no | service-readable Python runtime/dependencies; executable intent preserved |
| `/opt/virtuoso-agent-runtime` | root | root | 0755 dirs | no | external verified agent programs/runtimes |
| `/etc/virtuoso` | root | virtuoso | 0750 | no | privileged configuration boundary |
| `/etc/virtuoso/*.json` | root | virtuoso | 0640 | no | runtime-readable typed config |
| `/etc/virtuoso/virtuoso.env` | root | virtuoso | 0640 | no | active service environment |
| `/var/lib/virtuoso/projects` | virtuoso | virtuoso | 0750 | yes | canonical repositories/state root |
| `/var/lib/virtuoso/projects/.virtuoso` | virtuoso | virtuoso | 0700 | yes | private mutable runtime state root |
| `/var/lib/virtuoso/projects/.virtuoso/worktrees` | virtuoso | virtuoso | 0700 | yes | private task worktrees |
| `/var/lib/virtuoso/projects/.virtuoso/integration` | virtuoso | virtuoso | 0700 | yes | private integration workspaces |
| `/var/lib/virtuoso/projects/.virtuoso/pilot` | virtuoso | virtuoso | 0750 | yes | service-group-readable privileged release metadata boundary |
| `/var/lib/virtuoso/projects/.virtuoso/pilot/deployment.json` | virtuoso | virtuoso | 0600 | yes | deployment identity |
| `/var/lib/virtuoso/service-home` | virtuoso | virtuoso | 0700 | yes | private vendor CLI state; excluded from pilot backup |

The installer never recursively changes ownership of project repositories or a
broad `/var/lib` tree. It contains no 0777/world-writable path.

## 6. Agent Runtime Architecture

`agents.pilot.example.json` is the data boundary for Claude Code, Antigravity,
Codex, and later agents. Each enabled definition has an adapter, absolute
executable, `provisioning_mode`, routing capabilities/roles, and optional typed
runtime requirements. Preflight invokes the same adapter version probe used by
routing and reports resolved executable, bounded version text, provisioning
mode, runtime results, and reason. An enabled missing or unsupported agent is a
FAIL; disabled agents are not silently reported available.

The initial provisioning modes are external. A deployment-managed verified
artifact can use `managed`, but Phase 24 downloads or updates neither. The
installer contains no vendor-specific conditional chain. Codex's example entry
declares a Node >=16 prerequisite, so Ubuntu's Node 12 fails clearly. Future
standalone or runtime-backed agents use the same fields.

The following remain independent:

- executable availability: file resolution and agent version probe;
- runtime dependency: e.g. Node version probe;
- authentication: vendor-supported service-user state, never copied from a
  developer home;
- authorization: Virtuoso principal capabilities and hard denials;
- routing capability: task suitability metadata, which cannot grant authority.

## 7. systemd Security Review

The unit remains non-root and retains `NoNewPrivileges=true`,
`PrivateTmp=true`, `ProtectSystem=strict`, `ReadWritePaths=/var/lib/virtuoso`,
`UMask=0077`, bounded restart behavior, SIGTERM, and the existing stop timeout.
It adds only:

```text
PATH=/opt/virtuoso-agent-runtime/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/bin
HOME=/var/lib/virtuoso/service-home
```

The agent runtime needs read/execute access only, so no hardening exception was
added. No developer home, root service identity, broad safe.directory, or
world-writable permission was introduced.

## 8. Installer Failure / Recovery Semantics

- Clean install: requires absent prefix and deployment identity, performs venv
  probe, builds staging, establishes bounded external paths, then commits.
- Prerequisite/build failure: removes only uniquely generated temporary/staging
  paths; final prefix is absent.
- Completed install: `INSTALLATION.json` exists; installer refuses overwrite.
- Incomplete/unmanaged prefix: refused with inspection/quarantine guidance.
- Orphaned deployment identity: refused as ambiguous rather than guessed.
- Reinstall: not implemented; no automatic overwrite.
- Upgrade: not implemented; requires a future version/schema-aware workflow.
- Uninstall: no automated destructive path; backup and operator classification
  are prerequisites.

## 9. Tests Added / Modified

Thirteen focused tests cover canonical paths, Settings containment, safe
defaults, ownership/modes, privilege-root overlap, authorization example/active
distinction, absolute agent executables, runtime minimum versions,
service-safe agent templates, enabled-unavailable diagnostics, missing venv
zero-state behavior, complete/incomplete prefix refusal, systemd environment,
deployment identity persistence, staged venv relocation, and service-readable,
executable-intent-preserving, symlink-safe venv normalization. The venv
regression test creates a real venv and verifies metadata, site-packages,
console entry points, world-write removal, a package import, and unchanged
external Python target metadata.

Existing pilot fixtures were made independent of the operator's working-tree
authorization file and now exercise a real config-loadable adapter during
preflight.

## 10. Exact Commands Run

Baseline and verification commands included:

```text
git status --short
git branch --show-current
git log -1 --oneline
python3 -m unittest discover -s tests -v
VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot python3 -m unittest discover -s tests -v
VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot python3 scripts/run_invariant_tests.py
PYTHONPATH=/home/vest/virtuoso:/home/vest/virtuoso/tests VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot python3 -m unittest test_worktree_execution.WorktreeExecutionTests.test_max_parallel_tasks_is_bounded_across_five_tasks -v
VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot python3 -m unittest discover -s tests -p 'test_pilot*.py' -v
VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot python3 -m unittest discover -s tests -p 'test_agents.py' -v
VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot python3 -m unittest discover -s tests -p 'test_routing.py' -v
VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot python3 scripts/run_pilot_smokes.py
bash -n scripts/install_pilot.sh
python3 -m py_compile virtuoso/agents/registry.py virtuoso/pilot_operations.py virtuoso/pilot_installation.py scripts/render_pilot_install_config.py scripts/relocate_pilot_venv.py
python3 -m py_compile scripts/normalize_pilot_venv_permissions.py
VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot python3 -m unittest discover -s tests -p 'test_pilot_installation_hardening.py' -v
scripts/install_pilot.sh --prefix /tmp/virtuoso-prereq-probe-prefix --config-dir /tmp/virtuoso-prereq-probe-config --projects-root /tmp/virtuoso-prereq-probe-projects --agent-runtime-root /tmp/virtuoso-prereq-probe-agents --check-prerequisites-only
git diff --check
git status --short
```

The first unqualified baseline found 20 import errors because the pre-existing
working-tree `config/authorization.json` no longer contains `operator:local`.
The user's file was preserved. The pre-existing pre-pilot copy was used through
the explicit environment variable to prove the code baseline and final suite.
The first invariant run also observed one pre-existing concurrency timing flake
(`max_active` 1 rather than 2); its isolated rerun passed, and the final curated
run passed in full.

No command targeted `/opt/virtuoso`, `/etc/virtuoso`, or
`/var/lib/virtuoso`; no service command was run.

## 11. Full Test Results

- Full suite: **428 run, 427 passed, 1 skipped, 0 failures, 0 errors** in
  169.301 seconds. The single skip is the expected sandbox loopback-socket test.
- Curated invariant suite: **202/202 passed** in 98.317 seconds.
- Focused venv/installation-hardening suite: **13/13 passed**.
- Focused pilot/deployment suite: **33/33 passed**.
- Focused routing suite: **11/11 passed**.
- Pilot smokes: **10/10 passed**, offline, no real LLM, no network, no remote
  mutation.
- Shell syntax, Python compilation, and `git diff --check`: passed.
- Real installer prerequisite-only probe: PASS; all four requested final `/tmp`
  paths remained absent.

## 12. Remaining Limitations

- A real clean Ubuntu VM install/systemd start was not performed from this
  working tree because the known-running reference deployment was explicitly
  out of bounds. Repository tests cannot prove host package mirrors, vendor
  binaries, or local systemd policy.
- Operators must acquire and verify agent releases and configure vendor
  authentication under the service identity. No credentials are provisioned.
- The dependency file uses bounded ranges rather than a hashed offline
  wheelhouse lock; deployment reproducibility depends on a preserved tested
  wheelhouse/release environment.
- Clean install is implemented. Reinstall, in-place upgrade, schema downgrade,
  and automatic uninstall are deliberately absent.
- Custom systemd prefix/config paths are refused by the packaged unit rather
  than weakly templated.
- The unchanged active authorization template intentionally leaves config at
  WARN until an operator customizes and reviews it.

None of these limitations calls for weakening service ownership, systemd,
authorization, policy, or remote-disabled defaults.

## 13. Recommended Next Pilot Step

Use a disposable Ubuntu 22.04 VM with a dedicated `virtuoso` account. Install
the matching venv package, run `--check-prerequisites-only`, perform a clean
install without `--enable`/`--start`, customize the active authorization policy,
provision at least one verified agent under `/opt/virtuoso-agent-runtime`, run
validator and preflight as `virtuoso`, then explicitly install/start systemd and
repeat health/HTTP/single-task evidence. Keep remote and PR gates disabled.

## 14. Git Status

The worktree began with user-owned changes:

```text
 M config/authorization.json
?? config/authorization.json.pre-pilot
```

They were not edited, staged, or included in this change. All hardening files
are intended for one focused commit. After that commit these two user-owned
entries remain as the known dirty state.

## 15. Commit

Subject: `fix: make pilot venv service-readable`

The commit hash is reported in the final handoff. A Git commit cannot embed its
own final object hash without changing that hash. No push or pull request is
performed.

## Post-commit venv permission regression addendum

A disposable clean install after commit `3a27f36` proved that the original
payload normalization left the venv `root:root`: the install umask produced
0640 metadata/package files, and removing write bits did not grant the service
group read access. Python therefore failed at `pyvenv.cfg` before importing
site-packages.

The follow-up fix gives the venv its own `root:virtuoso` boundary. It derives
0640 versus 0750 from each regular file's pre-existing execute intent, makes
directories 0750, removes world access, and handles each entry through a
no-follow file descriptor. Symlinks are skipped completely. Regression evidence
uses a real temporary venv and proves readable `pyvenv.cfg`/pip packages,
executable console entry points, no world-writable real entries, a working
Python import, and unchanged external Python symlink target metadata.
