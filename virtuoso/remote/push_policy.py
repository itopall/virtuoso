"""Pre-push policy for remote delivery (Phase 25F.3C).

Virtuoso's git never runs a repository hook (``core.hooksPath=/dev/null`` in
virtuoso/git_command.py), so the operator's shared pre-push guard cannot see a
remote delivery push. This module applies the same rules inside Virtuoso, with
the hardened git of ``run_git``, right before the push:

* the remote's default branch is read from the remote itself
  (``ls-remote --symref <remote> HEAD``); unknown -> refused;
* the default branch, ``main``, ``master`` and any configured extra branch are
  protected (case-insensitive): a push to one of them is refused;
* the push URL must be exactly the fetch URL that preflight inspected (one URL,
  no ``pushurl``/``pushInsteadOf`` redirection);
* the update must be a creation, a no-op or a fast-forward that can be proven
  locally (``merge-base --is-ancestor``); otherwise refused;
* the push argv is exactly ``push --porcelain <remote> <sha>:refs/heads/<branch>``
  (no force, delete, mirror, all, prune, tags, hooks or transport options).

Every error or unreadable answer refuses the push (fail closed). The checks add
to the delivery's existing rules (dedicated ``virtuoso/`` branch, capability,
READY state, stale-state recheck, post-push verification); none is replaced.
"""

from dataclasses import dataclass
from typing import Callable, Iterable, Optional, Sequence, Tuple

from virtuoso.core.remote_delivery import (
    COMMIT_PATTERN,
    validate_branch,
    validate_commit,
    validate_remote_name,
)

ALWAYS_PROTECTED = ("main", "master")
PROTECTED_ENV = "VIRTUOSO_REMOTE_PROTECTED_BRANCHES"


@dataclass(frozen=True)
class PushPolicyDecision:
    allowed: bool
    reason: Optional[str] = None
    default_branch: Optional[str] = None
    protected: Tuple[str, ...] = ()
    remote_head: Optional[str] = None
    remote_url: Optional[str] = None  # the single fetch = push URL the decision was made for


def _refuse(reason, **details) -> PushPolicyDecision:
    return PushPolicyDecision(False, reason, **details)


def extra_protected_from_environment(environ) -> Tuple[str, ...]:
    """Comma-separated extra protected branch names (operator setting)."""
    raw = (environ or {}).get(PROTECTED_ENV, "")
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def protected_branches(default_branch: str, extra: Iterable[str] = ()) -> Tuple[str, ...]:
    names = {default_branch, *ALWAYS_PROTECTED, *extra}
    return tuple(sorted({name.lower() for name in names if name}))


def push_arguments(remote_name: str, remote_branch: str, source_commit: str):
    """The only push argv remote delivery sends."""
    return ["push", "--porcelain", remote_name, f"{source_commit}:refs/heads/{remote_branch}"]


def check_push_arguments(arguments: Sequence[str], remote_name, remote_branch, source_commit) -> Optional[str]:
    """None when ``arguments`` is exactly the allowed push argv, else a reason."""
    expected = push_arguments(remote_name, remote_branch, source_commit)
    if list(arguments) != expected:
        return "push_arguments_not_allowed"
    return None


def _lines(result) -> Optional[list]:
    if result is None or not getattr(result, "success", False):
        return None
    return [line for line in (result.stdout or "").splitlines() if line.strip()]


def _remote_default(git, remote_name) -> Optional[str]:
    lines = _lines(git(["ls-remote", "--symref", remote_name, "HEAD"]))
    if lines is None:
        return None
    for line in lines:
        head, _, name = line.partition("\t")
        if name == "HEAD" and head.startswith("ref: refs/heads/"):
            branch = head[len("ref: refs/heads/"):].strip()
            return branch or None
    return None


def evaluate(
    git: Callable[[Sequence[str]], object],
    remote_name: str,
    remote_branch: str,
    source_commit: str,
    *,
    extra_protected: Iterable[str] = (),
) -> PushPolicyDecision:
    """Decide whether remote delivery may push ``source_commit`` to
    ``refs/heads/<remote_branch>`` on ``remote_name``. ``git(arguments)`` runs
    the hardened git in the project repository (ExecutionResult-like)."""
    try:
        validate_remote_name(remote_name)
        validate_branch(remote_branch, dedicated=True)
        validate_commit(source_commit)
    except ValueError as error:
        return _refuse(str(error))
    try:
        fetch = _lines(git(["remote", "get-url", remote_name]))
        pushes = _lines(git(["remote", "get-url", "--push", "--all", remote_name]))
        if not fetch or pushes is None:
            return _refuse("remote_url_unavailable")
        if len(fetch) != 1 or len(pushes) != 1:
            return _refuse("remote_push_url_multiple")
        if pushes[0] != fetch[0]:
            return _refuse("remote_push_url_mismatch")
        default = _remote_default(git, remote_name)
        if default is None:
            return _refuse("remote_default_unknown")
        protected = protected_branches(default, extra_protected)
        if remote_branch.lower() in protected:
            return _refuse("remote_branch_protected", default_branch=default, protected=protected)
        heads = _lines(git(["ls-remote", "--heads", remote_name, f"refs/heads/{remote_branch}"]))
        if heads is None:
            return _refuse("remote_unavailable", default_branch=default, protected=protected)
        current = None
        for line in heads:
            sha, _, ref = line.partition("\t")
            if ref == f"refs/heads/{remote_branch}":
                if current is not None or not COMMIT_PATTERN.fullmatch(sha):
                    return _refuse("remote_state_unreadable", default_branch=default, protected=protected)
                current = sha
        details = {"default_branch": default, "protected": protected, "remote_head": current,
                   "remote_url": fetch[0]}
        if current is None or current == source_commit:
            return PushPolicyDecision(True, None, **details)
        ancestor = git(["merge-base", "--is-ancestor", current, source_commit])
        code = getattr(ancestor, "exit_code", None)
        if code == 0:
            return PushPolicyDecision(True, None, **details)
        if code == 1:
            return _refuse("remote_non_fast_forward", **details)
        return _refuse("remote_fast_forward_unproven", **details)
    except Exception:  # fail closed: any surprise refuses the push
        return _refuse("push_policy_error")


__all__ = [
    "ALWAYS_PROTECTED", "PROTECTED_ENV", "PushPolicyDecision", "check_push_arguments",
    "evaluate", "extra_protected_from_environment", "protected_branches", "push_arguments",
]
