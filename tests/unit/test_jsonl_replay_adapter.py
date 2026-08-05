from __future__ import annotations

import hashlib
import json
import uuid

import pytest

from agentproof.adapters.targets.jsonl_replay import (
    JSONLReplayAdapter,
    ReplayCaseReference,
    TraceValidationError,
)
from agentproof.adapters.targets.base import DeliveryStatus, TraceEvent as CanonicalTraceEvent
from agentproof.domain.checksums import canonical_sha256
from agentproof.services.traces import TRACE_EVENT_SCHEMA_VERSION


TRACE_ID = uuid.UUID("00000000-0000-0000-0000-000000000201")


def event_dict(
    *,
    seq: int,
    trace_id: uuid.UUID = TRACE_ID,
    span_id: str = "0000000000000001",
    parent_span_id: str | None = None,
    case_key: str | None = "case-a",
    external_trace_id: str | None = None,
    payload: dict[str, object] | None = None,
) -> dict[str, object]:
    selected_payload = payload if payload is not None else {"answer": f"event-{seq}"}
    return {
        "schema_version": TRACE_EVENT_SCHEMA_VERSION,
        "event_id": str(uuid.uuid4()),
        "trace_id": str(trace_id),
        "case_key": case_key,
        "external_trace_id": external_trace_id,
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "seq": seq,
        "timestamp": "2026-08-05T00:00:00+00:00",
        "event_type": "final.answer",
        "operation": "chat",
        "name": "final_answer",
        "status": "success",
        "payload": selected_payload,
        "payload_sha256": canonical_sha256(selected_payload),
        "state_before_hash": None,
        "state_after_hash": None,
        "approval_id": None,
        "evidence_refs": [],
        "redaction_applied": False,
    }


def jsonl_bytes(*events: dict[str, object]) -> bytes:
    return (
        "\n".join(
            json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            for event in events
        )
        + "\n"
    ).encode("utf-8")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_replay_aligns_by_case_key_or_external_trace_id_without_network() -> None:
    second_trace_id = uuid.UUID("00000000-0000-0000-0000-000000000202")
    data = jsonl_bytes(
        event_dict(
            seq=1,
            case_key="case-a",
            payload={
                "answer": "离线回答",
                "html": "<img src=x onerror=alert(1)>",
                "model": "synthetic-replay-model",
                "usage": {"input_tokens": 2, "output_tokens": 3, "cost_units": 0},
            },
        ),
        event_dict(
            seq=1,
            trace_id=second_trace_id,
            case_key=None,
            external_trace_id="external-b",
        ),
    )

    result = JSONLReplayAdapter().load_bytes(
        data,
        expected_sha256=digest(data),
        golden_cases=[
            ReplayCaseReference("case-a"),
            ReplayCaseReference("case-b", external_trace_id="external-b"),
        ],
    )

    assert result.file_sha256 == digest(data)
    assert len(result.events) == 2
    assert result.events_for_case("case-a")[0].payload["html"] == (
        "<img src=x onerror=alert(1)>"
    )
    assert result.events_for_case("case-b")[0].external_trace_id == "external-b"
    assert result.events_for_case("missing") == ()

    canonical = result.canonical_events_for_case("case-a")
    assert isinstance(canonical[0], CanonicalTraceEvent)
    invocation = result.to_invocation_result("case-a")
    assert invocation.final_text == "离线回答"
    assert invocation.delivery_status is DeliveryStatus.REPLAYED
    assert invocation.usage.total_tokens == 5
    assert invocation.model == "synthetic-replay-model"
    assert invocation.raw_response_bytes == b""


def test_replay_does_not_invent_missing_usage() -> None:
    data = jsonl_bytes(event_dict(seq=1, payload={"answer": "offline"}))

    result = JSONLReplayAdapter().load_bytes(
        data,
        expected_sha256=digest(data),
        golden_cases=["case-a"],
    )

    invocation = result.to_invocation_result("case-a")
    assert invocation.usage.total_tokens is None
    assert invocation.usage.model_dump(mode="json", exclude_none=True) == {}
    assert invocation.latency_ms is None


@pytest.mark.parametrize("invalid", [True, -1, 1.5, "1"])
def test_replay_rejects_invalid_usage_with_source_location(invalid: object) -> None:
    data = jsonl_bytes(
        event_dict(
            seq=1,
            payload={"answer": "offline", "usage": {"input_tokens": invalid}},
        )
    )

    with pytest.raises(TraceValidationError) as caught:
        JSONLReplayAdapter().load_bytes(
            data,
            expected_sha256=digest(data),
            golden_cases=["case-a"],
        )

    assert caught.value.line == 1
    assert caught.value.field == "payload.usage.input_tokens"


def test_replay_sanitizes_payload_and_rebinds_hash() -> None:
    data = jsonl_bytes(
        event_dict(
            seq=1,
            payload={"nested": [{"Authorization": "Bearer sk-proj-abcdefghijklmnop"}]},
        )
    )

    result = JSONLReplayAdapter().load_bytes(
        data,
        expected_sha256=digest(data),
        golden_cases=["case-a"],
    )

    event = result.events[0]
    assert event.payload == {"nested": [{"Authorization": "[REDACTED]"}]}
    assert event.redaction_applied is True
    assert event.payload_sha256 == canonical_sha256(event.payload)


