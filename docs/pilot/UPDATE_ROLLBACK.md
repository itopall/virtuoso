# Pilot update and application rollback

Application updates use the controlled lifecycle in [RELEASES.md](RELEASES.md).
The clean installer remains a clean-install tool and must not bypass an existing
deployment identity.

## Update sequence

For normal updates use the transaction planner and orchestrator documented in
[RELEASES.md](RELEASES.md):

```bash
sudo virtuoso-pilot --json deploy <full-40-character-revision> --plan
sudo virtuoso-pilot deploy <full-40-character-revision>
```

If the first command reports an auto-proposable agent-policy narrowing, review it
and repeat the deploy with `--approve-config-migration`. The detailed sequence
below describes the gates composed by that command and remains the manual recovery
reference, not the normal deployment UX.

1. Enter maintenance and wait for all work to settle.
2. Create and verify a backup; complete a restore drill when due.
3. Stop `virtuoso.service` and confirm it is inactive.
4. Prepare an exact full Git revision into a new immutable release directory.
5. Validate that release against shared configuration and authoritative state.
6. Activate the exact release ID and revision. Activation only switches the current
   pointer; it never starts the service.
7. Start explicitly, then verify version, configuration, preflight, liveness, health
   and readiness while maintenance remains enabled.
8. Exit maintenance only after operator review.

The first release containing external project state performs a locked,
copy-only adoption of known legacy `.ai` runtime paths when each project is
opened. It does not delete or restore canonical paths. Before leaving
maintenance, inspect each `.virtuoso/projects/<project>/legacy-adoption.json`,
compare the recorded hashes to the preserved legacy files, and run
`verify_pilot_host.py`. A conflict is a stop condition. Resolve it from verified
backup evidence; never overwrite either side or run a blanket `git clean`.

## Enable the bounded Python validation profile

Render to a new path from the verified source revision, inspect it, then install
it through a same-directory candidate so the final rename is atomic:

```bash
python3 scripts/render_pilot_validation_config.py \
  --current-pointer /opt/virtuoso-current \
  --output /tmp/virtuoso-validation-candidate.json
python3 -m json.tool /tmp/virtuoso-validation-candidate.json
sudo install -o root -g virtuoso -m 0640 \
  /tmp/virtuoso-validation-candidate.json \
  /etc/virtuoso/.validation.json.new
sudo cp --preserve=mode,ownership,timestamps \
  /etc/virtuoso/validation.json \
  /etc/virtuoso/validation.json.before-python-unittest
sudo mv -T /etc/virtuoso/.validation.json.new \
  /etc/virtuoso/validation.json
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/validate_pilot_config.py \
  --env-file /etc/virtuoso/virtuoso.env \
  --repository-root /opt/virtuoso-current/app
```

The active shape has one required `python-unittest-discovery` check with argv
`[/opt/virtuoso-current/venv/bin/python, -m, unittest, discover]`, a 120-second
timeout, `working_directory=task_workspace`, and bytecode/user-site suppression.
No shell string, agent-generated command, review approval, or publish action is
introduced.

## Rollback boundary

Rollback is explicit activation of the recorded previous release. First run
`rollback-plan` and prove reader/schema compatibility with current shared state.
Rollback does not restore project-authored `.ai`, external project state,
repositories, configuration, backup evidence,
attempts, or deployment identity. There is no automatic rollback or schema downgrade
guess. If compatibility is not proven, keep the service stopped and recover forward.

A failed update is never permission to delete journals, `.ai`, `.virtuoso`
project state, worktrees, or unknown records. Reconcile an interrupted
activation by its exact operation ID.
