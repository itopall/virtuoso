"""Ports for generic Git transport and hosted pull-request providers."""

from abc import ABC, abstractmethod
from pathlib import Path

from virtuoso.core.remote_delivery import (
    ProviderPullRequestResult,
    RemotePreflight,
    RemotePushResult,
)


class RemoteDeliveryProvider(ABC):
    @abstractmethod
    def discover_remotes(self, repository: Path):
        raise NotImplementedError

    @abstractmethod
    def inspect(
        self,
        repository: Path,
        remote_name: str,
        remote_branch: str,
        target_branch: str,
        source_commit: str,
        local_target_head: str,
    ) -> RemotePreflight:
        raise NotImplementedError

    @abstractmethod
    def push_branch(
        self,
        repository: Path,
        remote_name: str,
        remote_branch: str,
        source_commit: str,
    ) -> RemotePushResult:
        raise NotImplementedError


class PullRequestProvider(ABC):
    """Intentionally has no merge, approve, auto-merge, or CI mutation method."""

    name = "unknown"

    @abstractmethod
    def verify_contract(self, host: str) -> ProviderPullRequestResult:
        raise NotImplementedError

    @abstractmethod
    def find_pull_requests(
        self, repository: str, source_branch: str, target_branch: str
    ) -> ProviderPullRequestResult:
        raise NotImplementedError

    @abstractmethod
    def create_pull_request(
        self,
        repository: str,
        source_branch: str,
        target_branch: str,
        title: str,
        body: str,
    ) -> ProviderPullRequestResult:
        raise NotImplementedError

    @abstractmethod
    def get_pull_request_status(
        self, repository: str, number: int
    ) -> ProviderPullRequestResult:
        raise NotImplementedError
