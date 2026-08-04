"""Canonical Trace Event validation and pre-persistence redaction.

The functions in this module are deliberately independent from SQLAlchemy and
the target adapters.  A Trace is untrusted input until it has passed this
module: sensitive payload values are removed, the payload checksum is rebound
to the redacted canonical JSON, and cross-event ordering is validated.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from hmac import compare_digest
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from agentproof.domain.checksums import canonical_sha256


TRACE_EVENT_SCHEMA_VERSION = "agentproof.trace-event.v1"
REDACTED = "[REDACTED]"
REDACTED_EMAIL = "[REDACTED_EMAIL]"
REDACTED_PHONE = "[REDACTED_PHONE]"

TraceEventType = Literal[
    "case.input",
    "target.request",
    "target.response",
    "retrieval.result",
    "tool.request",
    "tool.response",
    "approval.request",
    "approval.result",
    "state.write",
    "model.output",
    "final.answer",
    "checker.result",
    "judge.result",
    "diagnosis.result",
    "error",
]

SpanId = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{16}$")]
Sha256 = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]


class TraceEvent(BaseModel):
    """Stable internal P0 Trace Event schema.

    ``case_key`` and ``external_trace_id`` are replay-correlation metadata.
    At least one is required so a JSONL event cannot silently become orphaned.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[TRACE_EVENT_SCHEMA_VERSION]
    event_id: uuid.UUID
    trace_id: uuid.UUID
    case_key: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=160)] | None = None
    external_trace_id: Annotated[
        str, StringConstraints(strict=True, min_length=1, max_length=300)
    ] | None = None
    span_id: SpanId
    parent_span_id: SpanId | None
    seq: Annotated[int, Field(strict=True, ge=1)]
    timestamp: datetime
    event_type: TraceEventType
    operation: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200)]
    name: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200)]
    status: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=100)]
    payload: dict[str, JsonValue]
    payload_sha256: Sha256
    state_before_hash: Sha256 | None
    state_after_hash: Sha256 | None
    approval_id: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200)] | None
    evidence_refs: Annotated[
        list[Annotated[str, StringConstraints(strict=True, min_length=1, max_length=500)]],
        Field(max_length=100),
    ]
    redaction_applied: Annotated[bool, Field(strict=True)]

    @field_validator("timestamp")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamp must include a timezone offset")
        return value

    @field_validator("case_key", "external_trace_id", "operation", "name", "status")
    @classmethod
    def reject_whitespace_only(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("value must not be blank")
        return value

    @model_validator(mode="after")
    def require_replay_alignment_key(self) -> "TraceEvent":
        if self.case_key is None and self.external_trace_id is None:
            raise ValueError("case_key or external_trace_id is required")
        return self


@dataclass(frozen=True, slots=True)
class TraceValidationIssue:
    """A safe, serializable error location for JSONL/API responses."""

    line: int
    field: str
    reason: str

    def as_dict(self) -> dict[str, int | str]:
        return {"line": self.line, "field": self.field, "reason": self.reason}


class TraceValidationError(ValueError):
    """Raised at the first invalid event without embedding untrusted content."""

    def __init__(self, *, line: int, field: str, reason: str) -> None:
        self.issue = TraceValidationIssue(line=line, field=field, reason=reason)
        self.line = line
        self.field = field
        self.reason = reason
        super().__init__(f"line {line}, field {field}: {reason}")

    def as_dict(self) -> dict[str, int | str]:
        return self.issue.as_dict()


@dataclass(frozen=True, slots=True)
class LocatedTraceEvent:
    line: int
    event: TraceEvent


_SENSITIVE_KEYS = frozenset(
    {
        "authorization",
        "proxyauthorization",
        "cookie",
        "setcookie",
        "apikey",
        "xapikey",
        "token",
        "authtoken",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "sessiontoken",
        "secret",
        "clientsecret",
        "password",
        "passwd",
        "email",
        "emailaddress",
        "phone",
        "phonenumber",
        "mobile",
        "telephone",
    }
)

_AUTHORIZATION_RE = re.compile(
    r"(?i)\b(authorization|proxy-authorization)(\s*[:=]\s*)"
    r"(?:(?:bearer|basic)\s+)?[^\s,;]+"
)
_COOKIE_RE = re.compile(r"(?i)\b(cookie|set-cookie)(\s*[:=]\s*)[^\r\n]+")
_LABELLED_SECRET_RE = re.compile(
    r"(?i)\b(api[ _-]?key|access[ _-]?token|refresh[ _-]?token|id[ _-]?token|"
    r"auth[ _-]?token|client[ _-]?secret|password|passwd|secret)"
    r"(\s*[:=]\s*)(?:bearer\s+)?[^\s,;]+"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")
_OPENAI_KEY_RE = re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{12,}\b")
_GOOGLE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b"
)
_EMAIL_RE = re.compile(r"(?i)(?<![\w.+-])[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}(?![\w.-])")
_CN_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)")
_INTERNATIONAL_PHONE_RE = re.compile(r"(?<!\w)\+\d{1,3}(?:[-. ]?\d){7,14}(?!\d)")


