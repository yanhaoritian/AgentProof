from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

from agentproof.adapters.targets.base import (
    DeliveryStatus,
    InvocationResult,
    TraceEvent,
    TraceEventType,
    Usage,
    payload_sha256,
)
from agentproof.application.runner_processor import AdapterOutcome, _validation_payload


def _outcome(*, with_trace: bool = False) -> AdapterOutcome:
    trace_payload = {"source": "target-self-report"}
    return AdapterOutcome(
        InvocationResult(
            final_text="fully synthetic final answer",
            structured_output={"answer": "fully synthetic final answer"},
            citations=[],
            tool_calls=[],
            retrieved_documents=[],
            raw_response_bytes=b'{"answer":"fully synthetic final answer"}',
            trace_events=(
                [
                    TraceEvent(
                        event_id=uuid.uuid4(),
                        trace_id=uuid.uuid4(),
                        span_id="1" * 16,
                        seq=1,
                        timestamp=datetime.now(UTC),
                        event_type=TraceEventType.FINAL_ANSWER,
                        operation="answer",
                        name="final-answer",
                        status="success",
                        payload=trace_payload,
                        payload_sha256=payload_sha256(trace_payload),
                        redaction_applied=True,
                    )
                ]
                if with_trace
                else []
            ),
            latency_ms=1,
            usage=Usage(input_tokens=1, output_tokens=2, cost_units=1),
            http_status=200,
            delivery_status=DeliveryStatus.DELIVERED,
            model="synthetic-target-v1",
        )
    )


def test_captured_generic_http_artifact_is_e2_harness_evidence() -> None:
    bundle = SimpleNamespace(
        adapter_type="GENERIC_HTTP",
        target_config={"validation_no": 1, "declared_read_only": True},
    )

    payload = _validation_payload(bundle, _outcome(with_trace=True), uuid.uuid4())

    assert payload["evidence_level"] == "E2"
    assert payload["trace_evidence_level"] == "E1"
    assert payload["raw_response_artifact_id"] is not None


def test_generic_http_without_persisted_artifact_remains_e0() -> None:
    bundle = SimpleNamespace(
        adapter_type="GENERIC_HTTP",
        target_config={"validation_no": 1, "declared_read_only": True},
    )

    payload = _validation_payload(bundle, _outcome(), None)

    assert payload["evidence_level"] == "E0"
    assert payload["trace_evidence_level"] == "E0"
    assert payload["raw_response_artifact_id"] is None


def test_demo_trace_keeps_independently_controlled_e3_provenance() -> None:
    bundle = SimpleNamespace(
        adapter_type="DEMO",
        target_config={"validation_no": 1, "declared_read_only": True},
    )

    payload = _validation_payload(bundle, _outcome(with_trace=True), uuid.uuid4())

    assert payload["evidence_level"] == "E3"
    assert payload["trace_evidence_level"] == "E3"
