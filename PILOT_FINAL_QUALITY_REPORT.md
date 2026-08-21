# Pilot Final Quality Report

## 1. Executive Summary

The final controlled-pilot quality gaps are closed in source revision `6b6e032`.
Virtuoso now classifies product changes before completion evidence is decided,
records zero-check mutation validation as `not_configured`, counts new untracked
text lines with bounded reads, and carries the same product set through diff,
fingerprint, snapshot, review, integration, and publish. Human review remains
pending and authoritative; no automatic acceptance or publish was added.

## 2. Real Calculator Evidence

The pre-hardening real-host task `task_aa8cfcb5b4004b2697ad93aebbf59f85`
proved the route `auto -> claude-code`, isolated write, code creation, validation,
and pending review. It produced `calculator.py` and `test_calculator.py`, but also
exposed `__pycache__` entries, zero insertion/deletion statistics, and a misleading
`passed` validation with zero checks. The automated regression now recreates the
calculator and unittest files, deliberately runs tests during agent execution so
runtime bytecode exists, and verifies only the two Python source files are product
changes, insertions are positive, at least one configured check runs and passes,
review is pending, snapshot is absent, and publish history is empty.

## 3. Generated Artifact Problem

Raw Git status previously treated Python bytecode exactly like source. That let
runtime outputs satisfy mutation completion, appear in changed-file/review data,
enter `git add -A`, alter fingerprints, and flow toward publish. A task producing
only bytecode could therefore appear effective.

## 4. Product Change Filter

`ProductArtifactFilter` is the single typed classifier. It rejects invalid product
paths and excludes every path containing `__pycache__` plus files ending in `.pyc`
or `.pyo`. Git pathspec exclusions reduce output, while the Python classifier is
authoritative. Completion, stats, fingerprints, untracked diffs, staging,
snapshot-diff inspection, and product-clean checks consume this policy. Runtime
files remain preserved in the isolated worktree for diagnosis.

## 5. Validation Evidence Model

`ValidationRequirement` distinguishes `required` from `not_required`.
`ValidationStatus` now distinguishes `not_configured`, `not_required`, `passed`,
`failed`, and `error` in addition to lifecycle states. A mutation-required task
requests validation evidence. Read-only work records `not_required`. The selected
operator profile can explicitly set `allow_no_checks: true`; otherwise an empty
profile cannot progress. Durable records retain the exact checks, exit codes,
durations, bounded messages, summary, requirement, and filtered workspace
fingerprint.

## 6. Zero-Check Behavior

Required validation with zero configured checks records `not_configured` and the
summary `validation required but no executable checks are configured`. A pending
review is still created so the human sees the blocker. Snapshot and acceptance are
denied; without acceptance a publish proposal cannot be created. Read-only work can
record `not_required`. The host verifier emits a read-only warning when the active
profile has zero checks and no explicit exception.

## 7. Diff Accounting

Tracked additions, modifications, renames, and deletions use NUL-delimited Git
numstat and are filtered by product path. Untracked regular text files add their
line count using at most 1 MiB per file. Binary/NUL content and symlinks add no
invented lines. Large text counts are bounded lower counts; review patches retain
their existing total byte ceiling. Parent directories must resolve inside the
workspace, external symlink content is never traversed, and fingerprinting rejects
an escaping symlink.

## 8. Snapshot/Review/Publish Consistency

Snapshot staging names only the filtered product paths and explicitly unstages
generated paths before commit. A snapshot containing already committed generated
artifacts fails closed. Snapshot inspection rejects any generated path in the
commit delta. Review Web/Telegram evidence shows product paths, filtered statistics,
validation status/summary/check results, and an explicit generated-artifact
exclusion label. Publish consumes the accepted snapshot, so integration and final
merge cannot acquire excluded runtime files. No automatic approval was added.

## 9. Security Review

- Validation commands remain operator-configured argv arrays executed with
  `shell=False`, explicit cwd, explicit timeout, and bounded output.
- Agent text is never executed as validation configuration.
- File accounting uses relative Git paths, parent containment checks, `lstat`, and
  no symlink traversal for untracked line statistics.
- Binary and large-file inspection is bounded.
- Snapshot staging is allowlisted by exact product paths and checked before commit.
- Existing authorization, sandbox, release, remote, and production deployment
  boundaries were not reopened or changed.

## 10. Tests Added

Regression coverage proves artifact classification (`__pycache__`, `.pyc`, `.pyo`),
generated-only incomplete completion, mixed product/generated accounting, snapshot,
review and publish exclusion, zero-check fail-closed validation, read-only
`not_required`, Python unittest discovery pass, required failure blocking, exact
human-visible evidence, publish blocking, untracked insertion counts, deletion
counts, bounded binary/large files, symlink escape rejection, generated-stat
neutrality, host-verifier warning, and the auto-routed calculator workflow.

## 11. Focused Tests

Command:

```bash
VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot \
PYTHONPATH=tests python3 -m unittest \
  test_validation test_workspaces test_worktree_execution \
  test_reviews_snapshot test_publish
```

Result: **63 tests passed, 0 failed** in 32.462 seconds.

