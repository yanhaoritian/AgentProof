"""Validation for opaque identifiers that are persisted in domain records.

Human-readable identity data belongs in an external identity provider.  AgentProof
stores only stable opaque references so approval and review rows do not become an
accidental credential or PII sink.
"""

from __future__ import annotations

import re
import uuid

from agentproof.security.redaction import redact_text


_OPAQUE_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_LOWER_HEX = re.compile(r"^[0-9a-f]+$")
_HEX_TO_LETTERS = str.maketrans("0123456789abcdef", "abcdefghijklmnop")


class OpaqueIdentifierError(ValueError):
    """Raised when a persisted identity reference is unsafe or malformed."""


def validate_opaque_identifier(value: str, *, label: str = "identifier") -> str:
    """Return a normalized opaque ID or reject secrets, PII, and display names."""

    candidate = str(value).strip()
    if not _OPAQUE_IDENTIFIER.fullmatch(candidate):
        raise OpaqueIdentifierError(
            f"{label} must be an opaque identifier of at most 200 characters"
        )
    if redact_text(candidate) != candidate:
        raise OpaqueIdentifierError(f"{label} must not contain a credential or PII")
    return candidate


def encode_opaque_machine_hex(value: str) -> str:
    """Encode lowercase hex as a letters-only, full-entropy machine token.

    Internal UUID/SHA text can randomly contain an 11-digit phone-shaped run.
    It must not bypass the conservative PII validator, so generated identifiers
    use a reversible nibble alphabet with no digits instead of weakening that
    validator for browser-supplied values.
    """

    if not isinstance(value, str) or not value or not _LOWER_HEX.fullmatch(value):
        raise ValueError("machine token input must be non-empty lowercase hex")
    return value.translate(_HEX_TO_LETTERS)


def new_opaque_machine_identifier(prefix: str) -> str:
    """Return a PII-safe random identifier for an internal semantic command."""

    normalized_prefix = validate_opaque_identifier(prefix, label="machine ID prefix")
    return validate_opaque_identifier(
        f"{normalized_prefix}-{encode_opaque_machine_hex(uuid.uuid4().hex)}",
        label="machine identifier",
    )


def new_opaque_uuid() -> str:
    """Return a canonical UUID whose textual form passes the public ID policy."""

    for _attempt in range(128):
        candidate = str(uuid.uuid4())
        try:
            return validate_opaque_identifier(candidate, label="machine UUID")
        except OpaqueIdentifierError:
            continue
    raise RuntimeError("could not allocate a PII-safe machine UUID")


__all__ = [
    "OpaqueIdentifierError",
    "encode_opaque_machine_hex",
    "new_opaque_machine_identifier",
    "new_opaque_uuid",
    "validate_opaque_identifier",
]
