# ADR 0032: Desktop install keeps the `desktop` agent policy baseline

Status: **Accepted (operator exception)**, 2026-11-30. Coordination task
`Q06-VIRTUOSO-POLICY-BASELINE` (Phase 25 final report §7 item 5).

## Context

- The desktop installer sets `VIRTUOSO_AGENT_POLICY_BASELINE=desktop` in the
  user unit (`scripts/install_desktop_user.py`) and in a newly created
  `virtuoso.env`. Reason: external agent configurations are then checked
  against the shipped `config/agents.json` ceiling
  (`docs/desktop/RUNNING_DESKTOP.md`).
- The pilot contract check `agent_policy_baseline`
  (`virtuoso/pilot_operations.py`) passes only for `pilot`. On a desktop
  install, `pilot_preflight` and `validate_pilot_config` therefore report
  `configuration` FAIL and readiness stays `not_ready`. This held on the
  releases checked in Phases 24G and 25F.3E and is not a regression.
- On this host the env file predated the installer's baseline key, so the
  value lived only in the unit. The validators read the caller's shell
  environment plus `--env-file`, not the unit. A plain shell saw the default
  `pilot` and gave a **false PASS** (Phase 24H). Reproduced on 2026-11-30:
  without the variable, exit 0 (PASS); with the service's value, exit 1 (FAIL).

## Decision

1. The service keeps `desktop`. It is not switched to `pilot`, because desktop
   agent runs depend on the `config/agents.json` ceiling.
2. `~/.config/virtuoso/virtuoso.env` now states
   `VIRTUOSO_AGENT_POLICY_BASELINE=desktop` explicitly. Preflight run from any
   shell then measures the same value the service runs with.
   - Same value as before, so no restart was needed. The service stayed
     active, and `/proc` still shows `desktop`.
   - Backup: `/home/vest/virtuoso-deploy-backups/q06-20261130T100347Z/`
     (sha256 before `3bcdf4f4dfda…`, after `df3b875215ce…`).
3. On this desktop host, `agent_policy_baseline` FAIL and the readiness
   `not_ready` it causes are **expected**. They are not an incident. Every
   other preflight check must still pass.

## Follow-up (issue #98)

- `VIRTUOSO_DEPLOYMENT_PROFILE` (`pilot` default, `desktop`) is set by the desktop
  installer in the unit and the env file. With `desktop` baseline **and** `desktop`
  profile the check reports WARN, not FAIL; readiness becomes `ready_with_warnings`.
  `desktop` baseline under the `pilot` profile still FAILs (pilot stays fail-closed).
- The installer appends missing `VIRTUOSO_AGENT_POLICY_BASELINE` /
  `VIRTUOSO_DEPLOYMENT_PROFILE` lines to an existing env file and never overwrites
  an existing value, so preflight measures what the service runs with.

## Consequences

- Readiness is `not_ready` on desktop until the check itself changes. A
  desktop-aware check (for example WARN for an installer-set `desktop`
  baseline) would be a separate code change with its own PR and tests.
- A preflight result that shows `agent_policy_baseline` PASS on this host now
  means the env file was changed. Treat it as a finding, not an improvement.
- Rollback of item 2: restore `virtuoso.env` from the backup above and compare
  sha256. The service value is unaffected, because the unit sets the same
  value.
