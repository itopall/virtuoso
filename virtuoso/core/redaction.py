"""Explicit bounded-context redaction port for advisory integrations."""

import re
from abc import ABC, abstractmethod
from typing import Any, Mapping


SECRET_KEY = re.compile(
    r"(?:api[_-]?(?:key|token)|token|password|passwd|secret|credential|private[_-]?key)",
    re.IGNORECASE,
)
# The secret word may carry an environment-style prefix (ANTHROPIC_API_KEY,
# CLAUDE_CODE_OAUTH_TOKEN) but must end the name, so counters such as
# ``input_tokens=12`` stay readable. A quote may close a JSON-style key.
SECRET_ASSIGNMENT = re.compile(
    r"(?im)(?<![A-Za-z0-9_])([A-Za-z0-9_]*?"
    r"(?:api[_-]?(?:key|token)|token|password|passwd|secret|credential|private[_-]?key))"
    # A quoted value is consumed whole, so "correct horse battery" does not
    # leave its later words behind.
    r"[\"']?\s*[:=]\s*(?:\"[^\"\n]*|'[^'\n]*|([^\s,;\"']+))"
)
BEARER_TOKEN = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/-]{8,}={0,2}")
# Any credential in an Authorization header (Basic, Digest, Token, bare value).
AUTHORIZATION_HEADER = re.compile(
    r"(?im)\b((?:proxy-)?authorization[\"']?\s*[:=]\s*[\"']?)"
    r"(?:(basic|bearer|digest|negotiate|token)\s+)?[^\s,;\"']+"
)
URL_USERINFO = re.compile(r"(?i)(https?://)[^/@\s:]+(?::[^/@\s]*)?@")
KNOWN_TOKEN = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|sk-[A-Za-z0-9_-]{16,})\b"
)
# Telegram bot token "<bot id>:<secret>", bare or inside an API URL (".../bot<token>/").
TELEGRAM_BOT_TOKEN = re.compile(r"(?:(?<=bot)|\b)\d{6,12}:[A-Za-z0-9_-]{30,}")
# PEM private key: a whole block, a block cut off by the length bound, or the
# tail of a block whose BEGIN line fell outside a log tail.
PEM_PRIVATE_KEY = re.compile(
    r"-----BEGIN ([A-Z0-9 ]*)PRIVATE KEY-----.*?(?:-----END \1PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
PEM_ORPHAN_END = re.compile(r"\A.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.DOTALL)
PEM_REDACTED = "[REDACTED PRIVATE KEY]"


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
        bounded = PEM_PRIVATE_KEY.sub(PEM_REDACTED, bounded)
        bounded = PEM_ORPHAN_END.sub(PEM_REDACTED, bounded)
        bounded = AUTHORIZATION_HEADER.sub(
            lambda match: match.group(1)
            + (f"{match.group(2)} " if match.group(2) else "")
            + "[REDACTED]",
            bounded,
        )
        bounded = SECRET_ASSIGNMENT.sub(
            lambda match: f"{match.group(1)}=[REDACTED]", bounded
        )
        bounded = BEARER_TOKEN.sub(lambda match: f"{match.group(1)} [REDACTED]", bounded)
        bounded = TELEGRAM_BOT_TOKEN.sub("[REDACTED]", bounded)
        bounded = URL_USERINFO.sub(r"\1[REDACTED]@", bounded)
        return KNOWN_TOKEN.sub("[REDACTED]", bounded)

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

    def redact_structure(self, value: Any, *, max_string_chars: int) -> Any:
        """Redact nested JSON-like data without flattening its plan structure."""
        if isinstance(value, Mapping):
            return {
                str(key): (
                    "[REDACTED]"
                    if SECRET_KEY.search(str(key))
                    else self.redact_structure(
                        item, max_string_chars=max_string_chars,
                    )
                )
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [
                self.redact_structure(item, max_string_chars=max_string_chars)
                for item in value
            ]
        if isinstance(value, str):
            return self.redact_text(value, max_chars=max_string_chars)
        return value
