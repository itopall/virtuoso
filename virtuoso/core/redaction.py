"""Explicit bounded-context redaction port for advisory integrations."""

import re
from abc import ABC, abstractmethod
from typing import Any, Mapping


SECRET_KEY = re.compile(
    r"(?:api[_-]?key|token|password|passwd|secret|credential|private[_-]?key)",
    re.IGNORECASE,
)
SECRET_ASSIGNMENT = re.compile(
    r"(?im)\b(api[_-]?key|token|password|passwd|secret|credential|private[_-]?key)"
    r"\s*[:=]\s*([^\s,;]+)"
)


class ContextRedactor(ABC):
    @abstractmethod
    def redact_text(self, value: str, *, max_chars: int) -> str:
        raise NotImplementedError

    @abstractmethod
    def redact_mapping(self, value: Mapping[str, Any], *, max_chars: int) -> dict:
        raise NotImplementedError


class ConservativeContextRedactor(ContextRedactor):
    def redact_text(self, value: str, *, max_chars: int) -> str:
        if max_chars <= 0:
            raise ValueError("Redaction bound must be positive")
        bounded = str(value)[:max_chars]
        return SECRET_ASSIGNMENT.sub(lambda match: f"{match.group(1)}=[REDACTED]", bounded)

    def redact_mapping(self, value: Mapping[str, Any], *, max_chars: int) -> dict:
        result = {}
        remaining = max_chars
        for key, item in value.items():
            name = str(key)
            if SECRET_KEY.search(name):
                result[name] = "[REDACTED]"
                continue
            rendered = self.redact_text(str(item), max_chars=max(1, remaining))
            result[name] = rendered
            remaining -= len(name) + len(rendered)
            if remaining <= 0:
                break
        return result
