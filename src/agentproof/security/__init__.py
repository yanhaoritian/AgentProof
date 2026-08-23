"""Security primitives shared by target adapters and control-plane validation."""

from agentproof.security.identifiers import (
    OpaqueIdentifierError,
    encode_opaque_machine_hex,
    new_opaque_machine_identifier,
    new_opaque_uuid,
    validate_opaque_identifier,
)
from agentproof.security.redaction import (
    REDACTED,
    REDACTED_EMAIL,
    REDACTED_PHONE,
    redact_headers,
    redact_text,
    redact_value,
)
from agentproof.security.ssrf import (
    HeaderValidationError,
    SSRFValidationError,
    TargetUrlPolicy,
    ValidatedTargetUrl,
    validate_credential_header_name,
    validate_credential_headers,
    validate_request_headers,
    validate_target_url,
)

__all__ = [
    "HeaderValidationError",
    "OpaqueIdentifierError",
    "REDACTED",
    "REDACTED_EMAIL",
    "REDACTED_PHONE",
    "SSRFValidationError",
    "TargetUrlPolicy",
    "ValidatedTargetUrl",
    "encode_opaque_machine_hex",
    "new_opaque_machine_identifier",
    "new_opaque_uuid",
    "redact_headers",
    "redact_text",
    "redact_value",
    "validate_credential_header_name",
    "validate_credential_headers",
    "validate_opaque_identifier",
    "validate_request_headers",
    "validate_target_url",
]
