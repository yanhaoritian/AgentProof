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

_SENSITIVE_KEY = re.compile(
    r"(?:^|[-_])(?:authorization|cookie|set-cookie|api[-_]?key|access[-_]?token|"
    r"refresh[-_]?token|secret|password|passwd|credential)(?:$|[-_])",
    re.IGNORECASE,
)
_HEADER_CREDENTIAL = re.compile(
    r"(?im)\b(authorization|proxy-authorization|cookie|set-cookie)\s*[:=]\s*[^\r\n]+"
)
_NAMED_CREDENTIAL = re.compile(
    r"(?i)\b(api[-_]?key|access[-_]?token|refresh[-_]?token|secret|password)"
    r"(\s*[:=]\s*)([^\s,;&]+)"
)
_BEARER_TOKEN = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_OPENAI_STYLE_KEY = re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{8,}\b")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")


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
    return _JWT.sub(REDACTED, redacted)


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Copy headers while removing credentials and suspicious token-like values."""

    return {
        str(name): REDACTED if is_sensitive_name(str(name)) else redact_text(str(value))
        for name, value in headers.items()
    }


def redact_value(value: Any) -> Any:
    """Recursively redact a JSON-like value for audit/log presentation."""

    if isinstance(value, Mapping):
        return {
            str(key): REDACTED if is_sensitive_name(str(key)) else redact_value(item)
            for key, item in value.items()
        }
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [redact_value(item) for item in value]
    return value
