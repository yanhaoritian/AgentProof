from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

from agentproof.adapters.targets.base import (
    Citation,
    DeliveryStatus,
    InvocationResult,
    RetrievedDocument,
    ToolCall,
    TraceEvent,
    TraceEventType,
    Usage,
    payload_sha256,
)
from agentproof.application.runner_processor import _redact_exact_text, _sanitize_result


def test_active_target_secret_is_exactly_redacted_from_every_persisted_surface() -> None:
    secret = "opaque-credential-value-12345"
    trace_payload = {"ordinary": secret}
    result = InvocationResult(
        final_text=f"echo {secret}",
        structured_output={"ordinary": [secret]},
        citations=[Citation(doc_id=secret, chunk_id="chunk", page=1)],
        tool_calls=[
            ToolCall(
                call_id="call-1",
                name="search_docs",
                arguments={"ordinary": secret},
                status="success",
            )
        ],
        retrieved_documents=[
            RetrievedDocument(
                doc_id="doc",
                chunk_id="chunk",
                content_excerpt=secret,
                document_sha256="a" * 64,
                rank=1,
            )
        ],
        raw_response_bytes=json.dumps({"ordinary": secret}).encode(),
        trace_events=[
            TraceEvent(
                event_id=uuid.uuid4(),
                trace_id=uuid.uuid4(),
                span_id="1" * 16,
                seq=1,
                timestamp=datetime.now(UTC),
                event_type=TraceEventType.FINAL_ANSWER,
                operation=f"operation-{secret}",
                name=f"name-{secret}",
                status="success",
                payload=trace_payload,
                payload_sha256=payload_sha256(trace_payload),
                evidence_refs=[f"ref-{secret}"],
                redaction_applied=True,
            )
        ],
        latency_ms=1,
        usage=Usage(input_tokens=1, output_tokens=1, cost_units=0),
        http_status=200,
        delivery_status=DeliveryStatus.DELIVERED,
        model=f"model-{secret}",
        external_trace_id=f"trace-{secret}",
    )

    canonical, safe_raw, events, changed = _sanitize_result(
        result,
        sensitive_values=(secret,),
    )

    serialized = json.dumps(
        {
            "canonical": canonical,
            "raw": safe_raw.decode(),
            "events": [event.model_dump(mode="json") for event in events],
        },
        sort_keys=True,
    )
    assert secret not in serialized
    assert "[REDACTED]" in serialized
    assert changed is True


def test_exact_secret_redaction_runs_before_pattern_redaction() -> None:
    secret = "prefix-sk-proj-verysecret123456-suffix"

    assert _redact_exact_text(f"echo {secret}", (secret,)) == "echo [REDACTED]"


def test_embedded_pattern_secret_is_removed_before_recursive_redaction() -> None:
    secret = "prefix-sk-proj-verysecret123456-suffix"
    payload = {"ordinary": [secret, {"nested": f"echo {secret}"}]}
    result = InvocationResult(
        final_text=secret,
        structured_output=payload,
        citations=[],
        tool_calls=[],
        retrieved_documents=[],
        raw_response_bytes=json.dumps(payload).encode(),
        trace_events=[],
        latency_ms=None,
        usage=Usage(),
        http_status=200,
        delivery_status=DeliveryStatus.DELIVERED,
    )

    canonical, safe_raw, _, _ = _sanitize_result(
        result,
        sensitive_values=(secret,),
    )

    serialized = json.dumps(canonical, sort_keys=True) + safe_raw.decode()
    assert secret not in serialized
    assert "prefix-" not in serialized
    assert "-suffix" not in serialized
