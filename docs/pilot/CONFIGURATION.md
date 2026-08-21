# Pilot configuration

Copy `config/pilot.env.example` and edit paths. Do not store tokens, Git
credentials, SSH private keys, or Telegram credentials in a backup-eligible
JSON file. Configure remote credentials externally for the service user.

Required configuration covers agents, authorization, validation, retention,
analyzers, reviewers, and planners. `scripts/validate_pilot_config.py` loads the
typed schemas, scans current project-policy pointers, checks upper-bound gates,
and warns when an example authorization file is still selected. It never prints
secret environment values.

## Validation policy

`VIRTUOSO_VALIDATION_CONFIG` selects an operator-controlled JSON profile. Every
check command is an argv array, runs without a shell in the isolated task or
integration workspace, and has an explicit timeout. Agent output never becomes
a validation command. The source default is a bounded Python policy:

```json
{
  "profiles": {
    "default": {
      "allow_no_checks": false,
      "checks": [{
        "name": "python-unittest-discovery",
        "command": ["python", "-m", "unittest", "discover"],
        "timeout_seconds": 120,
        "required": true,
        "working_directory": "task_workspace",
        "env": {"PYTHONDONTWRITEBYTECODE": "1"}
      }]
    }
  }
}
```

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
