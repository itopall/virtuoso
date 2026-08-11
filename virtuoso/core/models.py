"""Typed domain models shared across Virtuoso boundaries."""

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, Optional


class TaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    BLOCKED = "blocked"


@dataclass
class TaskState:
    id: str
    project: str
    status: TaskStatus = TaskStatus.QUEUED
    agent: Optional[str] = None
    attempt: int = 0
    created_at: str = ""
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    result: Optional[str] = None
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["status"] = self.status.value
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "TaskState":
        values = dict(payload)
        values["status"] = TaskStatus(values.get("status", TaskStatus.QUEUED))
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
