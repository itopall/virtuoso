# Skill bundle: Codex-only activation, preflight and rollback

ADR 0030 is **Accepted (conditional)**: Codex skill runs may be switched on by
an operator; Claude skill runs stay refused by code
(`ClaudeAdapter.skill_enforcement_verified = False`). This runbook turns the
bundle on for Codex only. Nothing in Virtuoso performs these steps by itself,
and each one is an operator decision. Every command below is read-only unless
marked **(changes state)**.

## What "Codex-only" means

- `VIRTUOSO_AGENT_SKILL_BUNDLE=required` is a host-wide switch; the
  restriction to Codex comes from the code, not from the configuration.
- A task whose capability has a route (for example `code.debug`) and that is
  given to Claude Code (the default agent) is refused **before Claude
  starts** (`error_type=skill_agent_unverified`, reason
  `enforcement_unverified`). The shipped `config/agents.json` lets Claude Code
  fall back to Codex on that error type, so the task runs on Codex with its
  routed skills.
- A task with no matching route runs on Claude Code exactly as before, with
  zero skills (`skill_bundle.status=none_selected`).
- A broken bundle (`skill_bundle_unavailable`) or a skill policy violation
  (`skill_policy_violation`) never falls back; the task fails.
- **Route only capabilities Codex supports** (`config/agents.json`:
  `code.generate`, `code.modify`, `code.refactor`, `code.debug`,
  `test.write`, `test.fix`, `documentation.write`, `review.suggest`,
  `shell.execute`). A route on a Claude-only capability (for example
  `architecture.analyze` in `config/skills.example.json`) makes those tasks
  fail closed: Claude is refused and Codex cannot take the task.

## Prerequisites

1. A release that contains PR #95 is deployed through the normal release
   procedure ([UPDATE_ROLLBACK.md](UPDATE_ROLLBACK.md)). Deploying it changes
   nothing while the bundle is `off`.
2. `VIRTUOSO_AGENT_BOX=required` and run homes (`VIRTUOSO_AGENT_RUN_HOMES`)
   are already in use; bubblewrap supports `--ro-bind-fd` (≥ 0.5).
3. The projects root is **not** under `/tmp`: Codex cannot run commands with
   its home there, and such skill runs are refused (`runtime_unsupported`).
4. `codex --version` prints a `codex-cli X.Y.Z` line and `codex exec --help`
   lists `--json` (live-verified: 0.172.0).
5. A backup was taken ([BACKUP_RESTORE.md](BACKUP_RESTORE.md)).

## 1. Build the bundle (changes state: writes into the store)

```bash
STORE="$VIRTUOSO_PROJECTS_ROOT/.virtuoso/skill-bundles"
python3 scripts/build_skill_bundle.py --store "$STORE" \
  --skill diagnosing-bugs=/path/to/reviewed/diagnosing-bugs \
  --source diagnosing-bugs=commit:<pinned commit>
```

Use reviewed, pinned skill sources only. The builder refuses
`allowed-tools`/`hooks` frontmatter, inline shell and denied skills, and
prints the bundle id (64 hex characters).

## 2. Write the skill configuration (changes state)

Do **not** copy `config/skills.example.json` as it is: it also routes
`architecture.analyze`, which Codex does not support. In Codex-only mode a
route may name only a capability Codex supports (list above). Never route
`architecture.analyze` or `research.perform`: Claude refuses the skill run
and Codex cannot take the task, so every such task fails. Nothing checks
this for you (no preflight rule); review the routes against
`config/agents.json` before activation.

Write the configuration outside the repository, owned by the service user,
mode `0600`, in a directory others cannot write, for example
`~/.config/virtuoso/skills.json`. A Codex-only example:

```json
{
  "schema_version": 1,
  "active_bundle": "<bundle id from step 1>",
  "allow": ["diagnosing-bugs"],
  "routes": [{"capability": "code.debug", "primary": "diagnosing-bugs", "helper": null}]
}
```

## 3. Activate through the journal (changes state: config + journal)

