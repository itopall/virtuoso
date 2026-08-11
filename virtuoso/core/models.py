"""Typed domain models shared across Virtuoso boundaries."""

from dataclasses import asdict, dataclass, field, fields
from enum import Enum
from typing import Any, Dict, Optional


RETRYABLE_ERROR_TYPES = frozenset(
    {"timeout", "temporary_failure", "rate_limit", "quota"}
)


class TaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    BLOCKED = "blocked"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"
    RETRY_WAIT = "retry_wait"


class RunStatus(str, Enum):
    STARTING = "starting"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"
    ORPHANED = "orphaned"


@dataclass
class TaskState:
    id: str
    project: str
    status: TaskStatus = TaskStatus.QUEUED
    agent: Optional[str] = None
    requested_agent: Optional[str] = None
    attempt: int = 0
    created_at: str = ""
    updated_at: str = ""
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    result: Optional[str] = None
    error: Optional[str] = None
    active_run_id: Optional[str] = None
    retry_count: int = 0
    max_retries: int = 0
    next_retry_at: Optional[str] = None
    last_failure_type: Optional[str] = None
    last_error_message: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["status"] = self.status.value
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "TaskState":
        accepted = {item.name for item in fields(cls)}
        values = {key: value for key, value in payload.items() if key in accepted}
        values["status"] = TaskStatus(values.get("status", TaskStatus.QUEUED))
        return cls(**values)


@dataclass
class RunState:
    run_id: str
    task_id: str
    attempt: int
    agent: str
    status: RunStatus = RunStatus.STARTING
    pid: Optional[int] = None
    owner_pid: Optional[int] = None
    process_start_identity: Optional[str] = None
    owner_supervisor_id: Optional[str] = None
    owner_process_start_identity: Optional[str] = None
    started_at: str = ""
    heartbeat_at: str = ""
    finished_at: Optional[str] = None
    exit_code: Optional[int] = None
    error_type: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["status"] = self.status.value
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "RunState":
        accepted = {item.name for item in fields(cls)}
        values = {key: value for key, value in payload.items() if key in accepted}
        values["status"] = RunStatus(values.get("status", RunStatus.STARTING))
        return cls(**values)


@dataclass
class ExecutionResult:
    success: bool
    agent: str
    exit_code: Optional[int]
    stdout: str = ""
    stderr: str = ""
    error_type: Optional[str] = None
    started_at: str = ""
    finished_at: str = ""
    duration_seconds: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Event:
    name: str
    timestamp: str
    project: str
    task_id: Optional[str] = None
    agent: Optional[str] = None
    payload: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
