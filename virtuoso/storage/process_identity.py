"""Best-effort process identity that detects Linux PID reuse."""

import os
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional

from .locking import process_is_alive


class ProcessMatch(str, Enum):
    SAME = "same"
    DEAD = "dead"
    MISMATCH = "mismatch"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    start_token: Optional[str]
    supported: bool
    platform: str

    def to_dict(self):
        return {
            "pid": self.pid,
            "start_token": self.start_token,
            "supported": self.supported,
            "platform": self.platform,
        }


def get_process_identity(pid: int) -> Optional[ProcessIdentity]:
    if not process_is_alive(pid):
        return None
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            end_of_name = stat.rfind(")")
            if end_of_name < 0:
                raise ValueError("Malformed /proc stat")
            remaining_fields = stat[end_of_name + 2 :].split()
            start_token = remaining_fields[19]
        except (OSError, ValueError, IndexError):
            return ProcessIdentity(pid, None, False, sys.platform)
        return ProcessIdentity(pid, start_token, True, sys.platform)
    return ProcessIdentity(pid, None, False, os.name)


def compare_process_identity(
    pid: object, start_token: Optional[str]
) -> ProcessMatch:
    if not isinstance(pid, int) or pid <= 0:
        return ProcessMatch.DEAD
    current = get_process_identity(pid)
    if current is None:
        return ProcessMatch.DEAD
    if not start_token or not current.supported or not current.start_token:
        return ProcessMatch.UNKNOWN
    if current.start_token == start_token:
        return ProcessMatch.SAME
    return ProcessMatch.MISMATCH
