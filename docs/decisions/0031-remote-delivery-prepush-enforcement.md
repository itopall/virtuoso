# ADR 0031: Pre-push enforcement for remote delivery

Status: **Accepted** — issue #96 (accepted by the merge of its pull request).
Extends ADR 0025 (remote delivery) and keeps ADR 0029 (no repository hooks, no
global hooks in runs) unchanged.

## Context

Remote delivery is the only path on which Virtuoso itself runs `git push`
(`virtuoso/remote/git.py`, `push_branch`). Every git Virtuoso starts runs with
`core.hooksPath=/dev/null` (`virtuoso/git_command.py`): agents write the
repositories Virtuoso works in, so a repository hook would otherwise run with
Virtuoso's credentials. The setting travels as `GIT_CONFIG_COUNT`/`KEY`/`VALUE`,
so a repository's own config cannot override it.

The same setting means that a pre-push check an operator installs for their own
pushes (default branch, force push, fail closed) never sees a delivery push. ADR
0025 already rules out force and requires a dedicated `virtuoso/` branch, but
the push path did not:

1. read the remote's actual default branch (protection was a name prefix only);
2. check the push URL: preflight inspected the fetch URL (`remote get-url`),
   while `git push` follows `remote.<name>.pushurl` and `url.*.pushInsteadOf`;
3. refuse the pull request's base as a push destination by itself (ADR 0025
   states the rule; the prefix check was its only enforcement);
4. name `main`/`master` as protected on its own.

## Decision

### 1. In-process policy, always on (`virtuoso/remote/push_policy.py`)

Right before the push, with the hardened `run_git` and read-only queries only
(`remote get-url`, `ls-remote`, `merge-base`):

| Rule | Refusal reason |
|---|---|
| Remote name, dedicated branch and commit validate (ADR 0025 rules) | `remote_name_invalid`, `remote_branch_not_dedicated`, … |
| Exactly one push URL, equal to the fetch URL preflight inspected | `remote_url_unavailable`, `remote_push_url_multiple`, `remote_push_url_mismatch` |
| The default branch comes from the remote (`ls-remote --symref <remote> HEAD`); unknown refuses | `remote_default_unknown` |
| The default branch, `main`, `master` and `VIRTUOSO_REMOTE_PROTECTED_BRANCHES` are never destinations (case-insensitive) | `remote_branch_protected` |
| Only creation, no-op or a fast-forward proven locally (`merge-base --is-ancestor`) | `remote_non_fast_forward`, `remote_fast_forward_unproven`, `remote_state_unreadable`, `remote_unavailable` |
| The argv is exactly `push --porcelain <remote> <sha>:refs/heads/<branch>` | `push_arguments_not_allowed` |
| Any exception | `push_policy_error` |

The service additionally refuses a delivery whose remote branch equals its
pull request base (case-insensitive), before the provider is called
(`remote_branch_protected`).

### 2. Operator-verified pre-push directory, optional (`virtuoso/remote/prepush_hooks.py`)

Default `off`. With `VIRTUOSO_PREPUSH_HOOKS=required`, the delivery push, and
no other git command, runs with `core.hooksPath` set to an operator-installed
directory outside every repository (`VIRTUOSO_PREPUSH_HOOKS_DIR`). It holds
exactly `pre-push` and `git-guard/pre_push_guard.py`, pinned by SHA-256 in
Virtuoso's environment (`VIRTUOSO_PREPUSH_HOOKS_SHA256`), not in the directory.
It is verified before every push. A missing setting, missing or extra file, a
symlink, a path writable by group or others, a foreign owner, a SHA mismatch or a
non-executable hook refuses the push, and the directory is then not used. A hook
refusal must say `git-guard pre-push` on stderr (the shared dispatcher does) and
maps to `prepush_hook_refused`; a remote's own `pre-receive hook declined` does
not.

### 3. `git_command.py`

`hardening_config`, `git_environment` and `run_git` take `hooks_path`
(default `os.devnull`; otherwise a normalized absolute path, else `ValueError`).
Every existing caller is unchanged. Only `GitRemoteDeliveryProvider.push_branch`
passes a verified directory, and only in `required` mode.

## Options considered

| Option | Security | Compatibility | Outcome |
|---|---|---|---|
| Re-enable repository hooks for the push | Untrusted hooks run with credentials; a missing hook fails open | Simple | Rejected |
| Operator-verified hook directory only | Repository hooks still never run; the shared guard itself runs | External file dependency; the shared guard reads the local `refs/remotes/<remote>/HEAD` and refuses without it | Optional second layer |
| In-process policy | Deterministic; reads the default branch from the remote; checks the push URL; no hook, no external file | Fits ADR 0029; existing tests and provider signature unchanged | **Primary, always on** |
| Server-side branch protection | Strongest | Not available for this private repository plan | Not available |

## Consequences

- No existing rule is relaxed. ADR 0025's capability, READY state, lock,
  journal, stale-state recheck, dedicated prefix, no-force refspec and
  post-push verification all remain; this ADR only adds refusals.
- A push makes two extra `ls-remote` round trips and two local `get-url` calls.
  Delivery is rare and operator-authorized; the cost is accepted.
- Residual: the remote can change between `ls-remote` and the push. A branch
  created in that window is still refused by git (no force); a default-branch
  change in that window is not closed here.
- Residual for `required`: the directory is trusted through ownership and
  permissions; there is a short window between verification and git running the
  hook. Keep the directory outside the agent box and outside every repository.

## Verification

Staging evidence (Phase 25F.3C–25F.3C.2), all against local bare repositories:

- unit tests: 41/41; unit mutants: 35/35 killed;
- real push: `tests/test_remote_push_policy.py` 13/13 plus the existing smoke test;
- wiring mutants: 9/9 killed;
- shared guard integration: 5/5;
- full suite (CI method): no new failure, error or skip.
