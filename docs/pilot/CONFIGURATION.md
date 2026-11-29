# Pilot configuration

Copy `config/pilot.env.example` and edit paths. Do not store tokens, Git
credentials, SSH private keys, or Telegram credentials in a backup-eligible
JSON file. Configure remote credentials externally for the service user.

Required configuration covers agents, authorization, validation, retention,
analyzers, reviewers, and planners. `scripts/validate_pilot_config.py` loads the
typed schemas, scans current project-policy pointers, checks upper-bound gates,
and warns when an example authorization file is still selected. It never prints
secret environment values.

## Configuration ownership and agent security baseline

Files under `/etc/virtuoso` are shared, privileged, operator-owned runtime
configuration. Clean installation creates missing files from release templates;
installation retry and application release activation do not overwrite existing
files. Authorization, validation, retention, analyzer, reviewer, and planner
changes therefore remain explicit operator operations with their existing typed
validation and authorization boundaries.

Agent policy has an additional release compatibility contract because it grants
execution and mutation eligibility. The immutable
`config/agents.pilot.example.json` shipped in each release is a security upper
bound, while `VIRTUOSO_AGENT_CONFIG` remains the operator-owned active policy.
The active policy may disable agents, remove capabilities or fallback behavior,
choose another release-permitted enabled default, use a different absolute
runtime root with the same executable identities, or strengthen runtime minimum
versions. It may not enable a release-disabled agent, add capabilities or
fallback triggers, change an adapter/provisioning contract, remove a required
runtime probe, or substitute a different executable identity.

This is a semantic comparison rather than file equality: display names,
timeouts, priorities, roles, and installation-specific absolute runtime roots
can legitimately differ. Unknown operator extensions are accepted only while
inert (disabled, with no capabilities or fallback). A parsing or compatibility
error is fatal. Release validation and activation check the target release's
own baseline; systemd pre-start validation and service registry construction
repeat the check so a post-validation `/etc` change cannot silently broaden
routing.

## Validation policy

`VIRTUOSO_VALIDATION_CONFIG` selects an operator-controlled JSON profile. Every
check command is an argv array, runs with `shell=False` in the isolated task or
integration workspace, and has an explicit timeout. Agent output never becomes
a validation command. `config/validation.pilot.example.json` is the installable
pilot template. Its placeholder is rendered to the stable current-release
Python path, never a developer-home or login-shell Python:

```json
{
  "profiles": {
    "default": {
      "allow_no_checks": false,
      "checks": [{
        "name": "python-unittest-discovery",
        "command": [
          "/opt/virtuoso-current/venv/bin/python",
          "-m", "unittest", "discover"
        ],
        "timeout_seconds": 120,
        "required": true,
        "working_directory": "task_workspace",
        "env": {
          "PYTHONDONTWRITEBYTECODE": "1",
          "PYTHONNOUSERSITE": "1",
          "PYTHONPATH": ""
        }
      }]
    }
  }
}
```

The command starts in the task worktree, performs standard-library unittest
discovery, needs no network or package download, clears inherited `PYTHONPATH`,
and grants no additional filesystem access beyond the service sandbox. It does
not approve a review or publish. Repository tests themselves remain
operator-admitted code and must fit the pilot's existing process and service
boundaries; the profile is not a new kernel sandbox.

For tasks whose resolved required capabilities include `test.write` or
`test.fix`, Virtuoso derives bounded test-generation guidance from the active
validation profile and freezes it into the agent execution context. The unittest
discovery profile therefore directs agents to write discoverable standard-library
`unittest` tests and not assume undeclared pytest dependencies. Tasks without a
required test capability do not receive this test-specific context section.

Render a new, schema-checked candidate without changing the active file:

```bash
python3 scripts/render_pilot_validation_config.py \
  --current-pointer /opt/virtuoso-current \
  --output /tmp/virtuoso-validation-candidate.json
```

The renderer refuses to overwrite an existing path. The installer uses the same
renderer for a clean install, but never overwrites an existing active
`/etc/virtuoso/validation.json`; updates require the explicit operator procedure
in [UPDATE_ROLLBACK.md](UPDATE_ROLLBACK.md).

Replace that command with checks appropriate to the repositories admitted to a
pilot. A mutation-required task with zero configured checks records
`not_configured`; it does not record `passed`, cannot be snapshotted or accepted,
and cannot reach publish. Read-only work records `not_required`. Setting
`allow_no_checks` to `true` is an explicit operator policy exception and should
be rare. `verify_pilot_host.py` warns, without changing configuration, when the
active profile has neither executable checks nor that explicit exception.

