"""No-force Git transport for dedicated remote delivery branches.

25F.3C: every push first passes virtuoso/remote/push_policy.py (the shared
pre-push rules, applied in process) and, when the operator turned it on, runs
with the verified pre-push directory of virtuoso/remote/prepush_hooks.py.
"""

import os
import re
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from virtuoso.core.remote_delivery import (
    COMMIT_PATTERN,
    RemotePreflight,
    RemotePushResult,
    redact_remote_url,
    validate_branch,
    validate_commit,
    validate_remote_name,
)
from virtuoso.git_command import DEFAULT_PROTOCOLS, git_executable, run_git
from virtuoso.process import ProcessRunner
from virtuoso.remote import prepush_hooks, push_policy


GITHUB_PART = re.compile(r"^[A-Za-z0-9_.-]+$")


def github_repository_identity(remote_url: str):
    """Return host/owner/repository for strict common GitHub URL forms."""
    if not isinstance(remote_url, str) or len(remote_url) > 2048:
        return None
    host = ""
    path = ""
    if "://" in remote_url:
        parsed = urlsplit(remote_url)
        if parsed.scheme not in {"https", "ssh"} or not parsed.hostname:
            return None
        host = parsed.hostname.lower()
        path = parsed.path.lstrip("/")
    elif remote_url.startswith("git@") and ":" in remote_url:
        host, path = remote_url[4:].split(":", 1)
        host = host.lower()
    else:
        return None
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if len(parts) != 2 or not all(GITHUB_PART.fullmatch(item or "") for item in parts):
        return None
    return f"{host}/{parts[0]}/{parts[1]}"