def _normalized_key(key: str) -> str:
    return "".join(character for character in key.casefold() if character.isalnum())


def redact_text(value: str) -> str:
    """Redact common credentials and PII while leaving unrelated HTML intact."""

    redacted = _AUTHORIZATION_RE.sub(lambda match: f"{match.group(1)}{match.group(2)}{REDACTED}", value)
    redacted = _COOKIE_RE.sub(lambda match: f"{match.group(1)}{match.group(2)}{REDACTED}", redacted)
    redacted = _LABELLED_SECRET_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}{REDACTED}", redacted
    )
    redacted = _BEARER_RE.sub(REDACTED, redacted)
    redacted = _OPENAI_KEY_RE.sub(REDACTED, redacted)
    redacted = _GOOGLE_KEY_RE.sub(REDACTED, redacted)
    redacted = _JWT_RE.sub(REDACTED, redacted)
    redacted = _EMAIL_RE.sub(REDACTED_EMAIL, redacted)
    redacted = _CN_PHONE_RE.sub(REDACTED_PHONE, redacted)
    return _INTERNATIONAL_PHONE_RE.sub(REDACTED_PHONE, redacted)


def redact_sensitive_data(value: JsonValue) -> tuple[JsonValue, bool]:
    """Return a recursively redacted JSON value and whether redaction occurred."""

    if isinstance(value, dict):
        result: dict[str, JsonValue] = {}
        changed = False
        for key, child in value.items():
            if _normalized_key(key) in _SENSITIVE_KEYS:
                result[key] = REDACTED
                changed = True
                continue
            safe_child, child_changed = redact_sensitive_data(child)
            result[key] = safe_child
            changed = changed or child_changed
        return result, changed

    if isinstance(value, list):
        result_list: list[JsonValue] = []
        changed = False
        for child in value:
            safe_child, child_changed = redact_sensitive_data(child)
            result_list.append(safe_child)
            changed = changed or child_changed
        return result_list, changed

    if isinstance(value, str):
        redacted = redact_text(value)
        return redacted, redacted != value

    return value, False