```bash
python3 scripts/skill_bundle_admin.py activate \
  --config ~/.config/virtuoso/skills.json --store "$STORE" \
  --bundle <bundle id> --label codex-only-initial
python3 scripts/skill_bundle_admin.py status --config ~/.config/virtuoso/skills.json --store "$STORE"
python3 scripts/skill_bundle_admin.py journal --store "$STORE"
```

Activation verifies the bundle and rewrites the configuration atomically;
the running service is not affected until it restarts. A label is one short
lowercase word (`[a-z0-9][a-z0-9_-]{0,39}`, no spaces); any other label is
refused with `config_invalid`.

## 4. Preflight before the switch

Prepare a copy of the service environment with the two new settings and run
the host preflight against it; do not edit the live file yet.

```bash
cp ~/.config/virtuoso/virtuoso.env /tmp/virtuoso.env.skills
printf 'VIRTUOSO_AGENT_SKILL_BUNDLE=required\nVIRTUOSO_AGENT_SKILL_CONFIG=%s\n' \
  "$HOME/.config/virtuoso/skills.json" >> /tmp/virtuoso.env.skills
python3 scripts/pilot_preflight.py --env-file /tmp/virtuoso.env.skills --json
```

Required result: the `skill_bundle` check is **PASS** (not WARN, not FAIL);
`box_required`, `config`, `store`, `bundle` and `allow_in_bundle` are all OK and there
is no `codex_runtime_tmp` warning. A FAIL means the service would refuse to
start: stop here. Remove the temporary copy afterwards.

## 5. Switch on (changes state: service environment + restart)

Add the same two lines to `~/.config/virtuoso/virtuoso.env`, then restart the
service in a maintenance window (operator step):

```bash
python3 scripts/pilot_maintenance.py enter --reason "skill bundle codex-only"
systemctl --user restart virtuoso
python3 scripts/pilot_maintenance.py exit
```

The service refuses to start if the required bundle fails its preflight.

## 6. Verify

1. A read-only `code.debug` task on a test project:
   - attempt 1: Claude Code, `error_type=skill_agent_unverified`,
     `box_evidence.skill_bundle.reason=enforcement_unverified`, no process;
   - attempt 2: Codex, `skill_bundle.status=delivered`,
     `skill_use.source=codex-json`, `skill_use.unexpected=0`.
2. A `code.modify` task stays on Claude Code with
   `skill_bundle.status=none_selected`.
3. `pilot_preflight.py` and `pilot_healthcheck.py` report `skill_bundle` PASS.

**Stop and roll back** (section 7, level B) on any `skill_policy_violation`,
any Claude attempt with `skill_bundle.status=delivered`, or any unexpected
preflight warning.

## 7. Rollback

| Level | When | Steps |
|---|---|---|
| A — previous bundle | A new bundle misbehaves | `skill_bundle_admin.py rollback --config … --store … --label <reason>`, for example `--label bad-bundle` (re-verifies the previous bundle and journals it), then restart in maintenance |
| B — bundle off | Any violation or doubt | Remove `VIRTUOSO_AGENT_SKILL_BUNDLE` (or set it to `off`) in `virtuoso.env`, restart in maintenance, run `pilot_preflight.py` (`skill_bundle` reports off) and confirm new runs carry no `skill_bundle` evidence |
| C — release | Code-level problem | The release rollback in [UPDATE_ROLLBACK.md](UPDATE_ROLLBACK.md); set the bundle off first (level B) |

Leave the store and journal in place after a rollback: they are evidence and
make re-activation reproducible.

## 8. Backup scope

- Include the skill configuration in backups:
  `backup_pilot.py create … --include-config ~/.config/virtuoso/skills.json`
  (non-secret JSON; it passes the backup's secret filter).
- The bundle store and `activations.jsonl` are not part of the pilot backup.
  Copy them separately, or rebuild bundles from their pinned sources (same
  sources, same id). After a restore, run `skill_bundle_admin.py status` and
  the preflight before switching on.

## Not covered here

- Allowing Claude skill runs. That needs a code change (a tested version in
  `CLAUDE_SKILL_TESTED_VERSIONS` and the gate lifted), a live L2 run on that
  version, an ADR 0030 review and separate operator approval.
- A multi-user or shared host: residual risk O2 (same-UID in-place changes)
  is accepted only for a single-operator host.
