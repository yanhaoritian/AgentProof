"""Validation for opaque identifiers that are persisted in domain records.

Human-readable identity data belongs in an external identity provider.  AgentProof
stores only stable opaque references so approval and review rows do not become an
accidental credential or PII sink.
"""

from __future__ import annotations

import re

from agentproof.security.redaction import redact_text


_OPAQUE_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")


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


__all__ = ["OpaqueIdentifierError", "validate_opaque_identifier"]
