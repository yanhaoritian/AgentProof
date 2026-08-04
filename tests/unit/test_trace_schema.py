from __future__ import annotations

import uuid
from copy import deepcopy

import pytest

from agentproof.domain.checksums import canonical_sha256
from agentproof.services.traces import (
    LocatedTraceEvent,
    REDACTED,
    REDACTED_EMAIL,
    REDACTED_PHONE,
    TRACE_EVENT_SCHEMA_VERSION,
    TraceValidationError,
    validate_and_normalize_trace_event,
    validate_trace_sequence,
)


TRACE_ID = uuid.UUID("00000000-0000-0000-0000-000000000101")


def raw_event(
    *,
    seq: int = 1,
    event_id: uuid.UUID | None = None,
    trace_id: uuid.UUID = TRACE_ID,
    span_id: str = "0000000000000001",
    parent_span_id: str | None = None,
    payload: dict[str, object] | None = None,
    case_key: str | None = "case-001",
    external_trace_id: str | None = None,
) -> dict[str, object]:
    selected_payload = payload if payload is not None else {"message": "safe"}
    return {
        "schema_version": TRACE_EVENT_SCHEMA_VERSION,
        "event_id": str(event_id or uuid.uuid4()),
        "trace_id": str(trace_id),
        "case_key": case_key,
        "external_trace_id": external_trace_id,
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "seq": seq,
        "timestamp": "2026-08-05T00:00:00Z",
        "event_type": "tool.request",
        "operation": "execute_tool",
        "name": "search_docs",
        "status": "success",
        "payload": selected_payload,
        "payload_sha256": canonical_sha256(selected_payload),
        "state_before_hash": None,
        "state_after_hash": None,
        "approval_id": None,
        "evidence_refs": [],
        "redaction_applied": False,
    }


def parsed(raw: dict[str, object], *, line: int = 1):
    return validate_and_normalize_trace_event(raw, line=line)


def test_trace_event_recursively_redacts_before_rebinding_payload_hash() -> None:
    payload = {
        "headers": {
            "Authorization": "Bearer sk-proj-abcdefghijklmnop",
            "Cookie": "session=top-secret",
        },
        "api_key": "plain-key",
        "items": [
            {"email": "person@example.com"},
            "联系 person@example.com 或 +86 13800138000",
        ],
        "candidate_html": "<script>alert('keep-as-data')</script>",
    }

    event = parsed(raw_event(payload=payload))

    assert event.payload["headers"] == {"Authorization": REDACTED, "Cookie": REDACTED}
    assert event.payload["api_key"] == REDACTED
    assert event.payload["items"] == [
        {"email": REDACTED},
        f"联系 {REDACTED_EMAIL} 或 {REDACTED_PHONE}",
    ]
    assert event.payload["candidate_html"] == "<script>alert('keep-as-data')</script>"
    assert event.redaction_applied is True
    assert event.payload_sha256 == canonical_sha256(event.payload)
    assert event.payload_sha256 != canonical_sha256(payload)


def test_trace_event_keeps_safe_payload_and_redaction_flag() -> None:
    event = parsed(raw_event(payload={"answer": "普通虚构回答"}))

    assert event.payload == {"answer": "普通虚构回答"}
    assert event.redaction_applied is True
    assert event.payload_sha256 == canonical_sha256(event.payload)


def test_trace_event_rejects_payload_checksum_mismatch_without_echoing_payload() -> None:
    raw = raw_event(payload={"Authorization": "Bearer should-not-appear"})
    raw["payload_sha256"] = "0" * 64

    with pytest.raises(TraceValidationError) as caught:
        parsed(raw, line=7)

    assert caught.value.as_dict() == {
        "line": 7,
        "field": "payload_sha256",
        "reason": "payload checksum does not match canonical payload",
    }
    assert "should-not-appear" not in str(caught.value)


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"schema_version": "agentproof.trace-event.v999"}, "schema_version"),
        ({"unexpected": "field"}, "unexpected"),
        ({"seq": "1"}, "seq"),
        ({"seq": 0}, "seq"),
        ({"timestamp": "2026-08-05T00:00:00"}, "timestamp"),
    ],
)
def test_trace_event_schema_is_strict(change: dict[str, object], field: str) -> None:
    raw = raw_event()
    raw.update(change)

    with pytest.raises(TraceValidationError) as caught:
        parsed(raw, line=3)

    assert caught.value.line == 3
    assert caught.value.field == field


def test_trace_event_requires_replay_alignment_identity() -> None:
    raw = raw_event(case_key=None, external_trace_id=None)

    with pytest.raises(TraceValidationError) as caught:
        parsed(raw)

    assert caught.value.field == "$"
    assert "case_key or external_trace_id" in caught.value.reason


def test_trace_sequence_accepts_parent_seen_earlier_in_same_trace() -> None:
    root = parsed(raw_event(seq=1, span_id="0000000000000001"), line=1)
    child = parsed(
        raw_event(
            seq=2,
            span_id="0000000000000002",
            parent_span_id="0000000000000001",
        ),
        line=2,
    )

    validate_trace_sequence(
        [LocatedTraceEvent(line=1, event=root), LocatedTraceEvent(line=2, event=child)]
    )


def test_trace_sequence_reports_duplicate_sequence_at_source_line() -> None:
    first = parsed(raw_event(seq=4), line=5)
    second = parsed(raw_event(seq=4, span_id="0000000000000002"), line=8)

    with pytest.raises(TraceValidationError) as caught:
        validate_trace_sequence(
            [LocatedTraceEvent(line=5, event=first), LocatedTraceEvent(line=8, event=second)]
        )

    assert caught.value.as_dict() == {
        "line": 8,
        "field": "seq",
        "reason": "duplicate sequence number within trace",
    }


def test_trace_sequence_rejects_regression_and_unknown_parent() -> None:
    later = parsed(raw_event(seq=5), line=1)
    earlier = parsed(raw_event(seq=3, span_id="0000000000000002"), line=2)
    with pytest.raises(TraceValidationError, match="strictly increasing"):
        validate_trace_sequence(
            [LocatedTraceEvent(line=1, event=later), LocatedTraceEvent(line=2, event=earlier)]
        )

    orphan = parsed(
        raw_event(
            seq=6,
            span_id="0000000000000003",
            parent_span_id="ffffffffffffffff",
        ),
        line=9,
    )
    with pytest.raises(TraceValidationError) as caught:
        validate_trace_sequence([LocatedTraceEvent(line=9, event=orphan)])
    assert caught.value.field == "parent_span_id"
    assert caught.value.line == 9


def test_trace_sequence_rejects_duplicate_event_id() -> None:
    repeated_id = uuid.uuid4()
    first_raw = raw_event(seq=1, event_id=repeated_id)
    second_raw = raw_event(seq=2, event_id=repeated_id, span_id="0000000000000002")

    with pytest.raises(TraceValidationError) as caught:
        validate_trace_sequence(
            [
                LocatedTraceEvent(line=1, event=parsed(deepcopy(first_raw), line=1)),
                LocatedTraceEvent(line=2, event=parsed(deepcopy(second_raw), line=2)),
            ]
        )

    assert caught.value.field == "event_id"
    assert caught.value.line == 2
