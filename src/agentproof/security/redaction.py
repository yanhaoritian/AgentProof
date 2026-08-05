"""Small, deterministic redaction helpers for logs and safe error details.

These helpers intentionally favour hiding too much over leaking a credential. They
are not a substitute for keeping raw target responses out of logs in the first
place.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any


REDACTED = "[REDACTED]"
REDACTED_EMAIL = "[REDACTED_EMAIL]"
REDACTED_PHONE = "[REDACTED_PHONE]"

_SENSITIVE_KEY = re.compile(
    r"(?:^|[-_])(?:authorization|cookie|set-cookie|api[-_]?key|access[-_]?token|"
    r"refresh[-_]?token|id[-_]?token|session[-_]?token|token|secret|client[-_]?secret|"
    r"password|passwd|credential|private[-_]?key)(?:$|[-_])",
    re.IGNORECASE,
)
_HEADER_CREDENTIAL = re.compile(
    r"(?im)\b(authorization|proxy-authorization|cookie|set-cookie)\s*[:=]\s*[^\r\n]+"
)
_NAMED_CREDENTIAL = re.compile(
    r"(?i)\b(api[-_]?key|access[-_]?token|refresh[-_]?token|id[-_]?token|"
    r"auth[-_]?token|session[-_]?token|token|client[-_]?secret|secret|password|passwd)"
    r"(\s*[:=]\s*)([^\s,;&]+)"
)
_BEARER_TOKEN = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_OPENAI_STYLE_KEY = re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{8,}\b")
_GOOGLE_API_KEY = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")
_AWS_ACCESS_KEY = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_GITHUB_TOKEN = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
)
_SLACK_TOKEN = re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----.*?"
    r"-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
    re.DOTALL,
)
_EMAIL = re.compile(r"(?i)(?<![\w.+-])[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}(?![\w.-])")
_CN_PHONE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)")
_INTERNATIONAL_PHONE = re.compile(r"(?<!\w)\+\d{1,3}(?:[-. ]?\d){7,14}(?!\d)")


def is_sensitive_name(name: str) -> bool:
    """Return whether a mapping/header name conventionally carries a secret."""

    return bool(_SENSITIVE_KEY.search(name.strip()))


def redact_text(value: str) -> str:
    """Redact common credential representations without returning their value."""

    redacted = _HEADER_CREDENTIAL.sub(lambda match: f"{match.group(1)}: {REDACTED}", value)
    redacted = _NAMED_CREDENTIAL.sub(
        lambda match: f"{match.group(1)}{match.group(2)}{REDACTED}", redacted
    )
    redacted = _BEARER_TOKEN.sub(f"Bearer {REDACTED}", redacted)
    redacted = _OPENAI_STYLE_KEY.sub(REDACTED, redacted)
    redacted = _GOOGLE_API_KEY.sub(REDACTED, redacted)
    redacted = _AWS_ACCESS_KEY.sub(REDACTED, redacted)
    redacted = _GITHUB_TOKEN.sub(REDACTED, redacted)
    redacted = _SLACK_TOKEN.sub(REDACTED, redacted)
    redacted = _JWT.sub(REDACTED, redacted)
    redacted = _PRIVATE_KEY.sub(REDACTED, redacted)
    redacted = _EMAIL.sub(REDACTED_EMAIL, redacted)
    redacted = _CN_PHONE.sub(REDACTED_PHONE, redacted)
    return _INTERNATIONAL_PHONE.sub(REDACTED_PHONE, redacted)


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Copy headers while removing credentials and suspicious token-like values."""

    return {
        str(name): REDACTED if is_sensitive_name(str(name)) else redact_text(str(value))
        for name, value in headers.items()
    }


def redact_value(value: Any) -> Any:
    """Recursively redact a JSON-like value for audit/log presentation."""

    if isinstance(value, Mapping):
        redacted: dict[str, Any] = {}
        for key, item in value.items():
            original_key = str(key)
            safe_key = redact_text(original_key)
            redacted[safe_key] = (
                REDACTED if is_sensitive_name(original_key) else redact_value(item)
            )
        return redacted
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [redact_value(item) for item in value]
    return value