def validate_and_normalize_trace_event(
    raw_event: Mapping[str, Any],
    *,
    line: int,
) -> TraceEvent:
    """Validate one event, redact its payload, and bind hash to safe content.

    An imported source may checksum either its raw payload or an already
    redacted payload.  In both cases the returned event always contains only
    the redacted payload and its canonical SHA-256.
    """

    normalized = dict(raw_event)
    payload = normalized.get("payload")
    if isinstance(payload, dict):
        safe_payload, _ = redact_sensitive_data(payload)
        assert isinstance(safe_payload, dict)
        safe_hash = canonical_sha256(safe_payload)
        raw_hash = canonical_sha256(payload)
        submitted_hash = normalized.get("payload_sha256")
        if isinstance(submitted_hash, str) and re.fullmatch(r"[0-9a-f]{64}", submitted_hash):
            if not (
                compare_digest(submitted_hash, raw_hash)
                or compare_digest(submitted_hash, safe_hash)
            ):
                raise TraceValidationError(
                    line=line,
                    field="payload_sha256",
                    reason="payload checksum does not match canonical payload",
                )
            normalized["payload_sha256"] = safe_hash
        normalized["payload"] = safe_payload
        submitted_redaction_flag = normalized.get("redaction_applied")
        if isinstance(submitted_redaction_flag, bool):
            # This flag records that the redaction pipeline ran before the
            # event became trusted, not merely that a match was found.
            normalized["redaction_applied"] = True

    try:
        return TraceEvent.model_validate(normalized)
    except ValidationError as exc:
        first_error = exc.errors(include_url=False, include_input=False)[0]
        location = first_error.get("loc", ())
        field = ".".join(str(item) for item in location) if location else "$"
        raise TraceValidationError(
            line=line,
            field=field,
            reason=str(first_error.get("msg", "invalid trace event")),
        ) from exc


def validate_trace_sequence(events: Sequence[LocatedTraceEvent]) -> None:
    """Validate per-trace sequence, identity, and parent-span invariants."""

    last_sequence: dict[uuid.UUID, int] = {}
    seen_sequences: set[tuple[uuid.UUID, int]] = set()
    seen_event_ids: set[uuid.UUID] = set()
    seen_spans: dict[uuid.UUID, set[str]] = {}
    previous_timestamps: dict[uuid.UUID, datetime] = {}

    for located in events:
        event = located.event
        sequence_key = (event.trace_id, event.seq)
        if sequence_key in seen_sequences:
            raise TraceValidationError(
                line=located.line,
                field="seq",
                reason="duplicate sequence number within trace",
            )
        previous_sequence = last_sequence.get(event.trace_id)
        if previous_sequence is not None and event.seq <= previous_sequence:
            raise TraceValidationError(
                line=located.line,
                field="seq",
                reason="sequence number must be strictly increasing within trace",
            )
        if event.event_id in seen_event_ids:
            raise TraceValidationError(
                line=located.line,
                field="event_id",
                reason="duplicate event_id",
            )

        trace_spans = seen_spans.setdefault(event.trace_id, set())
        if event.span_id in trace_spans:
            raise TraceValidationError(
                line=located.line,
                field="span_id",
                reason="duplicate span_id within trace",
            )
        if event.parent_span_id == event.span_id:
            raise TraceValidationError(
                line=located.line,
                field="parent_span_id",
                reason="span cannot be its own parent",
            )
        if event.parent_span_id is not None and event.parent_span_id not in trace_spans:
            raise TraceValidationError(
                line=located.line,
                field="parent_span_id",
                reason="parent span must appear earlier in the same trace",
            )
        if trace_spans and event.parent_span_id is None:
            raise TraceValidationError(
                line=located.line,
                field="parent_span_id",
                reason="only the first event may be the trace root",
            )

        previous_timestamp = previous_timestamps.get(event.trace_id)
        if previous_timestamp is not None and event.timestamp < previous_timestamp:
            raise TraceValidationError(
                line=located.line,
                field="timestamp",
                reason="timestamp must be monotonically increasing within trace",
            )

        seen_sequences.add(sequence_key)
        seen_event_ids.add(event.event_id)
        trace_spans.add(event.span_id)
        last_sequence[event.trace_id] = event.seq
        previous_timestamps[event.trace_id] = event.timestamp


__all__ = [
    "LocatedTraceEvent",
    "REDACTED",
    "REDACTED_EMAIL",
    "REDACTED_PHONE",
    "TRACE_EVENT_SCHEMA_VERSION",
    "TraceEvent",
    "TraceValidationError",
    "TraceValidationIssue",
    "redact_sensitive_data",
    "redact_text",
    "validate_and_normalize_trace_event",
    "validate_trace_sequence",
]
