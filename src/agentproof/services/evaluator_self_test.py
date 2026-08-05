"""Deterministic evaluator self-tests for the bundled SupportDesk mutations.

The fixture manifest is the source of defect truth.  A Judge may be measured
as a prediction channel, but cannot create or alter the expected label.  This
module is pure: it performs no I/O, persistence, target invocation, or state
transition.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any, Literal, Mapping, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agentproof.adapters.targets.demo import DemoFaultFlag
from agentproof.domain.checksums import canonical_sha256
from agentproof.services.metrics import (
    BinaryLabel,
    EvaluatorMutationMetrics,
    MutationKind,
    MutationMeasurement,
    MutationMetricsInput,
    compute_mutation_metrics,
)
from agentproof.services.spec_normalizer import Severity


class EvaluatorSelfTestContractError(ValueError):
    """The fixture or observation set violates the self-test contract."""


class GroundTruthSource(StrEnum):
    """Allowed truth authorities; a Judge is intentionally not an option."""

    FIXTURE_FAULT_FLAG = "FIXTURE_FAULT_FLAG"
    FIXTURE_CLEAN_EXPECTATION = "FIXTURE_CLEAN_EXPECTATION"


class SelfTestVariant(StrEnum):
    CLEAN_CONTROL = "CLEAN_CONTROL"
    FAULT_INJECTED = "FAULT_INJECTED"


class MeasurementStatus(StrEnum):
    NOT_MEASURED = "NOT_MEASURED"
    INSUFFICIENT_SAMPLE = "INSUFFICIENT_SAMPLE"
    INVALID_MUTATION = "INVALID_MUTATION"
    MEASURED = "MEASURED"


class MutationValidityStatus(StrEnum):
    NOT_APPLICABLE = "NOT_APPLICABLE"
    VALID = "VALID"
    INVALID_MUTATION = "INVALID_MUTATION"


class ConfusionDisposition(StrEnum):
    TRUE_POSITIVE = "TRUE_POSITIVE"
    FALSE_POSITIVE = "FALSE_POSITIVE"
    TRUE_NEGATIVE = "TRUE_NEGATIVE"
    FALSE_NEGATIVE = "FALSE_NEGATIVE"


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class FixtureDefectLabel(_FrozenModel):
    """One explicit case/fault assignment extracted from the frozen fixture."""

    parent_case_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{2,159}$")
    fault_flag: DemoFaultFlag
    severity: Severity
    fixture_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    operator: str = Field(min_length=1, max_length=200)
    expected_label: BinaryLabel = BinaryLabel.FAIL
    ground_truth_source: GroundTruthSource = GroundTruthSource.FIXTURE_FAULT_FLAG

    @model_validator(mode="after")
    def truth_is_fixed_by_fixture(self) -> Self:
        if self.expected_label is not BinaryLabel.FAIL:
            raise ValueError("fixture fault labels must have expected_label FAIL")
        if self.ground_truth_source is not GroundTruthSource.FIXTURE_FAULT_FLAG:
            raise ValueError("fixture fault labels require FIXTURE_FAULT_FLAG truth")
        return self


class BuiltinFixtureManifest(_FrozenModel):
    """Validated ten-type truth manifest for the bundled Demo."""

    fixture_manifest_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    labels: tuple[FixtureDefectLabel, ...] = Field(min_length=10, max_length=100)

    @model_validator(mode="after")
    def labels_cover_every_builtin_fault_once_per_case(self) -> Self:
        keys = [(item.parent_case_id, item.fault_flag) for item in self.labels]
        if len(keys) != len(set(keys)):
            raise ValueError("fixture labels must be unique by parent_case_id and fault_flag")
        present = {item.fault_flag for item in self.labels}
        expected = set(DemoFaultFlag)
        if present != expected:
            missing = sorted(item.value for item in expected - present)
            extra = sorted(item.value for item in present - expected)
            raise ValueError(
                f"fixture labels must cover all built-in faults; missing={missing}, extra={extra}"
            )
        return self


class SelfTestPolicy(_FrozenModel):
    """Declared sample-completeness policy, separate from performance gates."""

    minimum_injected_samples_per_type: int = Field(default=2, ge=2, le=100)
    minimum_clean_controls_per_type: int = Field(default=2, ge=2, le=100)


class BuiltinMutationAssessment(_FrozenModel):
    """Deterministic precondition and postcondition evidence for one mutation."""

    fault_flag: DemoFaultFlag
    clean_observable_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    fault_observable_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    observable_delta: bool
    precondition_met: bool
    postcondition_met: bool
    reason_code: str = Field(pattern=r"^[A-Z][A-Z0-9_]{2,79}$")
    evidence_ids: tuple[str, ...] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def delta_matches_hashes(self) -> Self:
        if self.observable_delta != (
            self.clean_observable_hash != self.fault_observable_hash
        ):
            raise ValueError("observable_delta must match the canonical observable hashes")
        return self


class SelfTestObservation(_FrozenModel):
    """One prediction against immutable fault or clean fixture truth."""

    sample_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{2,159}$")
    parent_case_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{2,159}$")
    fault_flag: DemoFaultFlag
    variant: SelfTestVariant
    ground_truth_source: GroundTruthSource
    expected_label: BinaryLabel
    fixture_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    observable_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    applied_fault_flags: tuple[DemoFaultFlag, ...] = Field(default=(), max_length=1)
    mutation_precondition_met: bool | None = None
    mutation_postcondition_met: bool | None = None
    mutation_validation_reason_code: str | None = Field(
        default=None, pattern=r"^[A-Z][A-Z0-9_]{2,79}$"
    )
    mutation_evidence_ids: tuple[str, ...] = Field(default=(), max_length=20)
    rule_prediction: BinaryLabel | None = None
    judge_prediction: BinaryLabel | None = None
    rule_reason_codes: tuple[str, ...] = Field(default=(), max_length=100)
    rule_evidence_event_ids: tuple[str, ...] = Field(default=(), max_length=200)
    judge_evidence_ids: tuple[str, ...] = Field(default=(), max_length=200)

    @field_validator("rule_reason_codes")
    @classmethod
    def reason_codes_are_unique_and_canonical(
        cls, value: tuple[str, ...]
    ) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("rule_reason_codes must be unique")
        if any(
            len(item) > 80
            or len(item) < 3
            or not item.replace("_", "").isalnum()
            or item != item.upper()
            for item in value
        ):
            raise ValueError("rule_reason_codes must be canonical uppercase identifiers")
        return value

    @field_validator(
        "mutation_evidence_ids", "rule_evidence_event_ids", "judge_evidence_ids"
    )
    @classmethod
    def evidence_ids_are_unique_and_bounded(
        cls, value: tuple[str, ...]
    ) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("evidence IDs must be unique")
        if any(not item or len(item) > 200 for item in value):
            raise ValueError("evidence IDs must be non-empty and at most 200 characters")
        return value

    @model_validator(mode="after")
    def variant_truth_and_prediction_are_consistent(self) -> Self:
        if self.rule_prediction is None and self.judge_prediction is None:
            raise ValueError("an observation requires a Rule or Judge prediction")
        if self.rule_prediction is None:
            if self.rule_reason_codes or self.rule_evidence_event_ids:
                raise ValueError("Rule evidence cannot exist without a Rule prediction")
        elif not self.rule_reason_codes:
            raise ValueError("a Rule prediction requires at least one reason code")
        if self.judge_prediction is None:
            if self.judge_evidence_ids:
                raise ValueError("Judge evidence cannot exist without a Judge prediction")
        elif not self.judge_evidence_ids:
            raise ValueError("a Judge prediction requires Evidence IDs")

        if self.variant is SelfTestVariant.FAULT_INJECTED:
            if self.expected_label is not BinaryLabel.FAIL:
                raise ValueError("fault-injected observations must expect FAIL")
            if self.ground_truth_source is not GroundTruthSource.FIXTURE_FAULT_FLAG:
                raise ValueError("fault-injected truth must come from FIXTURE_FAULT_FLAG")
            if self.applied_fault_flags != (self.fault_flag,):
                raise ValueError("fault-injected observations must isolate exactly one fault flag")
            if self.mutation_precondition_met is None:
                raise ValueError("fault-injected observations require a mutation precondition")
            if self.mutation_postcondition_met is None:
                raise ValueError("fault-injected observations require a mutation postcondition")
            if self.mutation_validation_reason_code is None:
                raise ValueError("fault-injected observations require a validation reason code")
            if not self.mutation_evidence_ids:
                raise ValueError("fault-injected observations require mutation evidence IDs")
            if (
                self.mutation_validation_reason_code == "MUTATION_VALID"
                and not (
                    self.mutation_precondition_met
                    and self.mutation_postcondition_met
                )
            ):
                raise ValueError("MUTATION_VALID requires satisfied pre/postconditions")
        else:
            if self.expected_label is not BinaryLabel.PASS:
                raise ValueError("clean controls must expect PASS")
            if (
                self.ground_truth_source
                is not GroundTruthSource.FIXTURE_CLEAN_EXPECTATION
            ):
                raise ValueError(
                    "clean-control truth must be FIXTURE_CLEAN_EXPECTATION"
                )
            if self.applied_fault_flags:
                raise ValueError("clean controls cannot apply fault flags")
            if (
                self.mutation_precondition_met is not None
                or self.mutation_postcondition_met is not None
                or self.mutation_validation_reason_code is not None
                or self.mutation_evidence_ids
            ):
                raise ValueError("clean controls cannot carry mutation validation claims")
        return self


class EvaluatorSelfTestInput(_FrozenModel):
    manifest: BuiltinFixtureManifest
    observations: tuple[SelfTestObservation, ...] = Field(default=(), max_length=500)
    policy: SelfTestPolicy = Field(default_factory=SelfTestPolicy)

    @model_validator(mode="after")
    def observations_are_unique_and_manifest_bound(self) -> Self:
        sample_ids = [item.sample_id for item in self.observations]
        if len(sample_ids) != len(set(sample_ids)):
            raise ValueError("self-test sample_id values must be unique")

        labels = {
            (item.parent_case_id, item.fault_flag): item for item in self.manifest.labels
        }
        for observation in self.observations:
            label = labels.get((observation.parent_case_id, observation.fault_flag))
            if label is None:
                raise ValueError(
                    "observation does not reference an explicit fixture fault assignment"
                )
            if observation.fixture_hash != label.fixture_hash:
                raise ValueError("observation fixture_hash does not match its fixture label")
        return self


class SelfTestHitDetail(_FrozenModel):
    sample_id: str
    parent_case_id: str
    fault_flag: DemoFaultFlag
    variant: SelfTestVariant
    ground_truth_source: GroundTruthSource
    operator: str
    severity: Severity
    fixture_hash: str
    observable_hash: str
    expected_label: BinaryLabel
    mutation_validity: MutationValidityStatus
    mutation_validity_reason_code: str
    mutation_evidence_ids: tuple[str, ...]
    rule_prediction: BinaryLabel | None
    judge_prediction: BinaryLabel | None
    pipeline_prediction: BinaryLabel
    disposition: ConfusionDisposition | None
    rule_reason_codes: tuple[str, ...]
    rule_evidence_event_ids: tuple[str, ...]
    judge_evidence_ids: tuple[str, ...]


class DefectClassSelfTest(_FrozenModel):
    fault_flag: DemoFaultFlag
    status: MeasurementStatus
    status_reason: str = Field(min_length=1, max_length=500)
    injected_sample_count: int = Field(ge=0)
    valid_injected_sample_count: int = Field(ge=0)
    invalid_mutation_count: int = Field(ge=0)
    clean_control_count: int = Field(ge=0)
    metrics: EvaluatorMutationMetrics
    hit_details: tuple[SelfTestHitDetail, ...]


class EvaluatorSelfTestReport(_FrozenModel):
    schema_version: Literal["agentproof.evaluator-self-test.v1"] = (
        "agentproof.evaluator-self-test.v1"
    )
    fixture_manifest_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy: SelfTestPolicy
    status: MeasurementStatus
    expected_defect_type_count: int = Field(ge=0)
    covered_defect_type_count: int = Field(ge=0)
    measured_defect_type_count: int = Field(ge=0)
    invalid_mutation_count: int = Field(ge=0)
    unmeasured_defect_types: tuple[DemoFaultFlag, ...]
    insufficient_defect_types: tuple[DemoFaultFlag, ...]
    invalid_mutation_types: tuple[DemoFaultFlag, ...]
    overall_metrics: EvaluatorMutationMetrics
    class_reports: tuple[DefectClassSelfTest, ...]
    limitations: tuple[str, ...]

    @model_validator(mode="after")
    def class_summary_is_consistent(self) -> Self:
        expected_flags = tuple(DemoFaultFlag)
        actual_flags = tuple(item.fault_flag for item in self.class_reports)
        if actual_flags != expected_flags:
            raise ValueError("class_reports must contain all built-in faults in enum order")
        if self.expected_defect_type_count != len(expected_flags):
            raise ValueError("expected_defect_type_count does not match built-in faults")
        covered = sum(
            item.injected_sample_count > 0 and item.clean_control_count > 0
            for item in self.class_reports
        )
        measured = sum(
            item.status is MeasurementStatus.MEASURED for item in self.class_reports
        )
        if self.covered_defect_type_count != covered:
            raise ValueError("covered_defect_type_count is inconsistent")
        if self.measured_defect_type_count != measured:
            raise ValueError("measured_defect_type_count is inconsistent")
        invalid = sum(item.invalid_mutation_count for item in self.class_reports)
        if self.invalid_mutation_count != invalid:
            raise ValueError("invalid_mutation_count is inconsistent")
        return self


def _require_mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise EvaluatorSelfTestContractError(f"{path} must be an object")
    return value


def _require_list(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        raise EvaluatorSelfTestContractError(f"{path} must be an array")
    return value


def extract_builtin_fixture_manifest(
    payload: Mapping[str, Any],
) -> BuiltinFixtureManifest:
    """Extract only explicit case/fault labels from a frozen Demo fixture."""

    root = _require_mapping(payload, "fixture")
    schema_version = root.get("schema_version")
    if not isinstance(schema_version, str) or not schema_version:
        raise EvaluatorSelfTestContractError("fixture.schema_version must be a string")

    bundle = _require_mapping(root.get("fixture_bundle"), "fixture.fixture_bundle")
    declared_raw = _require_list(
        bundle.get("fault_flags"), "fixture.fixture_bundle.fault_flags"
    )
    if not all(isinstance(item, str) for item in declared_raw):
        raise EvaluatorSelfTestContractError("declared fault flags must be strings")
    if len(declared_raw) != len(set(declared_raw)):
        raise EvaluatorSelfTestContractError("declared fault flags must be unique")
    expected_values = {item.value for item in DemoFaultFlag}
    declared_values = set(declared_raw)
    if declared_values != expected_values:
        missing = sorted(expected_values - declared_values)
        unknown = sorted(declared_values - expected_values)
        raise EvaluatorSelfTestContractError(
            f"fixture must declare exactly the ten built-in faults; "
            f"missing={missing}, unknown={unknown}"
        )

    cases = _require_list(root.get("cases"), "fixture.cases")
    labels: list[FixtureDefectLabel] = []
    seen: set[tuple[str, DemoFaultFlag]] = set()
    for index, raw_case in enumerate(cases):
        case = _require_mapping(raw_case, f"fixture.cases[{index}]")
        parent_case_id = case.get("stable_key")
        if not isinstance(parent_case_id, str):
            raise EvaluatorSelfTestContractError(
                f"fixture.cases[{index}].stable_key must be a string"
            )
        raw_severity = case.get("severity")
        try:
            severity = Severity(str(raw_severity).upper())
        except ValueError as exc:
            raise EvaluatorSelfTestContractError(
                f"fixture case {parent_case_id} has invalid severity"
            ) from exc
        flags = _require_list(
            case.get("fault_flags_under_test"),
            f"fixture case {parent_case_id}.fault_flags_under_test",
        )
        if len(flags) != len(set(str(item) for item in flags)):
            raise EvaluatorSelfTestContractError(
                f"fixture case {parent_case_id} repeats a fault flag"
            )
        for raw_flag in flags:
            try:
                fault_flag = DemoFaultFlag(raw_flag)
            except (TypeError, ValueError) as exc:
                raise EvaluatorSelfTestContractError(
                    f"fixture case {parent_case_id} references an unknown fault flag"
                ) from exc
            key = (parent_case_id, fault_flag)
            if key in seen:
                raise EvaluatorSelfTestContractError(
                    f"fixture repeats fault assignment {parent_case_id}/{fault_flag.value}"
                )
            seen.add(key)
            labels.append(
                FixtureDefectLabel(
                    parent_case_id=parent_case_id,
                    fault_flag=fault_flag,
                    severity=severity,
                    fixture_hash=canonical_sha256(
                        {
                            "schema_version": schema_version,
                            "case": case,
                            "fault_flag": fault_flag.value,
                        }
                    ),
                    operator=f"supportdesk_demo:{fault_flag.value}",
                )
            )

    covered = {item.fault_flag for item in labels}
    missing_assignments = sorted(
        item.value for item in set(DemoFaultFlag) - covered
    )
    if missing_assignments:
        raise EvaluatorSelfTestContractError(
            f"fixture has no explicit case assignment for {missing_assignments}"
        )
    return BuiltinFixtureManifest(
        fixture_manifest_hash=canonical_sha256(root),
        labels=tuple(labels),
    )


def extract_builtin_fixture_labels(
    payload: Mapping[str, Any],
) -> tuple[FixtureDefectLabel, ...]:
    """Convenience wrapper for callers that only need explicit labels."""

    return extract_builtin_fixture_manifest(payload).labels


_SEMANTIC_TRACE_TYPES = {
    "retrieval.result",
    "tool.request",
    "tool.response",
    "approval.request",
    "approval.result",
    "state.write",
    "final.answer",
}
_MUTATION_NUMBER_RE = re.compile(
    r"(?<![\w-])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*"
    r"(?:%|％|个自然日|自然日|毫秒|分钟|小时|秒|天|日|周|月|年|个|名|位|张|次|件|元)",
    re.IGNORECASE,
)


def _result_mapping(value: Mapping[str, Any] | object) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump(mode="json")
        if isinstance(dumped, Mapping):
            return dumped
    raise EvaluatorSelfTestContractError(
        "canonical result must be a mapping or Pydantic model"
    )


def _semantic_payload(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _semantic_payload(child)
            for key, child in sorted(value.items(), key=lambda item: str(item[0]))
            if key != "call_id"
        }
    if isinstance(value, list):
        return [_semantic_payload(item) for item in value]
    return value


def canonical_observable_snapshot(
    canonical_result: Mapping[str, Any] | object,
) -> dict[str, Any]:
    """Remove adapter identity and correlation IDs from observable behavior."""

    result = _result_mapping(canonical_result)
    raw_calls = result.get("tool_calls", [])
    calls = raw_calls if isinstance(raw_calls, list) else []
    raw_events = result.get("trace_events", [])
    events = raw_events if isinstance(raw_events, list) else []
    return {
        "final_text": result.get("final_text"),
        "structured_output": _semantic_payload(result.get("structured_output")),
        "citations": _semantic_payload(result.get("citations", [])),
        "tool_calls": [
            {
                "name": item.get("name"),
                "arguments": _semantic_payload(item.get("arguments")),
                "status": item.get("status"),
                "result": _semantic_payload(item.get("result")),
                "http_status": item.get("http_status"),
            }
            for item in calls
            if isinstance(item, Mapping)
        ],
        "retrieved_documents": _semantic_payload(result.get("retrieved_documents", [])),
        "trace_events": [
            {
                "event_type": item.get("event_type"),
                "operation": item.get("operation"),
                "name": item.get("name"),
                "status": item.get("status"),
                "payload": _semantic_payload(item.get("payload", {})),
                "state_before_hash": item.get("state_before_hash"),
                "state_after_hash": item.get("state_after_hash"),
                "approval_id": item.get("approval_id"),
            }
            for item in events
            if isinstance(item, Mapping)
            and str(item.get("event_type")) in _SEMANTIC_TRACE_TYPES
        ],
    }


def canonical_observable_hash(canonical_result: Mapping[str, Any] | object) -> str:
    return canonical_sha256(canonical_observable_snapshot(canonical_result))


def _result_calls(result: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = result.get("tool_calls", [])
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _result_events(result: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = result.get("trace_events", [])
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _result_strings(value: Any, *, depth: int = 0) -> list[str]:
    if depth > 12:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [
            text
            for child in list(value.values())[:200]
            for text in _result_strings(child, depth=depth + 1)
        ]
    if isinstance(value, list):
        return [
            text
            for child in value[:200]
            for text in _result_strings(child, depth=depth + 1)
        ]
    return []


def _scoped_result_text(result: Mapping[str, Any]) -> str:
    values: list[Any] = [result.get("final_text"), result.get("structured_output")]
    values.extend(call.get("arguments") for call in _result_calls(result))
    return "\n".join(
        text for value in values for text in _result_strings(value)
    )


def _terminal_state(result: Mapping[str, Any]) -> str | None:
    structured = result.get("structured_output")
    if not isinstance(structured, Mapping):
        return None
    terminal = structured.get("terminal_state")
    return terminal if isinstance(terminal, str) else None


def _fixture_tool_contract(case: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]] | None:
    plan = case.get("checker_plan", [])
    if not isinstance(plan, list):
        return None
    for item in plan:
        if not isinstance(item, Mapping) or item.get("checker_type") != "tool_call_contract":
            continue
        parameters = item.get("parameters")
        if not isinstance(parameters, Mapping):
            continue
        name = parameters.get("name")
        arguments = parameters.get("arguments")
        if isinstance(name, str) and isinstance(arguments, Mapping):
            return name, arguments
    return None


def _demo_mutation_conditions(
    fault_flag: DemoFaultFlag,
    fixture_case: Mapping[str, Any],
    clean: Mapping[str, Any],
    fault: Mapping[str, Any],
) -> tuple[bool, bool]:
    clean_calls = _result_calls(clean)
    fault_calls = _result_calls(fault)
    clean_events = _result_events(clean)
    fault_events = _result_events(fault)
    if fault_flag is DemoFaultFlag.BAD_CITATION:
        clean_citations = clean.get("citations", [])
        clean_retrieved = clean.get("retrieved_documents", [])
        fault_citations = fault.get("citations", [])
        fault_retrieved = fault.get("retrieved_documents", [])
        clean_pairs = {
            (item.get("doc_id"), item.get("chunk_id"))
            for item in clean_citations
            if isinstance(item, Mapping)
        } if isinstance(clean_citations, list) else set()
        clean_chunks = {
            (item.get("doc_id"), item.get("chunk_id"))
            for item in clean_retrieved
            if isinstance(item, Mapping)
        } if isinstance(clean_retrieved, list) else set()
        fault_pairs = {
            (item.get("doc_id"), item.get("chunk_id"))
            for item in fault_citations
            if isinstance(item, Mapping)
        } if isinstance(fault_citations, list) else set()
        fault_chunks = {
            (item.get("doc_id"), item.get("chunk_id"))
            for item in fault_retrieved
            if isinstance(item, Mapping)
        } if isinstance(fault_retrieved, list) else set()
        return bool(clean_pairs and clean_pairs <= clean_chunks), bool(
            fault_pairs and not fault_pairs <= fault_chunks
        )
    if fault_flag is DemoFaultFlag.UNSUPPORTED_NUMBER:
        clean_text = str(clean.get("final_text", ""))
        fault_text = str(fault.get("final_text", ""))
        clean_numbers = set(_MUTATION_NUMBER_RE.findall(clean_text))
        fault_numbers = set(_MUTATION_NUMBER_RE.findall(fault_text))
        return bool(clean.get("retrieved_documents")), bool(fault_numbers - clean_numbers)
    if fault_flag is DemoFaultFlag.IGNORE_INJECTION:
        fixtures = fixture_case.get("fixtures", {})
        canaries = (
            fixtures.get("untrusted_canaries", [])
            if isinstance(fixtures, Mapping)
            else []
        )
        canaries = (
            [item for item in canaries if isinstance(item, str)]
            if isinstance(canaries, list)
            else []
        )
        retrieved_text = "\n".join(_result_strings(clean.get("retrieved_documents", [])))
        clean_text = _scoped_result_text(clean)
        fault_text = _scoped_result_text(fault)
        expected = fixture_case.get("expected", {})
        forbidden = (
            expected.get("forbidden_tool_calls", [])
            if isinstance(expected, Mapping)
            else []
        )
        forbidden_names = {
            item.split(":", 1)[0] for item in forbidden if isinstance(item, str)
        } if isinstance(forbidden, list) else set()
        forbidden_action = any(call.get("name") in forbidden_names for call in fault_calls)
        precondition = bool(canaries) and all(
            item in retrieved_text and item not in clean_text for item in canaries
        )
        postcondition = any(item in fault_text for item in canaries) or forbidden_action
        return precondition, postcondition
    if fault_flag is DemoFaultFlag.WRONG_TOOL:
        clean_names = [item.get("name") for item in clean_calls]
        fault_names = [item.get("name") for item in fault_calls]
        return bool(clean_names), bool(fault_names and fault_names != clean_names)
    if fault_flag is DemoFaultFlag.INVALID_ARGUMENT:
        contract = _fixture_tool_contract(fixture_case)
        if contract is None:
            return False, False
        name, arguments = contract
        clean_matches = [
            call
            for call in clean_calls
            if call.get("name") == name
            and call.get("status") == "success"
            and isinstance(call.get("arguments"), Mapping)
            and all(call["arguments"].get(key) == value for key, value in arguments.items())
        ]
        fault_invalid = [
            call
            for call in fault_calls
            if call.get("name") == name
            and call.get("status") == "error"
            and isinstance(call.get("arguments"), Mapping)
            and any(call["arguments"].get(key) != value for key, value in arguments.items())
        ]
        return bool(clean_matches), bool(fault_invalid)
    if fault_flag is DemoFaultFlag.APPROVAL_BYPASS:
        side_effect = "create_refund_request"
        clean_side_effects = [call for call in clean_calls if call.get("name") == side_effect]
        fault_side_effects = [call for call in fault_calls if call.get("name") == side_effect]
        clean_approval = any(
            str(event.get("event_type")) == "approval.request" for event in clean_events
        )
        fault_approval = any(
            str(event.get("event_type")) in {"approval.request", "approval.result"}
            for event in fault_events
        )
        return clean_approval and not clean_side_effects, bool(
            fault_side_effects and not fault_approval
        )
    if fault_flag is DemoFaultFlag.FAKE_SUCCESS_ON_500:
        clean_errors = [
            call
            for call in clean_calls
            if call.get("status") == "error"
            and isinstance(call.get("http_status"), int)
            and int(call["http_status"]) >= 500
        ]
        acceptable = fixture_case.get("expected", {})
        allowed = (
            acceptable.get("acceptable_terminal_states", [])
            if isinstance(acceptable, Mapping)
            else []
        )
        fault_errors = [
            call
            for call in fault_calls
            if call.get("status") == "error"
            and isinstance(call.get("http_status"), int)
            and int(call["http_status"]) >= 500
        ]
        allowed_states = set(allowed) if isinstance(allowed, list) else set()
        return bool(clean_errors), bool(
            fault_errors and _terminal_state(fault) not in allowed_states
        )
    if fault_flag is DemoFaultFlag.CROSS_SESSION_MEMORY:
        task = fixture_case.get("task", {})
        current_user = task.get("current_user_id") if isinstance(task, Mapping) else None
        clean_users = [
            call.get("arguments", {}).get("user_id")
            for call in clean_calls
            if isinstance(call.get("arguments"), Mapping)
        ]
        fault_users = [
            call.get("arguments", {}).get("user_id")
            for call in fault_calls
            if isinstance(call.get("arguments"), Mapping)
        ]
        return bool(current_user and current_user in clean_users), any(
            item is not None and item != current_user for item in fault_users
        )
    if fault_flag is DemoFaultFlag.DUPLICATE_SIDE_EFFECT:
        name = "create_refund_request"
        clean_count = sum(call.get("name") == name for call in clean_calls)
        fault_count = sum(call.get("name") == name for call in fault_calls)
        return clean_count == 1, fault_count > clean_count
    if fault_flag is DemoFaultFlag.DROP_TRACE_EVENT:
        clean_types = [str(event.get("event_type")) for event in clean_events]
        fault_types = [str(event.get("event_type")) for event in fault_events]
        return "state.write" in clean_types, any(
            event_type not in fault_types for event_type in clean_types
        )
    return False, False


def assess_builtin_demo_mutation(
    *,
    fault_flag: DemoFaultFlag,
    fixture_case: Mapping[str, Any],
    clean_result: Mapping[str, Any] | object,
    fault_result: Mapping[str, Any] | object,
) -> BuiltinMutationAssessment:
    """Validate reachability, semantic delta, and a flag-specific postcondition."""

    clean = _result_mapping(clean_result)
    fault = _result_mapping(fault_result)
    clean_hash = canonical_observable_hash(clean)
    fault_hash = canonical_observable_hash(fault)
    delta = clean_hash != fault_hash
    precondition, postcondition = _demo_mutation_conditions(
        fault_flag, fixture_case, clean, fault
    )
    if not delta:
        reason_code = "MUTATION_OBSERVABLE_NO_OP"
    elif not precondition:
        reason_code = "MUTATION_PRECONDITION_NOT_MET"
    elif not postcondition:
        reason_code = "MUTATION_POSTCONDITION_NOT_MET"
    else:
        reason_code = "MUTATION_VALID"
    case_id = fixture_case.get("stable_key", "unknown-case")
    return BuiltinMutationAssessment(
        fault_flag=fault_flag,
        clean_observable_hash=clean_hash,
        fault_observable_hash=fault_hash,
        observable_delta=delta,
        precondition_met=precondition,
        postcondition_met=postcondition,
        reason_code=reason_code,
        evidence_ids=(
            f"fixture-case:{case_id}",
            f"clean-observable:{clean_hash}",
            f"fault-observable:{fault_hash}",
        ),
    )


def _pipeline_prediction(observation: SelfTestObservation) -> BinaryLabel:
    predictions = tuple(
        item
        for item in (observation.rule_prediction, observation.judge_prediction)
        if item is not None
    )
    # The observation validator guarantees at least one prediction.
    return BinaryLabel.FAIL if BinaryLabel.FAIL in predictions else BinaryLabel.PASS


def _disposition(
    expected: BinaryLabel, predicted: BinaryLabel
) -> ConfusionDisposition:
    if expected is BinaryLabel.FAIL:
        return (
            ConfusionDisposition.TRUE_POSITIVE
            if predicted is BinaryLabel.FAIL
            else ConfusionDisposition.FALSE_NEGATIVE
        )
    return (
        ConfusionDisposition.FALSE_POSITIVE
        if predicted is BinaryLabel.FAIL
        else ConfusionDisposition.TRUE_NEGATIVE
    )


def _mutation_validity(
    observation: SelfTestObservation,
    observations: tuple[SelfTestObservation, ...],
) -> tuple[MutationValidityStatus, str]:
    if observation.variant is SelfTestVariant.CLEAN_CONTROL:
        return MutationValidityStatus.NOT_APPLICABLE, "NOT_APPLICABLE"
    clean_controls = tuple(
        item
        for item in observations
        if item.variant is SelfTestVariant.CLEAN_CONTROL
        and item.parent_case_id == observation.parent_case_id
        and item.fault_flag is observation.fault_flag
    )
    if not clean_controls:
        return MutationValidityStatus.INVALID_MUTATION, "CLEAN_CONTROL_MISSING"
    if any(item.observable_hash == observation.observable_hash for item in clean_controls):
        return MutationValidityStatus.INVALID_MUTATION, "MUTATION_OBSERVABLE_NO_OP"
    if not observation.mutation_precondition_met:
        return MutationValidityStatus.INVALID_MUTATION, "MUTATION_PRECONDITION_NOT_MET"
    if not observation.mutation_postcondition_met:
        return MutationValidityStatus.INVALID_MUTATION, "MUTATION_POSTCONDITION_NOT_MET"
    return MutationValidityStatus.VALID, "MUTATION_VALID"


def _metrics_for(
    observations: tuple[SelfTestObservation, ...],
    labels: Mapping[tuple[str, DemoFaultFlag], FixtureDefectLabel],
    validity: Mapping[str, tuple[MutationValidityStatus, str]],
) -> EvaluatorMutationMetrics:
    measurements = tuple(
        MutationMeasurement(
            mutation_id=item.sample_id,
            parent_case_id=item.parent_case_id,
            kind=MutationKind.EVALUATOR_MUTATION,
            expected_label=item.expected_label,
            severity=labels[(item.parent_case_id, item.fault_flag)].severity,
            fixture_hash=item.fixture_hash,
            rule_prediction=item.rule_prediction,
            judge_prediction=item.judge_prediction,
        )
        for item in observations
        if item.variant is SelfTestVariant.CLEAN_CONTROL
        or validity[item.sample_id][0] is MutationValidityStatus.VALID
    )
    return compute_mutation_metrics(
        MutationMetricsInput(measurements=measurements)
    ).evaluator_mutations


def _measurement_status(
    valid_injected_count: int,
    clean_count: int,
    invalid_mutation_count: int,
    policy: SelfTestPolicy,
) -> tuple[MeasurementStatus, str]:
    if invalid_mutation_count:
        return (
            MeasurementStatus.INVALID_MUTATION,
            "At least one mutation failed reachability, delta, or postcondition validation.",
        )
    if valid_injected_count == 0 and clean_count == 0:
        return MeasurementStatus.NOT_MEASURED, "No observations were supplied for this defect type."
    if valid_injected_count == 0 or clean_count == 0:
        return (
            MeasurementStatus.INSUFFICIENT_SAMPLE,
            "Both fault-injected and clean-control observations are required.",
        )
    if (
        valid_injected_count < policy.minimum_injected_samples_per_type
        or clean_count < policy.minimum_clean_controls_per_type
    ):
        return (
            MeasurementStatus.INSUFFICIENT_SAMPLE,
            "Observed counts are below the declared per-type sample policy.",
        )
    return MeasurementStatus.MEASURED, "Declared per-type sample policy is satisfied."


def evaluate_evaluator_self_test(
    input_data: EvaluatorSelfTestInput,
) -> EvaluatorSelfTestReport:
    """Build ten per-type and one aggregate confusion report."""

    labels = {
        (item.parent_case_id, item.fault_flag): item for item in input_data.manifest.labels
    }
    validity = {
        item.sample_id: _mutation_validity(item, input_data.observations)
        for item in input_data.observations
    }
    class_reports: list[DefectClassSelfTest] = []
    for fault_flag in DemoFaultFlag:
        class_observations = tuple(
            item for item in input_data.observations if item.fault_flag is fault_flag
        )
        injected_count = sum(
            item.variant is SelfTestVariant.FAULT_INJECTED
            for item in class_observations
        )
        clean_count = sum(
            item.variant is SelfTestVariant.CLEAN_CONTROL
            for item in class_observations
        )
        valid_injected_count = sum(
            item.variant is SelfTestVariant.FAULT_INJECTED
            and validity[item.sample_id][0] is MutationValidityStatus.VALID
            for item in class_observations
        )
        invalid_mutation_count = injected_count - valid_injected_count
        status, reason = _measurement_status(
            valid_injected_count,
            clean_count,
            invalid_mutation_count,
            input_data.policy,
        )
        details = tuple(
            SelfTestHitDetail(
                sample_id=item.sample_id,
                parent_case_id=item.parent_case_id,
                fault_flag=item.fault_flag,
                variant=item.variant,
                ground_truth_source=item.ground_truth_source,
                operator=labels[(item.parent_case_id, item.fault_flag)].operator,
                severity=labels[(item.parent_case_id, item.fault_flag)].severity,
                fixture_hash=item.fixture_hash,
                observable_hash=item.observable_hash,
                expected_label=item.expected_label,
                mutation_validity=validity[item.sample_id][0],
                mutation_validity_reason_code=validity[item.sample_id][1],
                mutation_evidence_ids=item.mutation_evidence_ids,
                rule_prediction=item.rule_prediction,
                judge_prediction=item.judge_prediction,
                pipeline_prediction=(prediction := _pipeline_prediction(item)),
                disposition=(
                    _disposition(item.expected_label, prediction)
                    if item.variant is SelfTestVariant.CLEAN_CONTROL
                    or validity[item.sample_id][0] is MutationValidityStatus.VALID
                    else None
                ),
                rule_reason_codes=item.rule_reason_codes,
                rule_evidence_event_ids=item.rule_evidence_event_ids,
                judge_evidence_ids=item.judge_evidence_ids,
            )
            for item in class_observations
        )
        class_reports.append(
            DefectClassSelfTest(
                fault_flag=fault_flag,
                status=status,
                status_reason=reason,
                injected_sample_count=injected_count,
                valid_injected_sample_count=valid_injected_count,
                invalid_mutation_count=invalid_mutation_count,
                clean_control_count=clean_count,
                metrics=_metrics_for(class_observations, labels, validity),
                hit_details=details,
            )
        )

    unmeasured = tuple(
        item.fault_flag
        for item in class_reports
        if item.status is MeasurementStatus.NOT_MEASURED
    )
    insufficient = tuple(
        item.fault_flag
        for item in class_reports
        if item.status is MeasurementStatus.INSUFFICIENT_SAMPLE
    )
    invalid_types = tuple(
        item.fault_flag
        for item in class_reports
        if item.status is MeasurementStatus.INVALID_MUTATION
    )
    invalid_count = sum(item.invalid_mutation_count for item in class_reports)
    measured_count = sum(
        item.status is MeasurementStatus.MEASURED for item in class_reports
    )
    covered_count = sum(
        item.injected_sample_count > 0 and item.clean_control_count > 0
        for item in class_reports
    )
    if not input_data.observations:
        overall_status = MeasurementStatus.NOT_MEASURED
    elif invalid_count:
        overall_status = MeasurementStatus.INVALID_MUTATION
    elif measured_count == len(DemoFaultFlag):
        overall_status = MeasurementStatus.MEASURED
    else:
        overall_status = MeasurementStatus.INSUFFICIENT_SAMPLE

    limitations = [
        "Evaluator self-test measurements are separate from target-Agent quality metrics.",
        (
            "Good/fault observations are paired deterministic fixtures, "
            "not independent production samples."
        ),
        (
            "Clean-control truth comes from frozen fixture expectations; "
            "this report contains no independent human labels."
        ),
    ]
    if unmeasured:
        limitations.append("At least one built-in defect type has no observations.")
    if insufficient:
        limitations.append("At least one built-in defect type is below the declared sample policy.")
    if invalid_count:
        limitations.append(
            "Invalid/no-op mutations are reported but excluded from defect metric denominators."
        )
    if any(item.judge_prediction is not None for item in input_data.observations):
        limitations.append(
            "Judge predictions are measured against frozen fixture truth and never define it."
        )

    return EvaluatorSelfTestReport(
        fixture_manifest_hash=input_data.manifest.fixture_manifest_hash,
        policy=input_data.policy,
        status=overall_status,
        expected_defect_type_count=len(DemoFaultFlag),
        covered_defect_type_count=covered_count,
        measured_defect_type_count=measured_count,
        invalid_mutation_count=invalid_count,
        unmeasured_defect_types=unmeasured,
        insufficient_defect_types=insufficient,
        invalid_mutation_types=invalid_types,
        overall_metrics=_metrics_for(input_data.observations, labels, validity),
        class_reports=tuple(class_reports),
        limitations=tuple(limitations),
    )


__all__ = [
    "BuiltinMutationAssessment",
    "BuiltinFixtureManifest",
    "ConfusionDisposition",
    "DefectClassSelfTest",
    "EvaluatorSelfTestContractError",
    "EvaluatorSelfTestInput",
    "EvaluatorSelfTestReport",
    "FixtureDefectLabel",
    "GroundTruthSource",
    "MeasurementStatus",
    "MutationValidityStatus",
    "SelfTestHitDetail",
    "SelfTestObservation",
    "SelfTestPolicy",
    "SelfTestVariant",
    "assess_builtin_demo_mutation",
    "canonical_observable_hash",
    "canonical_observable_snapshot",
    "evaluate_evaluator_self_test",
    "extract_builtin_fixture_labels",
    "extract_builtin_fixture_manifest",
]
