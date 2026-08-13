"""Optional GitHub pull-request provider using verified structured gh output."""

import json
import shutil
from pathlib import Path

from virtuoso.core.remote_delivery import (
    ProviderPullRequestResult,
    RemotePullRequest,
    RemotePullRequestState,
)
from virtuoso.process import ProcessRunner


class GhCliPullRequestProvider:
    name = "github-gh-cli"

    def __init__(self, *, process_runner=None, timeout_seconds=30, executable=None):
        self.process_runner = process_runner or ProcessRunner()
        self.timeout_seconds = timeout_seconds
        self.executable = executable or shutil.which("gh")
        self._verified_hosts = set()

    def verify_contract(self, host):
        if not self.executable:
            return ProviderPullRequestResult(False, reason="github_provider_unavailable")
        if host in self._verified_hosts:
            return ProviderPullRequestResult(True, credential_state="available")
        commands = (
            ["--version"], ["pr", "create", "--help"],
            ["pr", "list", "--help"], ["pr", "view", "--help"],
        )
        for arguments in commands:
            result = self._run(arguments)
            if not result.success:
                return ProviderPullRequestResult(
                    False, reason="github_provider_contract_unavailable"
                )
        auth = self._run(["auth", "status", "--hostname", host])
        if not auth.success:
            return ProviderPullRequestResult(
                False, reason=self._error(auth), credential_state="unavailable"
            )
        self._verified_hosts.add(host)
        return ProviderPullRequestResult(True, credential_state="available")

    def find_pull_requests(self, repository, source_branch, target_branch):
        contract = self.verify_contract(repository.split("/", 1)[0])
        if not contract.success:
            return contract
        result = self._run([
            "pr", "list", "--repo", repository, "--head", source_branch,
            "--base", target_branch, "--state", "all", "--limit", "10",
            "--json", "number,url,state,headRefName,baseRefName,mergeStateStatus,statusCheckRollup,reviewDecision",
        ])
        return self._parse(result, source_branch, target_branch)

    def create_pull_request(
        self, repository, source_branch, target_branch, title, body
    ):
        contract = self.verify_contract(repository.split("/", 1)[0])
        if not contract.success:
            return contract
        result = self._run([
            "pr", "create", "--repo", repository, "--head", source_branch,
            "--base", target_branch, "--title", title, "--body", body,
        ], timeout_seconds=max(self.timeout_seconds, 60))
        if not result.success:
            return ProviderPullRequestResult(False, reason=self._error(result))
        # The create command's human output is deliberately ignored. Resolve the
        # exact durable identity through the structured branch-pair query.
        return self.find_pull_requests(repository, source_branch, target_branch)

    def get_pull_request_status(self, repository, number):
        contract = self.verify_contract(repository.split("/", 1)[0])
        if not contract.success:
            return contract
        result = self._run([
            "pr", "view", str(number), "--repo", repository,
            "--json", "number,url,state,headRefName,baseRefName,mergeStateStatus,statusCheckRollup,reviewDecision",
        ])
        if not result.success:
            return ProviderPullRequestResult(False, reason=self._error(result))
        try:
            raw = json.loads(result.stdout)
        except (TypeError, json.JSONDecodeError):
            return ProviderPullRequestResult(False, reason="github_response_invalid")
        return self._values([raw])

    def _parse(self, result, source_branch, target_branch):
        if not result.success:
            return ProviderPullRequestResult(False, reason=self._error(result))
        try:
            raw = json.loads(result.stdout)
        except (TypeError, json.JSONDecodeError):
            return ProviderPullRequestResult(False, reason="github_response_invalid")
        if not isinstance(raw, list):
            return ProviderPullRequestResult(False, reason="github_response_invalid")
        selected = [
            item for item in raw if isinstance(item, dict)
            and item.get("headRefName") == source_branch
            and item.get("baseRefName") == target_branch
        ]
        return self._values(selected)

    def _values(self, raw):
        values = []
        try:
            for item in raw:
                state = str(item["state"]).lower()
                if state not in {"open", "closed", "merged"}:
                    state = "unknown"
                values.append(RemotePullRequest(
                    number=int(item["number"]), url=str(item["url"]),
                    state=RemotePullRequestState(state),
                    source_branch=str(item["headRefName"]),
                    target_branch=str(item["baseRefName"]),
                    checks_state=self._checks(item.get("statusCheckRollup")),
                    mergeability=str(item.get("mergeStateStatus") or "unknown").lower(),
                    review_state=str(item.get("reviewDecision") or "unknown").lower(),
                ))
        except (KeyError, TypeError, ValueError):
            return ProviderPullRequestResult(False, reason="github_response_invalid")
        return ProviderPullRequestResult(
            True, tuple(values), credential_state="available"
        )

    @staticmethod
    def _checks(value):
        if not isinstance(value, list) or not value:
            return "unknown"
        states = {
            str(item.get("conclusion") or item.get("state") or item.get("status") or "").lower()
            for item in value if isinstance(item, dict)
        }
        if states & {"failure", "failed", "error", "cancelled", "timed_out"}:
            return "failure"
        if states & {"pending", "queued", "in_progress", "expected", "waiting"}:
            return "pending"
        if states and states <= {"success", "completed", "neutral", "skipped"}:
            return "success"
        return "unknown"

    @staticmethod
    def _error(result):
        text = f"{result.error_type or ''} {result.stderr or ''}".lower()
        if result.error_type in {"timeout", "unavailable"}:
            return "github_provider_unavailable"
        if "auth" in text or "login" in text or "token" in text:
            return "github_auth_unavailable"
        if "permission" in text or "forbidden" in text or "403" in text:
            return "github_permission_denied"
        if "rate limit" in text or "429" in text:
            return "github_rate_limited"
        return "github_provider_failed"

    def _run(self, arguments, *, timeout_seconds=None):
        return self.process_runner.run(
            [self.executable, *arguments], actor="github-pr-provider",
            cwd=Path.cwd(), timeout_seconds=timeout_seconds or self.timeout_seconds,
            max_stdout_bytes=256 * 1024, max_stderr_bytes=32 * 1024,
        )
