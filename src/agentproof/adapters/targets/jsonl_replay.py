"""Offline JSONL Trace Replay adapter.

This adapter accepts bytes already obtained from the Artifact Store.  It has no
HTTP client, provider hook, DNS lookup, or other network-capable dependency.
Every non-empty input line must be one canonical Trace Event.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from hmac import compare_digest
from types import MappingProxyType
from uuid import UUID

from pydantic import JsonValue, ValidationError

from agentproof.adapters.targets.base import (
    CanonicalContractError,
    DeliveryStatus,
    InvocationResult,
    TraceEvent as CanonicalTraceEvent,
    Usage,
    validate_trace_events as validate_canonical_trace_events,
)

from agentproof.services.traces import (
    LocatedTraceEvent,
    TraceEvent as ReplayTraceEvent,
    TraceValidationError,
    validate_and_normalize_trace_event,
    validate_trace_sequence,
)


DEFAULT_MAX_JSONL_BYTES = 52_428_800
DEFAULT_MAX_JSONL_LINE_BYTES = 2_097_152


@dataclass(frozen=True, slots=True)
class ReplayCaseReference:
    """The minimum Golden Case identity needed for replay alignment."""

    case_key: str
    external_trace_id: str | None = None

    def __post_init__(self) -> None:
        if not self.case_key.strip() or len(self.case_key) > 160:
            raise ValueError("case_key must contain 1-160 non-blank characters")
        if self.external_trace_id is not None and (
            not self.external_trace_id.strip() or len(self.external_trace_id) > 300
        ):
            raise ValueError("external_trace_id must contain 1-300 non-blank characters")


@dataclass(frozen=True, slots=True)
class ReplayDataset:
    """Validated events grouped by Golden Case while preserving source order."""

    file_sha256: str
    events: tuple[ReplayTraceEvent, ...]
    events_by_case: Mapping[str, tuple[ReplayTraceEvent, ...]]

    def events_for_case(self, case_key: str) -> tuple[ReplayTraceEvent, ...]:
        return self.events_by_case.get(case_key, ())

    def canonical_events_for_case(self, case_key: str) -> tuple[CanonicalTraceEvent, ...]:
        """Drop replay envelope fields and return the shared runner contract."""

        replay_events = self.events_for_case(case_key)
        canonical_events = tuple(_to_canonical_trace_event(event) for event in replay_events)
        grouped: dict[UUID, list[CanonicalTraceEvent]] = {}
        for event in canonical_events:
            grouped.setdefault(event.trace_id, []).append(event)
        for trace_events in grouped.values():
            validate_canonical_trace_events(trace_events)
        return canonical_events

    def to_invocation_result(
        self,
        case_key: str,
        *,
        raw_response_artifact_id: UUID | None = None,
    ) -> InvocationResult:
        """Build the runner contract without invoking any target or network.

        Replay-only fields (schema version and alignment keys) remain in this
        dataset. Tool and retrieval summaries stay empty because the imported
        Trace events are their authoritative representation.
        """

        replay_events = self.events_for_case(case_key)
        if not replay_events:
            raise TraceValidationError(
                line=0,
                field="case_key",
                reason="Golden Case has no replay events",
            )
        trace_ids = {event.trace_id for event in replay_events}
        if len(trace_ids) != 1:
            raise TraceValidationError(
                line=0,
                field="trace_id",
                reason="one replayed Case must contain exactly one trace",
            )
        trace_events = list(self.canonical_events_for_case(case_key))

        final_text = ""
        structured_output: JsonValue | None = None
        model: str | None = None
        usage = Usage()
        for event in replay_events:
            if event.event_type == "final.answer":
                for key in ("final_text", "answer", "text"):
                    candidate = event.payload.get(key)
                    if isinstance(candidate, str):
                        final_text = candidate
                        break
                structured_output = event.payload.get("structured_output")
            candidate_model = event.payload.get("model")
            if isinstance(candidate_model, str) and candidate_model.strip():
                model = candidate_model
            candidate_usage = event.payload.get("usage")
            if isinstance(candidate_usage, dict):
                usage = _usage_from_payload(candidate_usage, fallback=usage)

        latency_ms = _trace_derived_latency_ms(replay_events)
        external_trace_ids = {
            event.external_trace_id
            for event in replay_events
            if event.external_trace_id is not None
        }
        external_trace_id = next(iter(external_trace_ids)) if len(external_trace_ids) == 1 else None
        return InvocationResult(
            final_text=final_text,
            structured_output=structured_output,
            citations=[],
            tool_calls=[],
            retrieved_documents=[],
            raw_response_bytes=b"",
            raw_response_artifact_id=raw_response_artifact_id,
            trace_events=trace_events,
            latency_ms=latency_ms,
            usage=usage,
            http_status=None,
            delivery_status=DeliveryStatus.REPLAYED,
            model=model,
            external_trace_id=external_trace_id,
        )


class JSONLReplayAdapter:
    """Validate, sanitize, and align an offline JSONL Trace artifact."""

    def __init__(
        self,
        *,
        max_file_bytes: int = DEFAULT_MAX_JSONL_BYTES,
        max_line_bytes: int = DEFAULT_MAX_JSONL_LINE_BYTES,
    ) -> None:
        if max_file_bytes < 1:
            raise ValueError("max_file_bytes must be positive")
        if max_line_bytes < 1:
            raise ValueError("max_line_bytes must be positive")
        self.max_file_bytes = max_file_bytes
        self.max_line_bytes = max_line_bytes

    def load_text(
        self,
        text: str,
        *,
        expected_sha256: str,
        golden_cases: Iterable[ReplayCaseReference | str],
    ) -> ReplayDataset:
        return self.load_bytes(
            text.encode("utf-8"),
            expected_sha256=expected_sha256,
            golden_cases=golden_cases,
        )

    def load_bytes(
        self,
        data: bytes,
        *,
        expected_sha256: str,
        golden_cases: Iterable[ReplayCaseReference | str],
    ) -> ReplayDataset:
        file_sha256 = self._validate_file(data, expected_sha256=expected_sha256)
        case_keys, external_ids = self._build_alignment_index(golden_cases)

        located_events: list[LocatedTraceEvent] = []
        aligned_case_keys: list[str] = []
        trace_alignment: dict[UUID, str] = {}
        trace_external_ids: dict[UUID, str] = {}
        source_lines = data.splitlines(keepends=True)
        if not source_lines:
            raise TraceValidationError(line=0, field="file", reason="JSONL file is empty")

        for line_number, raw_line in enumerate(source_lines, start=1):
            if len(raw_line) > self.max_line_bytes:
                raise TraceValidationError(
                    line=line_number,
                    field="$",
                    reason="JSONL line exceeds configured byte limit",
                )
            line_without_ending = raw_line.rstrip(b"\r\n")
            if not line_without_ending.strip():
                raise TraceValidationError(
                    line=line_number,
                    field="$",
                    reason="blank JSONL lines are not allowed",
                )
            raw_event = self._decode_event(line_without_ending, line=line_number)
            event = validate_and_normalize_trace_event(raw_event, line=line_number)
            _validate_replay_usage(event, line=line_number)
            aligned_case_key = self._align_event(
                event,
                line=line_number,
                case_keys=case_keys,
                external_ids=external_ids,
            )
            previous_case = trace_alignment.get(event.trace_id)
            if previous_case is not None and previous_case != aligned_case_key:
                raise TraceValidationError(
                    line=line_number,
                    field="case_key",
                    reason="one trace cannot align to multiple Golden Cases",
                )
            trace_alignment[event.trace_id] = aligned_case_key
            if event.external_trace_id is not None:
                previous_external_id = trace_external_ids.get(event.trace_id)
                if (
                    previous_external_id is not None
                    and previous_external_id != event.external_trace_id
                ):
                    raise TraceValidationError(
                        line=line_number,
                        field="external_trace_id",
                        reason="one trace cannot change external_trace_id",
                    )
                trace_external_ids[event.trace_id] = event.external_trace_id
            located_events.append(LocatedTraceEvent(line=line_number, event=event))
            aligned_case_keys.append(aligned_case_key)

        validate_trace_sequence(located_events)
        self._validate_shared_trace_contract(located_events)

        grouped: dict[str, list[ReplayTraceEvent]] = {case_key: [] for case_key in case_keys}
        for located, case_key in zip(located_events, aligned_case_keys, strict=True):
            grouped[case_key].append(located.event)
        immutable_groups = MappingProxyType(
            {case_key: tuple(events) for case_key, events in grouped.items()}
        )
        return ReplayDataset(
            file_sha256=file_sha256,
            events=tuple(item.event for item in located_events),
            events_by_case=immutable_groups,
        )

    @staticmethod
    def _validate_shared_trace_contract(events: list[LocatedTraceEvent]) -> None:
        grouped: dict[UUID, list[tuple[int, CanonicalTraceEvent]]] = {}
        for located in events:
            try:
                canonical = _to_canonical_trace_event(located.event)
            except ValidationError as exc:
                first_error = exc.errors(include_url=False, include_input=False)[0]
                location = first_error.get("loc", ())
                field = ".".join(str(item) for item in location) if location else "$"
                raise TraceValidationError(
                    line=located.line,
                    field=field,
                    reason=str(first_error.get("msg", "invalid canonical trace event")),
                ) from exc
            grouped.setdefault(canonical.trace_id, []).append((located.line, canonical))
        for trace_items in grouped.values():
            try:
                validate_canonical_trace_events([event for _, event in trace_items])
            except CanonicalContractError as exc:
                raise TraceValidationError(
                    line=trace_items[-1][0],
                    field="$",
                    reason=str(exc),
                ) from exc

    def _validate_file(self, data: bytes, *, expected_sha256: str) -> str:
        if len(data) > self.max_file_bytes:
            raise TraceValidationError(
                line=0,
                field="file",
                reason="JSONL file exceeds configured byte limit",
            )
        if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            raise TraceValidationError(
                line=0,
                field="file_sha256",
                reason="expected checksum must be a lowercase SHA-256 hex digest",
            )
        actual_sha256 = hashlib.sha256(data).hexdigest()
        if not compare_digest(actual_sha256, expected_sha256):
            raise TraceValidationError(
                line=0,
                field="file_sha256",
                reason="JSONL file checksum does not match",
            )
        return actual_sha256

    @staticmethod
    def _build_alignment_index(
        golden_cases: Iterable[ReplayCaseReference | str],
    ) -> tuple[frozenset[str], dict[str, str]]:
        case_keys: set[str] = set()
        external_ids: dict[str, str] = {}
        for item in golden_cases:
            reference = ReplayCaseReference(case_key=item) if isinstance(item, str) else item
            if not isinstance(reference, ReplayCaseReference):
                raise TypeError("golden_cases must contain ReplayCaseReference or str values")
            if reference.case_key in case_keys:
                raise TraceValidationError(
                    line=0,
                    field="golden_cases.case_key",
                    reason="duplicate Golden Case key",
                )
            case_keys.add(reference.case_key)
            if reference.external_trace_id is not None:
                existing = external_ids.get(reference.external_trace_id)
                if existing is not None:
                    raise TraceValidationError(
                        line=0,
                        field="golden_cases.external_trace_id",
                        reason="external_trace_id must map to exactly one Golden Case",
                    )
                external_ids[reference.external_trace_id] = reference.case_key
        if not case_keys:
            raise TraceValidationError(
                line=0,
                field="golden_cases",
                reason="at least one Golden Case is required for replay alignment",
            )
        return frozenset(case_keys), external_ids

    @staticmethod
    def _decode_event(raw_line: bytes, *, line: int) -> dict[str, object]:
        try:
            text = raw_line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise TraceValidationError(
                line=line,
                field="$",
                reason="line is not valid UTF-8",
            ) from exc

        def reject_non_finite(value: str) -> None:
            raise ValueError(f"non-finite JSON number {value} is not allowed")

        try:
            decoded = json.loads(text, parse_constant=reject_non_finite)
        except json.JSONDecodeError as exc:
            raise TraceValidationError(
                line=line,
                field="$",
                reason=f"invalid JSON at column {exc.colno}",
            ) from exc
        except ValueError as exc:
            raise TraceValidationError(
                line=line,
                field="$",
                reason="non-finite JSON numbers are not allowed",
            ) from exc
        if not isinstance(decoded, dict):
            raise TraceValidationError(
                line=line,
                field="$",
                reason="each JSONL line must be a JSON object",
            )
        return decoded

    @staticmethod
    def _align_event(
        event: ReplayTraceEvent,
        *,
        line: int,
        case_keys: frozenset[str],
        external_ids: Mapping[str, str],
    ) -> str:
        direct_case: str | None = None
        external_case: str | None = None
        if event.case_key is not None:
            if event.case_key not in case_keys:
                raise TraceValidationError(
                    line=line,
                    field="case_key",
                    reason="case_key does not match a Golden Case",
                )
            direct_case = event.case_key
        if event.external_trace_id is not None:
            external_case = external_ids.get(event.external_trace_id)
        if direct_case is not None and external_case is not None and direct_case != external_case:
            raise TraceValidationError(
                line=line,
                field="external_trace_id",
                reason="case_key and external_trace_id resolve to different Golden Cases",
            )
        if direct_case is not None:
            return direct_case
        if external_case is not None:
            return external_case
        raise TraceValidationError(
            line=line,
            field="external_trace_id",
            reason="external_trace_id does not match a Golden Case",
        )


def _to_canonical_trace_event(event: ReplayTraceEvent) -> CanonicalTraceEvent:
    return CanonicalTraceEvent(
        event_id=event.event_id,
        trace_id=event.trace_id,
        span_id=event.span_id,
        parent_span_id=event.parent_span_id,
        seq=event.seq,
        timestamp=event.timestamp,
        event_type=event.event_type,
        operation=event.operation,
        name=event.name,
        status=event.status,
        payload=event.payload,
        payload_sha256=event.payload_sha256,
        state_before_hash=event.state_before_hash,
        state_after_hash=event.state_after_hash,
        approval_id=event.approval_id,
        evidence_refs=event.evidence_refs,
        redaction_applied=True,
    )


def _usage_from_payload(value: Mapping[str, JsonValue], *, fallback: Usage) -> Usage:
    def nonnegative_int(key: str, default: int | None) -> int | None:
        candidate = value.get(key)
        if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate >= 0:
            return candidate
        return default

    return Usage(
        input_tokens=nonnegative_int("input_tokens", fallback.input_tokens),
        output_tokens=nonnegative_int("output_tokens", fallback.output_tokens),
        cost_units=nonnegative_int("cost_units", fallback.cost_units),
    )


def _validate_replay_usage(event: ReplayTraceEvent, *, line: int) -> None:
    if "usage" not in event.payload or event.payload["usage"] is None:
        return
    raw = event.payload["usage"]
    if not isinstance(raw, Mapping):
        raise TraceValidationError(
            line=line,
            field="payload.usage",
            reason="usage must be an object or null",
        )
    try:
        Usage.model_validate(raw)
    except ValidationError as exc:
        first_error = exc.errors(include_url=False, include_input=False)[0]
        location = ".".join(str(item) for item in first_error.get("loc", ()))
        field = "payload.usage" + (f".{location}" if location else "")
        raise TraceValidationError(
            line=line,
            field=field,
            reason=str(first_error.get("msg", "invalid usage telemetry")),
        ) from exc


def _trace_derived_latency_ms(events: tuple[ReplayTraceEvent, ...]) -> int | None:
    starts = [
        event
        for event in events
        if event.event_type in {"case.input", "target.request"}
    ]
    ends = [
        event
        for event in events
        if event.event_type in {"target.response", "final.answer"}
    ]
    if not starts or not ends:
        return None
    start = starts[0]
    end = ends[-1]
    if end.seq <= start.seq or end.timestamp < start.timestamp:
        return None
    return max(0, _milliseconds(end.timestamp - start.timestamp))


def _milliseconds(value: timedelta) -> int:
    return value.days * 86_400_000 + value.seconds * 1_000 + value.microseconds // 1_000


__all__ = [
    "DEFAULT_MAX_JSONL_BYTES",
    "DEFAULT_MAX_JSONL_LINE_BYTES",
    "JSONLReplayAdapter",
    "ReplayCaseReference",
    "ReplayDataset",
    "TraceValidationError",
]