The four evidence meanings are distinct: `not_required` means policy did not
require an external check; `not_configured` means evidence was required but no
check could run; `passed` means configured checks ran without required failure;
and `failed`/`error` means a required check failed or could not complete.

The canonical active authorization path is
`/etc/virtuoso/authorization.pilot.json`; the checked-in
`authorization.pilot.example.json` is only a template. The validator uses both
the explicit `.example.` filename convention and canonical JSON content. A
customized active file can therefore pass under its canonical installed name,
while an unchanged renamed template remains a warning.

Worktree and integration roots must remain contained by the projects root:

```text
VIRTUOSO_PROJECTS_ROOT=/var/lib/virtuoso/projects
VIRTUOSO_WORKTREE_ROOT=/var/lib/virtuoso/projects/.virtuoso/worktrees
VIRTUOSO_INTEGRATION_ROOT=/var/lib/virtuoso/projects/.virtuoso/integration
```

Do not weaken the `Settings` containment check or point either mutable root at
`/var/lib/virtuoso/runtime`.

Initial safe values are:

```text
VIRTUOSO_MAX_PARALLEL_TASKS=1
VIRTUOSO_ALLOW_EXTERNAL_WEB=false
VIRTUOSO_REMOTE_DELIVERY_ENABLED=false
VIRTUOSO_GITHUB_PR_ENABLED=false
VIRTUOSO_REVIEW_MODE=operator
VIRTUOSO_MAX_RETRIES=0
```

No configuration value authorizes a principal or approves an action. Effective
permission remains system hard invariant AND authorization AND project policy
AND domain state AND explicit human action.

`config/authorization.pilot.example.json` uses explicit operator and agent
principals scoped to `pilot-project`; it has no wildcard administrator. Change
the IDs and project scopes before use. New projects remain legacy-safe until a
human explicitly drafts, reviews, and activates a policy. `standard` is the
recommended pilot profile, but no script auto-selects or activates it.

Remote flags may be configured only after the local pilot is stable. Before
enabling them verify a recent restore-tested backup, healthy readiness, exact
remote and target allowlists, a dedicated branch, external credential helper or
SSH agent, known host keys, project policy, and `gh` provider status if PRs are
needed. Never set `safe.directory=*`; correct ownership instead.

Every delivery push passes the pre-push policy of ADR 0031. Nothing needs to be
configured for it. The remote's default branch (read from the remote), `main`,
`master` and any names in `VIRTUOSO_REMOTE_PROTECTED_BRANCHES` (comma-separated)
are never push destinations, and neither is the delivery's pull request base. The
remote must have exactly one push URL, equal to its fetch URL (no `pushurl` or
`pushInsteadOf`). Only creations and fast-forwards are pushed. A refusal is
recorded as the delivery's failure reason (for example
`remote_branch_protected` or `remote_push_url_mismatch`).

To also run the shared pre-push dispatcher on delivery pushes, install it outside
every repository and outside the agent box: a directory holding exactly
`pre-push` and `git-guard/pre_push_guard.py`. Its files and directories must be
owned by the service user or root, not writable by group or others, with no
symlinks and no hard links. Every directory above it must be owned by root or the
service user. A parent may be group-writable only for the user's own private
group, and world-writable only with the sticky bit (for example `/tmp`, but not a
plain shared directory). The shared guard reads the local
`refs/remotes/<remote>/HEAD`; set it with `git remote set-head <remote> -a`.
Then set:

```sh
VIRTUOSO_PREPUSH_HOOKS=required
VIRTUOSO_PREPUSH_HOOKS_DIR=/absolute/path/to/that/directory
VIRTUOSO_PREPUSH_HOOKS_SHA256=pre-push=<sha256>,git-guard/pre_push_guard.py=<sha256>
```

The directory is verified on every push. A missing setting or file, an extra
file, a SHA-256 mismatch or an unsafe permission, here or in a parent directory,
refuses the push (`prepush_hook*_…`); a refusal by the hook itself is
`prepush_hook_refused`. Git never runs that directory directly. For each push,
Virtuoso copies the verified bytes into a new private temporary directory (under
`VIRTUOSO_PREPUSH_STAGE_ROOT`, default the system temporary directory), runs the
hook from there and removes the copy afterwards. Later edits to the operator's
directory therefore do not reach a push already in progress.

This protects against other local users and accidental changes, not against
code that runs as the service user itself. Repository hooks never run, in either
mode. If a remote's fetch or push URL changes while a push runs, the delivery is
reported as `remote_url_changed_during_push`. Set `VIRTUOSO_PREPUSH_HOOKS=off`
(the default) to return to the in-process policy alone.