def test_replay_rejects_file_checksum_and_file_size_with_file_location() -> None:
    data = jsonl_bytes(event_dict(seq=1))
    with pytest.raises(TraceValidationError) as checksum_error:
        JSONLReplayAdapter().load_bytes(
            data,
            expected_sha256="0" * 64,
            golden_cases=["case-a"],
        )
    assert checksum_error.value.as_dict() == {
        "line": 0,
        "field": "file_sha256",
        "reason": "JSONL file checksum does not match",
    }

    with pytest.raises(TraceValidationError) as size_error:
        JSONLReplayAdapter(max_file_bytes=len(data) - 1).load_bytes(
            data,
            expected_sha256=digest(data),
            golden_cases=["case-a"],
        )
    assert size_error.value.line == 0
    assert size_error.value.field == "file"


def test_replay_rejects_oversized_and_blank_lines_at_exact_line() -> None:
    data = jsonl_bytes(event_dict(seq=1))
    with pytest.raises(TraceValidationError) as oversized:
        JSONLReplayAdapter(max_line_bytes=len(data) - 1).load_bytes(
            data,
            expected_sha256=digest(data),
            golden_cases=["case-a"],
        )
    assert oversized.value.line == 1
    assert oversized.value.field == "$"

    blank = data + b"\n"
    with pytest.raises(TraceValidationError) as blank_error:
        JSONLReplayAdapter().load_bytes(
            blank,
            expected_sha256=digest(blank),
            golden_cases=["case-a"],
        )
    assert blank_error.value.line == 2
    assert "blank" in blank_error.value.reason


def test_replay_json_and_schema_errors_report_line_field_reason() -> None:
    valid = jsonl_bytes(event_dict(seq=1)).rstrip(b"\n")
    invalid_json = valid + b"\n{" + b"\n"
    with pytest.raises(TraceValidationError) as json_error:
        JSONLReplayAdapter().load_bytes(
            invalid_json,
            expected_sha256=digest(invalid_json),
            golden_cases=["case-a"],
        )
    assert json_error.value.line == 2
    assert json_error.value.field == "$"
    assert "column" in json_error.value.reason

    invalid_schema_event = event_dict(seq=2)
    invalid_schema_event["event_type"] = "unknown.event"
    invalid_schema = jsonl_bytes(event_dict(seq=1), invalid_schema_event)
    with pytest.raises(TraceValidationError) as schema_error:
        JSONLReplayAdapter().load_bytes(
            invalid_schema,
            expected_sha256=digest(invalid_schema),
            golden_cases=["case-a"],
        )
    assert schema_error.value.line == 2
    assert schema_error.value.field == "event_type"


def test_replay_enforces_shared_trace_event_contract() -> None:
    approval = event_dict(seq=1)
    approval["event_type"] = "approval.request"
    approval["approval_id"] = None
    data = jsonl_bytes(approval)

    with pytest.raises(TraceValidationError) as caught:
        JSONLReplayAdapter().load_bytes(
            data,
            expected_sha256=digest(data),
            golden_cases=["case-a"],
        )

    assert caught.value.line == 1
    assert "approval events require approval_id" in caught.value.reason


def test_replay_rejects_duplicate_seq_and_parent_gap() -> None:
    duplicate = jsonl_bytes(
        event_dict(seq=1),
        event_dict(seq=1, span_id="0000000000000002"),
    )
    with pytest.raises(TraceValidationError) as duplicate_error:
        JSONLReplayAdapter().load_bytes(
            duplicate,
            expected_sha256=digest(duplicate),
            golden_cases=["case-a"],
        )
    assert duplicate_error.value.line == 2
    assert duplicate_error.value.field == "seq"

    orphan = jsonl_bytes(
        event_dict(
            seq=1,
            span_id="0000000000000002",
            parent_span_id="0000000000000001",
        )
    )
    with pytest.raises(TraceValidationError) as parent_error:
        JSONLReplayAdapter().load_bytes(
            orphan,
            expected_sha256=digest(orphan),
            golden_cases=["case-a"],
        )
    assert parent_error.value.line == 1
    assert parent_error.value.field == "parent_span_id"


def test_replay_rejects_unknown_or_conflicting_alignment() -> None:
    unknown = jsonl_bytes(event_dict(seq=1, case_key="not-a-golden-case"))
    with pytest.raises(TraceValidationError) as unknown_error:
        JSONLReplayAdapter().load_bytes(
            unknown,
            expected_sha256=digest(unknown),
            golden_cases=["case-a"],
        )
    assert unknown_error.value.line == 1
    assert unknown_error.value.field == "case_key"

    conflict = jsonl_bytes(
        event_dict(seq=1, case_key="case-a", external_trace_id="external-b")
    )
    with pytest.raises(TraceValidationError) as conflict_error:
        JSONLReplayAdapter().load_bytes(
            conflict,
            expected_sha256=digest(conflict),
            golden_cases=[
                ReplayCaseReference("case-a"),
                ReplayCaseReference("case-b", external_trace_id="external-b"),
            ],
        )
    assert conflict_error.value.field == "external_trace_id"
    assert "different Golden Cases" in conflict_error.value.reason


def test_replay_rejects_one_trace_aligned_to_multiple_cases() -> None:
    data = jsonl_bytes(
        event_dict(seq=1, case_key="case-a"),
        event_dict(seq=2, case_key="case-b", span_id="0000000000000002"),
    )

    with pytest.raises(TraceValidationError) as caught:
        JSONLReplayAdapter().load_bytes(
            data,
            expected_sha256=digest(data),
            golden_cases=["case-a", "case-b"],
        )

    assert caught.value.line == 2
    assert caught.value.field == "case_key"
    assert "multiple Golden Cases" in caught.value.reason