## 12. Full Tests

Command:

```bash
VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot \
python3 -m unittest discover -s tests -p 'test_*.py'
```

Result: **475 tests passed, 0 failed, 1 skipped** in 187.469 seconds. The skip is
the existing loopback-socket test skipped by the current sandbox. The explicit
authorization path prevents the user's preserved active-policy edit from changing
test import identity; the file was read only and not modified.

## 13. Invariant Tests

Command:

```bash
VIRTUOSO_AUTHORIZATION_CONFIG=/home/vest/virtuoso/config/authorization.json.pre-pilot \
python3 scripts/run_invariant_tests.py
```

Result: **211 tests passed, 0 failed** in 110.781 seconds. All Python sources also
passed `py_compile` with a cache prefix below `/tmp`; `start_system.sh` and
`scripts/install_pilot.sh` passed `bash -n`; `git diff --check` passed.

## 14. Git Commits

- `6b6e032` — `fix: harden pilot validation and product diff accounting`
- This report is intentionally in a separate documentation commit; its full hash
  is the commit containing `PILOT_FINAL_QUALITY_REPORT.md`.

The unrelated `config/authorization.json` modification and
`config/authorization.json.pre-pilot` untracked backup were not staged or modified.
Nothing was pushed and no pull request was created.

## 15. Remaining Risks

- `unittest discover` can exit successfully with zero discovered tests. The pilot
  fixture proves two tests execute, but operators must choose repository-appropriate
  commands when zero-test success is unacceptable.
- Untracked text statistics above 1 MiB are intentionally bounded rather than exact.
- The artifact policy is deliberately narrow; only universally safe Python runtime
  artifacts requested for this hardening are excluded.
- A workspace with an escaping symlink fails validation and requires human rework.
- Deployment and the final real-host retest remain explicit operator actions.

## 16. Exact Operator Update Procedure

Run only after reviewing both commits from a clean, verified checkout. Substitute
the final report commit's full revision for `<FINAL_FULL_REVISION>` and an approved
backup destination for `<BACKUP_ROOT>`:

```bash
cd /path/to/verified/virtuoso
git status --short
git rev-parse HEAD
python3 scripts/pilot_maintenance.py enter --reason "pilot final quality update"
sudo systemctl stop virtuoso.service
python3 scripts/backup_pilot.py create \
  --destination <BACKUP_ROOT> --project pilot-project \
  --include-config /etc/virtuoso/authorization.pilot.json
python3 scripts/backup_pilot.py verify <BACKUP_ROOT>/backup_ID
sudo python3 scripts/release_pilot.py prepare --revision <FINAL_FULL_REVISION>
sudo python3 scripts/release_pilot.py validate \
  --release-id release_<FINAL_FULL_REVISION> --revision <FINAL_FULL_REVISION>
sudo python3 scripts/release_pilot.py activate \
  --release-id release_<FINAL_FULL_REVISION> --revision <FINAL_FULL_REVISION>
sudo systemctl start virtuoso.service
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/validate_pilot_config.py \
  --env-file /etc/virtuoso/virtuoso.env \
  --repository-root /opt/virtuoso-current/app
sudo -u virtuoso /opt/virtuoso-current/venv/bin/python \
  /opt/virtuoso-current/app/scripts/verify_pilot_host.py --json
python3 scripts/pilot_maintenance.py exit \
  --reason "quality update and host verification reviewed"
```

Before activation, inspect active validation JSON and confirm the selected profile
contains the reviewed `python-unittest-discovery` argv (or an approved equivalent)
and `allow_no_checks` is not enabled unintentionally. The host verifier must not
show `mutation_validation_evidence` as WARN for the calculator pilot.

## 17. Exact Final Calculator Retest

With the updated service healthy, submit through the local Web API; do not accept,
snapshot, or publish the result:

```bash
curl --fail --silent --show-error \
  -F selected_project=pilot-project \
  -F agent=auto \
  -F required_capabilities=code.modify,test.write \
  -F preferred_capabilities= \
  -F excluded_agents= \
  -F description='Create calculator.py with add/subtract. Add unit tests. Do not modify unrelated files.' \
  http://127.0.0.1:8000/upload
```

Record the returned `task_id`, wait for the supervisor to finish, then inspect:

```bash
curl --fail --silent --show-error \
  http://127.0.0.1:8000/tasks/pilot-project/<TASK_ID> | jq '{
    status,
    selected_agent,
    workspace: (.workspace | {changed_files, insertions, deletions, snapshot_commit}),
    validation: (.validation | {status, summary, checks}),
    review: (.review | {status, validation_id, validation_summary}),
    publishes
  }'
```

Require exactly `calculator.py` and `test_calculator.py` in `changed_files`, positive
insertions, no generated path, validation `status == "passed"`, at least one check
named `python-unittest-discovery` with `status == "passed"`, review
`status == "pending"`, `snapshot_commit == null`, and `publishes == []`. Inspect the
preserved worktree to confirm any `__pycache__`/`.pyc` files remain diagnostic-only.
Do not click Snapshot, Accept, Create Publish Proposal, or Publish during this
regression retest.