class GitRemoteDeliveryProvider:
    def __init__(self, *, process_runner=None, timeout_seconds=30, protocols=DEFAULT_PROTOCOLS,
                 protected_branches=None):
        self.process_runner = process_runner or ProcessRunner()
        self.timeout_seconds = timeout_seconds
        self.executable = git_executable()
        # git transports remote delivery may use (virtuoso/git_command.py).
        self.protocols = tuple(protocols)
        # 25F.3C: extra protected branch names on top of the remote default, main, master.
        self.protected_branches = tuple(
            protected_branches if protected_branches is not None
            else push_policy.extra_protected_from_environment(os.environ)
        )

    def discover_remotes(self, repository: Path):
        result = self._git(repository, ["remote"])
        if not result.success:
            return ()
        output = []
        for name in sorted(set(result.stdout.splitlines())):
            try:
                validate_remote_name(name)
            except ValueError:
                continue
            url = self._git(repository, ["remote", "get-url", name])
            if not url.success or not url.stdout.strip():
                continue
            raw = url.stdout.strip()
            output.append({
                "name": name,
                "redacted_url": redact_remote_url(raw),
                "repository_identity": github_repository_identity(raw),
            })
        return tuple(output)

    def inspect(
        self, repository, remote_name, remote_branch, target_branch,
        source_commit, local_target_head,
    ):
        validate_remote_name(remote_name)
        validate_branch(remote_branch, dedicated=True)
        validate_branch(target_branch)
        validate_commit(source_commit)
        validate_commit(local_target_head)
        local = self._git(repository, ["cat-file", "-e", f"{source_commit}^{{commit}}"])
        remotes = {item["name"]: item for item in self.discover_remotes(repository)}
        remote = remotes.get(remote_name)
        if not local.success:
            return self._failed(remote_name, remote, "remote_source_commit_invalid", local)
        if remote is None:
            return self._failed(remote_name, None, "remote_not_configured", local)
        refs = self._git(repository, [
            "ls-remote", "--heads", remote_name,
            f"refs/heads/{target_branch}", f"refs/heads/{remote_branch}",
        ])
        if not refs.success:
            return self._failed(
                remote_name, remote, self._normalize_error(refs), refs
            )
        parsed = {}
        for line in refs.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) != 2 or not COMMIT_PATTERN.fullmatch(fields[0]):
                continue
            parsed[fields[1]] = fields[0]
        target_head = parsed.get(f"refs/heads/{target_branch}")
        branch_head = parsed.get(f"refs/heads/{remote_branch}")
        if target_head is None:
            return RemotePreflight(
                False, remote_name, remote["redacted_url"],
                remote["repository_identity"], "available", None, branch_head,
                "unknown", "same" if branch_head == source_commit else "missing"
                if branch_head is None else "collision",
                "remote_target_missing", int(refs.duration_seconds * 1000),
            )
        branch_state = (
            "missing" if branch_head is None
            else "same" if branch_head == source_commit else "collision"
        )
        divergence = self._divergence(
            Path(repository), target_head, local_target_head
        )
        reason = "remote_branch_collision" if branch_state == "collision" else None
        return RemotePreflight(
            reason is None, remote_name, remote["redacted_url"],
            remote["repository_identity"], "available", target_head,
            branch_head, divergence, branch_state, reason,
            int(refs.duration_seconds * 1000),
        )

    def push_branch(
        self, repository, remote_name, remote_branch, source_commit
    ):
        validate_remote_name(remote_name)
        validate_branch(remote_branch, dedicated=True)
        validate_commit(source_commit)
        started = monotonic()
        # 25F.3C: shared pre-push rules in process; every refusal is fail closed.
        hooks = prepush_hooks.resolve()
        if hooks.reason:
            return self._refused(hooks.reason, started)
        decision = push_policy.evaluate(
            lambda arguments: self._git(repository, arguments),
            remote_name, remote_branch, source_commit,
            extra_protected=self.protected_branches,
        )
        if not decision.allowed:
            return self._refused(decision.reason or "push_policy_refused", started)
        arguments = [
            "push", "--porcelain", remote_name,
            f"{source_commit}:refs/heads/{remote_branch}",
        ]
        problem = push_policy.check_push_arguments(arguments, remote_name, remote_branch, source_commit)
        if problem:
            return self._refused(problem, started)
        # 25F.3D.1: the verified hooks are staged into a private copy right before the
        # push (after the network checks above) and removed when it returns, fails or raises.
        try:
            with prepush_hooks.hooks_path_for(hooks) as hooks_path:
                result = self._git(repository, arguments, timeout_seconds=max(self.timeout_seconds, 60),
                                   hooks_path=hooks_path)
        except prepush_hooks.HookStageError as error:
            return self._refused(error.reason, started)
        if result.success and self._remote_urls_changed(repository, remote_name, decision.remote_url):
            # the push may have gone elsewhere than the URL the policy checked: report, never trust
            return self._refused("remote_url_changed_during_push", started)
        return RemotePushResult(
            result.success,
            source_commit if result.success else None,
            False,
            None if result.success else self._normalize_error(result),
            int(result.duration_seconds * 1000),
        )

    @staticmethod
    def _refused(reason, started):
        return RemotePushResult(False, None, False, reason, int((monotonic() - started) * 1000))

    def _remote_urls_changed(self, repository, remote_name, expected_url):
        """True unless the remote still has exactly one fetch and one push URL, both the
        URL the policy decided on (fail closed: an unreadable answer counts as changed)."""
        if not expected_url:
            return True
        urls = []
        for arguments in (["remote", "get-url", remote_name], ["remote", "get-url", "--push", "--all", remote_name]):
            result = self._git(repository, arguments)
            lines = [line for line in (result.stdout or "").splitlines() if line.strip()] if result.success else None
            if lines is None or len(lines) != 1:
                return True
            urls.append(lines[0])
        return urls != [expected_url, expected_url]

    def _divergence(self, repository, remote_target, local_target):
        if remote_target == local_target:
            return "synchronized"
        exists = self._git(repository, ["cat-file", "-e", f"{remote_target}^{{commit}}"])
        if not exists.success:
            return "unknown"
        remote_ancestor = self._git(
            repository,
            ["merge-base", "--is-ancestor", remote_target, local_target],
        )
        if remote_ancestor.exit_code == 0:
            return "remote_target_behind"
        local_ancestor = self._git(
            repository,
            ["merge-base", "--is-ancestor", local_target, remote_target],
        )
        if local_ancestor.exit_code == 0:
            return "remote_target_ahead"
        return "diverged"

    def _failed(self, remote_name, remote, reason, result):
        return RemotePreflight(
            False, remote_name,
            remote["redacted_url"] if remote else "unavailable",
            remote["repository_identity"] if remote else None,
            "unavailable", None, None, "unknown", "unknown", reason,
            int(result.duration_seconds * 1000),
        )

    @staticmethod
    def _normalize_error(result):
        text = f"{result.error_type or ''} {result.stderr or ''}".lower()
        if result.error_type in {"timeout", "unavailable"}:
            return "remote_unavailable"
        # 25F.3C: the verified local hook signs its refusals; a remote's
        # "pre-receive hook declined" is not ours and keeps the mappings below.
        if "git-guard pre-push" in text:
            return "prepush_hook_refused"
        if "authentication" in text or "could not read username" in text:
            return "remote_auth_unavailable"
        if "permission" in text or "denied" in text or "403" in text:
            return "remote_permission_denied"
        if "rate limit" in text or "429" in text:
            return "remote_rate_limited"
        return "remote_unavailable"

    def _git(self, repository, arguments, *, timeout_seconds=None, hooks_path=os.devnull):
        return run_git(
            self.process_runner, arguments, executable=self.executable, hooks_path=hooks_path,
            credentials=True, protocols=self.protocols, actor="git-remote-delivery",
            cwd=Path(repository).resolve(),
            timeout_seconds=timeout_seconds or self.timeout_seconds,
            max_stdout_bytes=256 * 1024, max_stderr_bytes=32 * 1024,
        )
