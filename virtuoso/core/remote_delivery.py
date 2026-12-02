"""Typed contracts for operator-controlled remote delivery and pull requests."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Optional, Tuple
from urllib.parse import urlsplit, urlunsplit


COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40,64}$")
REMOTE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SAFE_REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
REPOSITORY_PATTERN = re.compile(
    r"^(?:[A-Za-z0-9.-]+/)?[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"
)
# Single CI checks of a pull request (#88 P2-1): bounded count and text.
CHECK_LIMIT = 50
CHECK_TEXT_LIMIT = 120
CHECK_STATE_PATTERN = re.compile(r"^[a-z_]{0,32}$")
CHECK_OUTCOMES = ("success", "failure", "pending", "unknown")
_CHECK_FAILURE = frozenset({"failure", "failed", "error", "cancelled", "timed_out", "action_required", "startup_failure"})
_CHECK_PENDING = frozenset({"pending", "queued", "in_progress", "expected", "waiting", "requested"})
_CHECK_SUCCESS = frozenset({"success", "completed", "neutral", "skipped"})
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


class RemoteSubjectType(str, Enum):
    TASK_PUBLISH = "task_publish"
    PLAN_PUBLISH = "plan_publish"


class RemoteDeliveryStatus(str, Enum):
    PROPOSED = "proposed"
    CHECKING = "checking"
    READY = "ready"
    AUTHORIZED = "authorized"
    PUSHED = "pushed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PullRequestStatus(str, Enum):
    PROPOSED = "proposed"
    READY = "ready"
    AUTHORIZED = "authorized"
    CREATED = "created"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RemotePullRequestState(str, Enum):
    OPEN = "open"
    CLOSED = "closed"
    MERGED = "merged"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class RemoteDeliverySubject:
    subject_type: RemoteSubjectType
    project: str
    source_publish_id: str
    source_commit: str
    local_target_branch: str
    local_target_head: str
    source_provenance: dict

    def to_dict(self):
        value = asdict(self)
        value["subject_type"] = self.subject_type.value
        return value


@dataclass(frozen=True)
class RemoteDeliveryRecord:
    schema_version: int
    delivery_id: str
    project: str
    subject_type: RemoteSubjectType
    source_publish_id: str
    source_commit: str
    local_target_branch: str
    local_target_head: str
    source_provenance: dict
    remote_name: str
    remote_repository: Optional[str]
    remote_url: str
    remote_branch: str
    target_branch: str
    status: RemoteDeliveryStatus
    created_by: str
    created_at: str
    preflight_at: Optional[str] = None
    preflight_result: dict = field(default_factory=dict)
    expected_remote_branch_head: Optional[str] = None
    expected_remote_target_head: Optional[str] = None
    authorized_by: Optional[str] = None
    authorized_at: Optional[str] = None
    pushed_at: Optional[str] = None
    remote_commit: Optional[str] = None
    failure_reason: Optional[str] = None
    event_id: Optional[str] = None

    def to_dict(self):
        value = asdict(self)
        value["subject_type"] = self.subject_type.value
        value["status"] = self.status.value
        return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value)
        value["subject_type"] = RemoteSubjectType(value["subject_type"])
        value["status"] = RemoteDeliveryStatus(value["status"])
        return cls(**value)


def check_outcome(state: str) -> str:
    """Bucket one provider check state into success, failure, pending or unknown."""
    if state in _CHECK_FAILURE:
        return "failure"
    if state in _CHECK_PENDING:
        return "pending"
    if state in _CHECK_SUCCESS:
        return "success"
    return "unknown"


def check_text(value) -> str:
    """Single-line, bounded text of a check name or workflow."""
    return _CONTROL.sub(" ", str(value or "")).strip()[:CHECK_TEXT_LIMIT]


@dataclass(frozen=True)
class RemoteCheck:
    """One CI check of a pull request as the provider reported it."""

    name: str
    outcome: str
    state: str = ""
    workflow: str = ""
    url: Optional[str] = None

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, dict):
            raise ValueError("remote_check_invalid")
        name, outcome = value.get("name"), value.get("outcome")
        state, workflow = value.get("state", ""), value.get("workflow", "")
        url = value.get("url")
        if not (isinstance(name, str) and isinstance(outcome, str)
                and isinstance(state, str) and isinstance(workflow, str)):
            raise ValueError("remote_check_invalid")
        if (outcome not in CHECK_OUTCOMES or not CHECK_STATE_PATTERN.fullmatch(state)
                or len(name) > CHECK_TEXT_LIMIT or len(workflow) > CHECK_TEXT_LIMIT
                or not (url is None or isinstance(url, str) and len(url) <= 2048)):
            raise ValueError("remote_check_invalid")
        return cls(name, outcome, state, workflow, url)


def checks_from_dicts(values) -> Tuple[RemoteCheck, ...]:
    if values is None:
        return ()
    if not isinstance(values, (list, tuple)) or len(values) > CHECK_LIMIT:
        raise ValueError("remote_check_invalid")
    return tuple(RemoteCheck.from_dict(item) for item in values)


@dataclass(frozen=True)
class PullRequestRecord:
    schema_version: int
    pr_record_id: str
    delivery_id: str
    provider: str
    repository: str
    source_branch: str
    target_branch: str
    title: str
    body_summary: str
    status: PullRequestStatus
    created_by: str
    created_at: str
    expected_source_commit: str
    expected_remote_target_head: Optional[str] = None
    preflight_at: Optional[str] = None
    preflight_result: dict = field(default_factory=dict)
    authorized_by: Optional[str] = None
    authorized_at: Optional[str] = None
    remote_pr_number: Optional[int] = None
    remote_pr_url: Optional[str] = None
    remote_created_at: Optional[str] = None
    remote_state_observed_at: Optional[str] = None
    remote_state: RemotePullRequestState = RemotePullRequestState.UNKNOWN
    checks_state: str = "unknown"
    failure_reason: Optional[str] = None
    event_id: Optional[str] = None
    checks: Tuple[RemoteCheck, ...] = ()

    def to_dict(self):
        value = asdict(self)
        value["status"] = self.status.value
        value["remote_state"] = self.remote_state.value
        value["checks"] = [item.to_dict() for item in self.checks]
        return value

    @classmethod
    def from_dict(cls, value):
        value = dict(value)
        value["checks"] = checks_from_dicts(value.get("checks"))
        value["status"] = PullRequestStatus(value["status"])
        value["remote_state"] = RemotePullRequestState(
            value.get("remote_state", "unknown")
        )
        return cls(**value)


@dataclass(frozen=True)
class RemotePreflight:
    success: bool
    remote_name: str
    redacted_url: str
    repository_identity: Optional[str]
    credential_state: str
    target_head: Optional[str]
    branch_head: Optional[str]
    divergence: str
    branch_state: str
    reason: Optional[str] = None
    duration_ms: Optional[int] = None

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class RemotePushResult:
    success: bool
    remote_commit: Optional[str]
    already_present: bool = False
    reason: Optional[str] = None
    duration_ms: Optional[int] = None


@dataclass(frozen=True)
class RemotePullRequest:
    number: int
    url: str
    state: RemotePullRequestState
    source_branch: str
    target_branch: str
    checks_state: str = "unknown"
    mergeability: str = "unknown"
    review_state: str = "unknown"
    checks: Tuple[RemoteCheck, ...] = ()

    def to_dict(self):
        value = asdict(self)
        value["state"] = self.state.value
        value["checks"] = [item.to_dict() for item in self.checks]
        return value


@dataclass(frozen=True)
class ProviderPullRequestResult:
    success: bool
    pull_requests: Tuple[RemotePullRequest, ...] = ()
    reason: Optional[str] = None
    credential_state: str = "unknown"
    rate_limit: Optional[dict] = None
    duration_ms: Optional[int] = None


@dataclass(frozen=True)
class RemoteCancellationRecord:
    schema_version: int
    cancellation_id: str
    project: str
    subject_type: str
    subject_id: str
    principal: str
    reason: str
    created_at: str
    event_id: str

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, value):
        expected = {"schema_version", "cancellation_id", "project", "subject_type", "subject_id", "principal", "reason", "created_at", "event_id"}
        if (
            not isinstance(value, dict)
            or set(value) != expected
            or type(value.get("schema_version")) is not int
            or value.get("schema_version") != 1
            or value.get("subject_type") not in {"remote_delivery", "pull_request"}
            or not isinstance(value.get("cancellation_id"), str)
            or not value["cancellation_id"].startswith("cancellation_")
            or not isinstance(value.get("project"), str)
            or not value["project"]
            or not isinstance(value.get("subject_id"), str)
            or not value["subject_id"].startswith(("delivery_", "pr_"))
            or not isinstance(value.get("principal"), str)
            or not value["principal"]
            or not isinstance(value.get("reason"), str)
            or not value["reason"].strip()
            or len(value["reason"]) > 2000
            or not isinstance(value.get("created_at"), str)
            or not value["created_at"]
            or not isinstance(value.get("event_id"), str)
            or not value["event_id"].startswith("event_")
        ):
            raise ValueError("remote_cancellation_record_invalid")
        return cls(**value)


def stable_remote_id(prefix: str, value: dict, length: int = 32) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return prefix + hashlib.sha256(encoded).hexdigest()[:length]


def validate_remote_name(value: str) -> str:
    if not isinstance(value, str) or not REMOTE_NAME_PATTERN.fullmatch(value):
        raise ValueError("remote_name_invalid")
    return value


def validate_branch(value: str, *, dedicated: bool = False) -> str:
    if (
        not isinstance(value, str)
        or not SAFE_REF_PATTERN.fullmatch(value)
        or value in {"HEAD", "@"}
        or value.startswith(("refs/", "-", "/"))
        or value.endswith(("/", ".", ".lock"))
        or ".." in value
        or "//" in value
        or "/." in value
        or "@{" in value
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError("remote_branch_invalid")
    if dedicated and not value.startswith("virtuoso/"):
        raise ValueError("remote_branch_not_dedicated")
    return value


def validate_commit(value: str) -> str:
    if not isinstance(value, str) or not COMMIT_PATTERN.fullmatch(value):
        raise ValueError("remote_source_commit_invalid")
    return value


def redact_remote_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        return "unavailable"
    if "://" in value:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if parsed.port:
            host += f":{parsed.port}"
        return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
    if "@" in value and ":" in value:
        _, suffix = value.rsplit("@", 1)
        return f"ssh://{suffix.replace(':', '/', 1)}"
    return value


def safe_pr_url(value: str, expected_host: str) -> Optional[str]:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or not parsed.hostname
        or parsed.hostname.lower() != expected_host.lower()
    ):
        return None
    return value
