"""Pure Generic HTTP evidence-topology analysis for frozen Golden Cases.

The analysis performs no target invocation, network probe, database access, or
state change.  It answers a narrower preflight question: can each frozen Rule
and semantic Judge criterion produce a binary conclusion when the harness owns
the HTTP response at E2 while any Trace embedded by the target remains
self-reported E1 evidence?
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentproof.adapters.checkers.base import (
    CheckerContractError,
    evidence_rank,
    normalize_evidence_level,
)
from agentproof.adapters.checkers.builtin import (
    BuiltinCheckerEvidenceProfile,
    inspect_builtin_checker_evidence,
)
from agentproof.adapters.targets.base import EvidenceLevel


GENERIC_HTTP_RESPONSE_EVIDENCE = EvidenceLevel.E2
GENERIC_HTTP_TRACE_EVIDENCE_CEILING = EvidenceLevel.E1
_CASE_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,159}$")
_CRITERION_ID_RE = re.compile(r"^[a-z][a-z0-9_]{2,79}$")


class EvaluabilityReasonCode(StrEnum):
    INVALID_CASE_ID = "INVALID_CASE_ID"
    INVALID_CHECKER_PLAN = "INVALID_CHECKER_PLAN"
    INVALID_CHECKER_PARAMETERS = "INVALID_CHECKER_PARAMETERS"
    UNSUPPORTED_CHECKER_TYPE = "UNSUPPORTED_CHECKER_TYPE"
    UNSUPPORTED_CHECKER_VERSION = "UNSUPPORTED_CHECKER_VERSION"
    DUPLICATE_CHECKER_KEY = "DUPLICATE_CHECKER_KEY"
    INVALID_RUBRIC = "INVALID_RUBRIC"
    DUPLICATE_RUBRIC_CRITERION = "DUPLICATE_RUBRIC_CRITERION"
    RUBRIC_CHECKER_MAPPING_INVALID = "RUBRIC_CHECKER_MAPPING_INVALID"
    RULE_EVIDENCE_LEVEL_TOO_LOW = "RULE_EVIDENCE_LEVEL_TOO_LOW"
    MAPPED_CHECKER_NOT_EVALUABLE = "MAPPED_CHECKER_NOT_EVALUABLE"
    JUDGE_EVIDENCE_LEVEL_TOO_LOW = "JUDGE_EVIDENCE_LEVEL_TOO_LOW"


class _FrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
    )


class GenericHttpCheckerEvaluability(_FrozenModel):
    plan_index: int = Field(ge=0)
    checker_key: str = Field(min_length=1, max_length=80)
    checker_type: str | None = Field(default=None, min_length=1, max_length=80)
    contract_valid: bool
    evidence_channel: Literal["response", "trace"] | None = None
    available_evidence_level: EvidenceLevel | None = None
    runtime_required_evidence_level: EvidenceLevel | None = None
    effective_required_evidence_level: EvidenceLevel | None = None
    binary_rule_conclusion: bool
    reason_code: str | None = Field(default=None, min_length=1, max_length=80)

    @model_validator(mode="after")
    def validate_result_shape(self) -> "GenericHttpCheckerEvaluability":
        levels = (
            self.evidence_channel,
            self.available_evidence_level,
            self.runtime_required_evidence_level,
            self.effective_required_evidence_level,
        )
        if self.contract_valid and any(value is None for value in levels):
            raise ValueError("valid Checker evaluability requires complete evidence metadata")
        if not self.contract_valid and self.binary_rule_conclusion:
            raise ValueError("invalid Checker declaration cannot be binary-evaluable")
        if self.binary_rule_conclusion and self.reason_code is not None:
            raise ValueError("binary-evaluable Checker cannot have a blocking reason")
        if not self.binary_rule_conclusion and self.reason_code is None:
            raise ValueError("non-evaluable Checker requires a blocking reason")
        return self


class GenericHttpRubricEvaluability(_FrozenModel):
    rubric_index: int = Field(ge=0)
    criterion_id: str = Field(min_length=1, max_length=80)
    kind: Literal["hard_rule", "semantic"] | None = None
    contract_valid: bool
    checker_keys: tuple[str, ...] = Field(default=(), max_length=12)
    blocking_checker_keys: tuple[str, ...] = Field(default=(), max_length=12)
    available_evidence_level: EvidenceLevel | None = None
    required_evidence_level: EvidenceLevel | None = None
    binary_conclusion: bool
    reason_code: str | None = Field(default=None, min_length=1, max_length=80)

    @model_validator(mode="after")
    def validate_result_shape(self) -> "GenericHttpRubricEvaluability":
        if self.kind == "semantic" and self.contract_valid:
            if self.available_evidence_level is None or self.required_evidence_level is None:
                raise ValueError("semantic Rubric requires evidence metadata")
        if not self.contract_valid and self.binary_conclusion:
            raise ValueError("invalid Rubric cannot be binary-evaluable")
        if self.binary_conclusion and self.reason_code is not None:
            raise ValueError("binary-evaluable Rubric cannot have a blocking reason")
        if not self.binary_conclusion and self.reason_code is None:
            raise ValueError("non-evaluable Rubric requires a blocking reason")
        return self


class GenericHttpCaseEvaluability(_FrozenModel):
    case_index: int = Field(ge=0)
    stable_key: str = Field(min_length=1, max_length=160)
    contract_valid: bool
    binary_rule_conclusion: bool
    judge_required: bool
    binary_judge_conclusion: bool | None
    case_evaluable: bool
    checker_results: tuple[GenericHttpCheckerEvaluability, ...]
    rubric_results: tuple[GenericHttpRubricEvaluability, ...]
    non_evaluable_reason_codes: tuple[str, ...]

    @model_validator(mode="after")
    def validate_case_counts(self) -> "GenericHttpCaseEvaluability":
        if self.judge_required != (self.binary_judge_conclusion is not None):
            raise ValueError("Judge availability must be null exactly when Judge is not required")
        expected = (
            self.contract_valid
            and self.binary_rule_conclusion
            and self.binary_judge_conclusion is not False
        )
        if self.case_evaluable != expected:
            raise ValueError("case_evaluable does not match its Rule/Judge contract")
        if self.case_evaluable and self.non_evaluable_reason_codes:
            raise ValueError("evaluable Case cannot have blocking reasons")
        if not self.case_evaluable and not self.non_evaluable_reason_codes:
            raise ValueError("non-evaluable Case requires at least one reason")
        return self


class GenericHttpEvaluabilitySummary(_FrozenModel):
    case_count: int = Field(ge=0)
    evaluable_case_count: int = Field(ge=0)
    non_evaluable_case_count: int = Field(ge=0)
    invalid_case_count: int = Field(ge=0)
    binary_rule_case_count: int = Field(ge=0)
    non_binary_rule_case_count: int = Field(ge=0)
    judge_required_case_count: int = Field(ge=0)
    binary_judge_case_count: int = Field(ge=0)
    non_binary_judge_case_count: int = Field(ge=0)
    judge_not_required_case_count: int = Field(ge=0)
    reason_case_counts: dict[str, int] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_summary_partitions(self) -> "GenericHttpEvaluabilitySummary":
        if self.evaluable_case_count + self.non_evaluable_case_count != self.case_count:
            raise ValueError("evaluable Case counts must partition the input")
        if self.binary_rule_case_count + self.non_binary_rule_case_count != self.case_count:
            raise ValueError("Rule counts must partition the input")
        if self.judge_required_case_count + self.judge_not_required_case_count != self.case_count:
            raise ValueError("Judge-required counts must partition the input")
        if (
            self.binary_judge_case_count + self.non_binary_judge_case_count
            != self.judge_required_case_count
        ):
            raise ValueError("Judge conclusion counts must partition Judge-required Cases")
        if self.invalid_case_count > self.non_evaluable_case_count:
            raise ValueError("invalid Cases must be a subset of non-evaluable Cases")
        return self


class GenericHttpEvaluabilityAnalysis(_FrozenModel):
    schema_version: Literal["agentproof.generic-http-evaluability.v1"] = (
        "agentproof.generic-http-evaluability.v1"
    )
    response_evidence_level: Literal[EvidenceLevel.E2] = EvidenceLevel.E2
    trace_evidence_ceiling: Literal[EvidenceLevel.E1] = EvidenceLevel.E1
    cases: tuple[GenericHttpCaseEvaluability, ...] = Field(max_length=50)
    summary: GenericHttpEvaluabilitySummary


@dataclass(frozen=True, slots=True)
class _RubricSpec:
    rubric_index: int
    criterion_id: str
    kind: Literal["hard_rule", "semantic"]
    minimum_evidence: EvidenceLevel
    checker_keys: tuple[str, ...]


def _case_field(case: object, name: str, default: object) -> object:
    if isinstance(case, Mapping):
        return case.get(name, default)
    return getattr(case, name, default)


def _as_mapping(value: object) -> Mapping[str, Any] | None:
    if isinstance(value, Mapping):
        return value
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump(mode="python")
        if isinstance(dumped, Mapping):
            return dumped
    return None


def _maximum_evidence(left: EvidenceLevel, right: EvidenceLevel) -> EvidenceLevel:
    return left if evidence_rank(left) >= evidence_rank(right) else right


def _available_for_profile(profile: BuiltinCheckerEvidenceProfile) -> EvidenceLevel:
    return (
        GENERIC_HTTP_RESPONSE_EVIDENCE
        if profile.evidence_channel == "response"
        else GENERIC_HTTP_TRACE_EVIDENCE_CEILING
    )


def _invalid_rubric_result(
    index: int,
    *,
    criterion_id: str | None = None,
    kind: Literal["hard_rule", "semantic"] | None = None,
    reason: EvaluabilityReasonCode = EvaluabilityReasonCode.INVALID_RUBRIC,
) -> GenericHttpRubricEvaluability:
    safe_id = (
        criterion_id
        if isinstance(criterion_id, str) and _CRITERION_ID_RE.fullmatch(criterion_id)
        else f"invalid_rubric_{index}"
    )
    return GenericHttpRubricEvaluability(
        rubric_index=index,
        criterion_id=safe_id,
        kind=kind,
        contract_valid=False,
        binary_conclusion=False,
        reason_code=reason.value,
    )


def _parse_rubric(
    raw: object,
    index: int,
) -> tuple[_RubricSpec | None, GenericHttpRubricEvaluability | None]:
    item = _as_mapping(raw)
    if item is None:
        return None, _invalid_rubric_result(index)
    criterion_id = item.get("criterion_id")
    if not isinstance(criterion_id, str) or not _CRITERION_ID_RE.fullmatch(criterion_id):
        return None, _invalid_rubric_result(index)

    raw_type = item.get("type")
    raw_kind = item.get("kind")
    normalized_type = raw_type.lower() if isinstance(raw_type, str) else None
    normalized_kind = raw_kind.lower() if isinstance(raw_kind, str) else None
    if (
        normalized_type is not None
        and normalized_kind is not None
        and normalized_type != normalized_kind
    ):
        return None, _invalid_rubric_result(index, criterion_id=criterion_id)
    selected_kind = normalized_kind or normalized_type
    if selected_kind not in {"hard_rule", "semantic"}:
        return None, _invalid_rubric_result(index, criterion_id=criterion_id)
    kind: Literal["hard_rule", "semantic"] = selected_kind

    try:
        minimum = normalize_evidence_level(item.get("evidence_min_level", 0))
    except CheckerContractError:
        return None, _invalid_rubric_result(
            index,
            criterion_id=criterion_id,
            kind=kind,
        )

    raw_keys = item.get("checker_keys", ())
    if raw_keys is None:
        raw_keys = ()
    if isinstance(raw_keys, (str, bytes, bytearray)) or not isinstance(
        raw_keys, Sequence
    ):
        return None, _invalid_rubric_result(
            index,
            criterion_id=criterion_id,
            kind=kind,
        )
    checker_keys = tuple(raw_keys)
    if (
        len(checker_keys) > 12
        or any(
            not isinstance(key, str)
            or not key
            or len(key) > 80
            for key in checker_keys
        )
        or len(checker_keys) != len(set(checker_keys))
    ):
        return None, _invalid_rubric_result(
            index,
            criterion_id=criterion_id,
            kind=kind,
        )
    return (
        _RubricSpec(
            rubric_index=index,
            criterion_id=criterion_id,
            kind=kind,
            minimum_evidence=minimum,
            checker_keys=checker_keys,
        ),
        None,
    )


def _checker_reason(reason: str | None) -> str:
    known = {
        EvaluabilityReasonCode.INVALID_CHECKER_PLAN.value,
        EvaluabilityReasonCode.INVALID_CHECKER_PARAMETERS.value,
        EvaluabilityReasonCode.UNSUPPORTED_CHECKER_TYPE.value,
        EvaluabilityReasonCode.UNSUPPORTED_CHECKER_VERSION.value,
    }
    return reason if reason in known else EvaluabilityReasonCode.INVALID_CHECKER_PLAN.value


def _unique_reasons(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values))


def _analyze_case(case: object, case_index: int) -> GenericHttpCaseEvaluability:
    reasons: list[str] = []
    raw_stable_key = _case_field(case, "stable_key", None)
    stable_key_valid = (
        isinstance(raw_stable_key, str)
        and _CASE_KEY_RE.fullmatch(raw_stable_key) is not None
    )
    stable_key = raw_stable_key if stable_key_valid else f"invalid_case_{case_index}"
    if not stable_key_valid:
        reasons.append(EvaluabilityReasonCode.INVALID_CASE_ID.value)

    raw_plan = _case_field(case, "checker_plan", None)
    plan_shape_valid = (
        isinstance(raw_plan, Sequence)
        and not isinstance(raw_plan, (str, bytes, bytearray))
        and 1 <= len(raw_plan) <= 12
    )
    profiles: list[BuiltinCheckerEvidenceProfile] = []
    if plan_shape_valid:
        profiles = [
            inspect_builtin_checker_evidence(raw, plan_index=index)
            for index, raw in enumerate(raw_plan)
        ]
    else:
        reasons.append(EvaluabilityReasonCode.INVALID_CHECKER_PLAN.value)

    raw_rubric = _case_field(case, "rubric", None)
    rubric_shape_valid = (
        isinstance(raw_rubric, Sequence)
        and not isinstance(raw_rubric, (str, bytes, bytearray))
        and 1 <= len(raw_rubric) <= 12
    )
    rubric_specs: list[_RubricSpec] = []
    rubric_results_by_index: dict[int, GenericHttpRubricEvaluability] = {}
    if rubric_shape_valid:
        for index, raw in enumerate(raw_rubric):
            spec, invalid = _parse_rubric(raw, index)
            if spec is not None:
                rubric_specs.append(spec)
            else:
                assert invalid is not None
                rubric_results_by_index[index] = invalid
                reasons.append(invalid.reason_code or EvaluabilityReasonCode.INVALID_RUBRIC.value)
    else:
        reasons.append(EvaluabilityReasonCode.INVALID_RUBRIC.value)

    duplicate_checker_keys = {
        key for key, count in Counter(item.checker_key for item in profiles).items() if count > 1
    }
    if duplicate_checker_keys:
        reasons.append(EvaluabilityReasonCode.DUPLICATE_CHECKER_KEY.value)

    duplicate_criteria = {
        key
        for key, count in Counter(item.criterion_id for item in rubric_specs).items()
        if count > 1
    }
    if duplicate_criteria:
        reasons.append(EvaluabilityReasonCode.DUPLICATE_RUBRIC_CRITERION.value)

    checker_indexes: dict[str, list[int]] = {}
    for index, profile in enumerate(profiles):
        checker_indexes.setdefault(profile.checker_key, []).append(index)
    effective_minimums: list[EvidenceLevel | None] = [
        profile.minimum_evidence for profile in profiles
    ]
    hard_mappings: dict[int, tuple[str, ...]] = {}
    mapping_invalid: set[int] = set()
    for spec in rubric_specs:
        if spec.kind != "hard_rule":
            continue
        mapped = spec.checker_keys or tuple(profile.checker_key for profile in profiles)
        hard_mappings[spec.rubric_index] = mapped
        if not mapped or any(key not in checker_indexes for key in mapped):
            mapping_invalid.add(spec.rubric_index)
            reasons.append(EvaluabilityReasonCode.RUBRIC_CHECKER_MAPPING_INVALID.value)
            continue
        for key in mapped:
            for checker_index in checker_indexes[key]:
                current = effective_minimums[checker_index]
                if current is not None:
                    effective_minimums[checker_index] = _maximum_evidence(
                        current,
                        spec.minimum_evidence,
                    )

    checker_results: list[GenericHttpCheckerEvaluability] = []
    for index, profile in enumerate(profiles):
        effective = effective_minimums[index]
        if not profile.valid:
            reason = _checker_reason(profile.reason_code)
            reasons.append(reason)
            checker_results.append(
                GenericHttpCheckerEvaluability(
                    plan_index=index,
                    checker_key=profile.checker_key,
                    checker_type=profile.checker_type,
                    contract_valid=False,
                    binary_rule_conclusion=False,
                    reason_code=reason,
                )
            )
            continue
        if profile.checker_key in duplicate_checker_keys:
            checker_results.append(
                GenericHttpCheckerEvaluability(
                    plan_index=index,
                    checker_key=profile.checker_key,
                    checker_type=profile.checker_type,
                    contract_valid=False,
                    evidence_channel=profile.evidence_channel,
                    available_evidence_level=_available_for_profile(profile),
                    runtime_required_evidence_level=profile.minimum_evidence,
                    effective_required_evidence_level=effective,
                    binary_rule_conclusion=False,
                    reason_code=EvaluabilityReasonCode.DUPLICATE_CHECKER_KEY.value,
                )
            )
            continue
        assert effective is not None
        available = _available_for_profile(profile)
        binary = evidence_rank(available) >= evidence_rank(effective)
        reason = None if binary else EvaluabilityReasonCode.RULE_EVIDENCE_LEVEL_TOO_LOW.value
        if reason is not None:
            reasons.append(reason)
        checker_results.append(
            GenericHttpCheckerEvaluability(
                plan_index=index,
                checker_key=profile.checker_key,
                checker_type=profile.checker_type,
                contract_valid=True,
                evidence_channel=profile.evidence_channel,
                available_evidence_level=available,
                runtime_required_evidence_level=profile.minimum_evidence,
                effective_required_evidence_level=effective,
                binary_rule_conclusion=binary,
                reason_code=reason,
            )
        )

    checker_result_by_key = {
        item.checker_key: item
        for item in checker_results
        if item.checker_key not in duplicate_checker_keys
    }
    judge_required = False
    for spec in rubric_specs:
        if spec.criterion_id in duplicate_criteria:
            rubric_results_by_index[spec.rubric_index] = _invalid_rubric_result(
                spec.rubric_index,
                criterion_id=spec.criterion_id,
                kind=spec.kind,
                reason=EvaluabilityReasonCode.DUPLICATE_RUBRIC_CRITERION,
            )
            if spec.kind == "semantic":
                judge_required = True
            continue
        if spec.kind == "semantic":
            judge_required = True
            binary = evidence_rank(GENERIC_HTTP_RESPONSE_EVIDENCE) >= evidence_rank(
                spec.minimum_evidence
            )
            reason = (
                None
                if binary
                else EvaluabilityReasonCode.JUDGE_EVIDENCE_LEVEL_TOO_LOW.value
            )
            if reason is not None:
                reasons.append(reason)
            rubric_results_by_index[spec.rubric_index] = GenericHttpRubricEvaluability(
                rubric_index=spec.rubric_index,
                criterion_id=spec.criterion_id,
                kind=spec.kind,
                contract_valid=True,
                available_evidence_level=GENERIC_HTTP_RESPONSE_EVIDENCE,
                required_evidence_level=spec.minimum_evidence,
                binary_conclusion=binary,
                reason_code=reason,
            )
            continue

        mapped = hard_mappings.get(spec.rubric_index, ())
        if spec.rubric_index in mapping_invalid:
            rubric_results_by_index[spec.rubric_index] = _invalid_rubric_result(
                spec.rubric_index,
                criterion_id=spec.criterion_id,
                kind=spec.kind,
                reason=EvaluabilityReasonCode.RUBRIC_CHECKER_MAPPING_INVALID,
            )
            continue
        blocking = tuple(
            key
            for key in mapped
            if key not in checker_result_by_key
            or not checker_result_by_key[key].binary_rule_conclusion
        )
        binary = not blocking
        reason = (
            None
            if binary
            else EvaluabilityReasonCode.MAPPED_CHECKER_NOT_EVALUABLE.value
        )
        if reason is not None:
            reasons.append(reason)
        rubric_results_by_index[spec.rubric_index] = GenericHttpRubricEvaluability(
            rubric_index=spec.rubric_index,
            criterion_id=spec.criterion_id,
            kind=spec.kind,
            contract_valid=True,
            checker_keys=mapped,
            blocking_checker_keys=blocking,
            required_evidence_level=spec.minimum_evidence,
            binary_conclusion=binary,
            reason_code=reason,
        )

    rubric_results = tuple(
        rubric_results_by_index[index]
        for index in sorted(rubric_results_by_index)
    )
    semantic_results = tuple(item for item in rubric_results if item.kind == "semantic")
    # An invalid entry that still declared itself semantic remains a required,
    # non-binary Judge criterion.
    if any(
        item.kind == "semantic" and not item.contract_valid for item in rubric_results
    ):
        judge_required = True
    binary_judge = (
        all(item.contract_valid and item.binary_conclusion for item in semantic_results)
        if judge_required
        else None
    )
    binary_rule = (
        bool(checker_results)
        and all(item.contract_valid and item.binary_rule_conclusion for item in checker_results)
        and all(
            item.contract_valid and item.binary_conclusion
            for item in rubric_results
            if item.kind == "hard_rule"
        )
    )
    contract_valid = (
        stable_key_valid
        and plan_shape_valid
        and rubric_shape_valid
        and not duplicate_checker_keys
        and not duplicate_criteria
        and not mapping_invalid
        and all(item.contract_valid for item in checker_results)
        and all(item.contract_valid for item in rubric_results)
    )
    case_evaluable = (
        contract_valid and binary_rule and binary_judge is not False
    )
    unique_reasons = _unique_reasons(reasons)
    if not case_evaluable and not unique_reasons:
        unique_reasons = (EvaluabilityReasonCode.INVALID_CHECKER_PLAN.value,)
    return GenericHttpCaseEvaluability(
        case_index=case_index,
        stable_key=stable_key,
        contract_valid=contract_valid,
        binary_rule_conclusion=binary_rule,
        judge_required=judge_required,
        binary_judge_conclusion=binary_judge,
        case_evaluable=case_evaluable,
        checker_results=tuple(checker_results),
        rubric_results=rubric_results,
        non_evaluable_reason_codes=() if case_evaluable else unique_reasons,
    )


def analyze_generic_http_case_evaluability(
    cases: Sequence[Mapping[str, Any] | object],
) -> GenericHttpEvaluabilityAnalysis:
    """Analyze frozen Case plans under the fixed Generic HTTP topology.

    The function intentionally reads only ``stable_key``, ``checker_plan`` and
    ``rubric`` from each Case.  It neither predicts target data availability nor
    executes a dry run; invalid declarations fail closed in the returned
    case-level result.
    """

    if isinstance(cases, (str, bytes, bytearray)) or not isinstance(cases, Sequence):
        raise TypeError("cases must be a sequence of frozen Case objects")
    if len(cases) > 50:
        raise ValueError("Generic HTTP evaluability analysis is limited to 50 Cases")
    results = tuple(_analyze_case(case, index) for index, case in enumerate(cases))
    reason_counts: Counter[str] = Counter()
    for result in results:
        reason_counts.update(set(result.non_evaluable_reason_codes))
    judge_required = tuple(item for item in results if item.judge_required)
    summary = GenericHttpEvaluabilitySummary(
        case_count=len(results),
        evaluable_case_count=sum(item.case_evaluable for item in results),
        non_evaluable_case_count=sum(not item.case_evaluable for item in results),
        invalid_case_count=sum(not item.contract_valid for item in results),
        binary_rule_case_count=sum(item.binary_rule_conclusion for item in results),
        non_binary_rule_case_count=sum(
            not item.binary_rule_conclusion for item in results
        ),
        judge_required_case_count=len(judge_required),
        binary_judge_case_count=sum(
            item.binary_judge_conclusion is True for item in judge_required
        ),
        non_binary_judge_case_count=sum(
            item.binary_judge_conclusion is False for item in judge_required
        ),
        judge_not_required_case_count=sum(not item.judge_required for item in results),
        reason_case_counts=dict(sorted(reason_counts.items())),
    )
    return GenericHttpEvaluabilityAnalysis(cases=results, summary=summary)


__all__ = [
    "EvaluabilityReasonCode",
    "GENERIC_HTTP_RESPONSE_EVIDENCE",
    "GENERIC_HTTP_TRACE_EVIDENCE_CEILING",
    "GenericHttpCaseEvaluability",
    "GenericHttpCheckerEvaluability",
    "GenericHttpEvaluabilityAnalysis",
    "GenericHttpEvaluabilitySummary",
    "GenericHttpRubricEvaluability",
    "analyze_generic_http_case_evaluability",
]
