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
# Catch word-boundary and non-letter-adjacent bearer tokens (case-insensitive),
# plus letter-adjacent "Bearer"/"BEARER" (not all-caps compounds like NONBEARER).
BEARER_TOKEN = re.compile(
    r"((?<![A-Za-z])(?i:bearer)|(?<![A-Z])(?:Bearer|BEARER))"
    r"\s+[A-Za-z0-9._~+/-]{8,}={0,2}"
)
# Any credential in an Authorization header (Basic, Digest, Token, bare value).
# Preserves group(1) (header + separator) and group(2) (optional scheme).
AUTHORIZATION_HEADER = re.compile(
    r"(?m)((?:(?<![A-Za-z])(?i:(?:proxy-)?authorization)"
    r"|(?<![A-Z])(?:(?:Proxy-)?Authorization|(?:PROXY-)?AUTHORIZATION))"
    r"[\"']?\s*[:=]\s*[\"']?)"
    r"(?:(?i:(basic|bearer|digest|negotiate|token))\s+)?[^\s,;\"']+"
)
URL_USERINFO = re.compile(r"(?i)(https?://)[^/@\s:]+(?::[^/@\s]*)?@")
# No trailing \b so underscore/Unicode-word tails still redact; letter-adjacent
# GitHub tokens require mixed case + digit (avoiding lowercase prose like deghp_...);
# letter-adjacent sk- stays closed to avoid kebab-case words like risk-assessment-...
KNOWN_TOKEN = re.compile(
    r"(?:(?<![A-Za-z])gh[pousr]_[A-Za-z0-9]{20,}"
    r"|gh[pousr]_(?=[A-Za-z0-9]*[0-9])(?=[A-Za-z0-9]*[A-Z])[A-Za-z0-9]{20,}"
    r"|(?<![A-Za-z])github_pat_[A-Za-z0-9_]{20,}"
    r"|github_pat_(?=[A-Za-z0-9_]*[0-9])(?=[A-Za-z0-9_]*[A-Z])[A-Za-z0-9_]{20,}"
    r"|(?<![A-Za-z])sk-[A-Za-z0-9_-]{16,})"
)
# Telegram bot token "<bot id>:<secret>", bare, in a URL, or letter/underscore-adjacent;
# (?<!\d) prevents matching inside longer 13+ digit numbers or hashes.
TELEGRAM_BOT_TOKEN = re.compile(r"(?<!\d)\d{6,12}:[A-Za-z0-9_-]{30,}")
# PEM private key: a whole block, a block cut off by the length bound, or the
# tail of a block whose BEGIN line fell outside a log tail.
PEM_PRIVATE_KEY = re.compile(
    r"-----BEGIN ([A-Z0-9 ]*)PRIVATE KEY-----.*?(?:-----END \1PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
PEM_ORPHAN_END = re.compile(r"\A.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.DOTALL)
PEM_REDACTED = "[REDACTED PRIVATE KEY]"
# Text scanned past the bound so a secret crossing it is seen whole (#72). It
# also caps the cost of redacting unbounded input such as agent stdout.
REDACTION_OVERSCAN_CHARS = 4096


def _redact_all(text: str) -> str:
    """Apply every pattern to the whole text, without bounding it."""
    text = PEM_PRIVATE_KEY.sub(PEM_REDACTED, text)
    text = PEM_ORPHAN_END.sub(PEM_REDACTED, text)
    text = AUTHORIZATION_HEADER.sub(
        lambda match: match.group(1)
        + (f"{match.group(2)} " if match.group(2) else "")
        + "[REDACTED]",
        text,
    )
    text = SECRET_ASSIGNMENT.sub(
        lambda match: f"{match.group(1)}=[REDACTED]", text
    )
    text = BEARER_TOKEN.sub(lambda match: f"{match.group(1)} [REDACTED]", text)
    text = TELEGRAM_BOT_TOKEN.sub("[REDACTED]", text)
    text = URL_USERINFO.sub(r"\1[REDACTED]@", text)
    return KNOWN_TOKEN.sub("[REDACTED]", text)


class ContextRedactor(ABC):
    @abstractmethod
    def redact_text(self, value: str, *, max_chars: int) -> str:
        raise NotImplementedError

    @abstractmethod
    def redact_mapping(self, value: Mapping[str, Any], *, max_chars: int) -> dict:
        raise NotImplementedError


class ConservativeContextRedactor(ContextRedactor):
    def redact_text(self, value: str, *, max_chars: int) -> str:
        """Redact first, then bound (#72).

        Text within ``max_chars`` is redacted whole and never cut, so the output
        may be longer than the input. Longer text is redacted over a window of
        ``max_chars + REDACTION_OVERSCAN_CHARS`` and then cut to ``max_chars``.
        """
        if max_chars <= 0:
            raise ValueError("Redaction bound must be positive")
        text = str(value)
        if len(text) <= max_chars:
            return _redact_all(text)
        window = text[: max_chars + REDACTION_OVERSCAN_CHARS]
        redacted = _redact_all(window)
        if len(text) > len(window):
            # Fail closed: a secret cut at the window end matches no pattern and
            # ends the redacted text; earlier markers may have shortened the text
            # enough to pull it inside the bound, so the tail is dropped.
            redacted = redacted[: max(0, len(redacted) - REDACTION_OVERSCAN_CHARS)]
        return redacted[:max_chars]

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
