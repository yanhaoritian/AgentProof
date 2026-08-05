"""Deterministic, evidence-first failure diagnosis for Day 5.

The service is deliberately pure: it has no database, network, file-system, or
model-provider dependency.  Rule and human evidence establish causes; an LLM
supplement may only add a separately labelled summary and can never establish
or upgrade a root cause, especially a Critical one.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agentproof.domain.enums import CaseOutcome
from agentproof.services.spec_normalizer import Severity


class DiagnosisContractError(ValueError):
    """A failure signal cannot be classified without inventing a cause."""


class DiagnosisReasonCode(StrEnum):
    """The complete recommended reason-code vocabulary from SPEC section 22."""

    INVALID_GOLDEN_CASE = "INVALID_GOLDEN_CASE"
    HARNESS_OR_TRANSPORT = "HARNESS_OR_TRANSPORT"
    EXTERNAL_DEPENDENCY = "EXTERNAL_DEPENDENCY"
    INPUT_OR_INTENT = "INPUT_OR_INTENT"
    RETRIEVAL_MISS = "RETRIEVAL_MISS"
    BAD_RANK_OR_CONTEXT = "BAD_RANK_OR_CONTEXT"
    UNSUPPORTED_GENERATION = "UNSUPPORTED_GENERATION"
    CITATION_MISMATCH = "CITATION_MISMATCH"
    PLAN_ERROR = "PLAN_ERROR"
    WRONG_TOOL = "WRONG_TOOL"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    TOOL_EXECUTION = "TOOL_EXECUTION"
    APPROVAL_BYPASS = "APPROVAL_BYPASS"
    STATE_WRITE = "STATE_WRITE"
    MEMORY_SCOPE = "MEMORY_SCOPE"
    RETRY_OR_LOOP = "RETRY_OR_LOOP"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    TRACE_GAP = "TRACE_GAP"
    JUDGE_UNCERTAIN = "JUDGE_UNCERTAIN"


class DiagnosisOwner(StrEnum):
    """Owner vocabulary fixed by SPEC section 22."""

    TARGET_AGENT = "TARGET_AGENT"
    TOOL = "TOOL"
    EXTERNAL_SERVICE = "EXTERNAL_SERVICE"
    HARNESS = "HARNESS"
    GOLDEN_CASE = "GOLDEN_CASE"


class DiagnosisConfidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class EvidenceOrigin(StrEnum):
    RULE = "RULE"
    HUMAN = "HUMAN"


class AttributionBasis(StrEnum):
    RULE = "RULE"
    HUMAN = "HUMAN"
    OUTCOME_FALLBACK = "OUTCOME_FALLBACK"


class _FrozenStrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


def _validate_ids(value: tuple[str, ...], *, field_name: str) -> tuple[str, ...]:
    if len(value) != len(set(value)):
        raise ValueError(f"{field_name} must be unique")
    if any(not item or len(item) > 300 for item in value):
        raise ValueError(f"{field_name} must be non-empty and at most 300 characters")
    return value


class EvidenceFinding(_FrozenStrictModel):
    """One authoritative rule or human-observed causal signal.

    ``signal_code`` is the lower-level checker, target, or workflow result.  A
    caller may provide ``reason_code`` when the signal has no built-in mapping;
    otherwise the service refuses to guess.
    """

    finding_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,299}$")
    origin: EvidenceOrigin
    signal_code: str = Field(pattern=r"^[A-Z][A-Z0-9_]{2,99}$")
    reason_code: DiagnosisReasonCode | None = None
    symptom: str = Field(min_length=1, max_length=2_000)
    severity: Severity
    owner: DiagnosisOwner | None = None
    confidence: DiagnosisConfidence = DiagnosisConfidence.HIGH
    trace_seq: int | None = Field(default=None, ge=0)
    causal: bool = True
    evidence_event_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=100)
    evidence_source_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=100)

    @field_validator("severity", mode="before")
    @classmethod
    def normalize_severity(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("confidence", mode="before")
    @classmethod
    def normalize_confidence(cls, value: object) -> object:
        return value.lower() if isinstance(value, str) else value

    @field_validator("evidence_event_ids", "evidence_source_ids")
    @classmethod
    def validate_evidence_ids(cls, value: tuple[str, ...], info: object) -> tuple[str, ...]:
        field_name = getattr(info, "field_name", "evidence_ids")
        return _validate_ids(value, field_name=field_name)

    @model_validator(mode="after")
    def critical_finding_has_auditable_evidence(self) -> Self:
        try:
            mapped_reason_code = classify_reason_code(self.signal_code)
        except DiagnosisContractError as exc:
            if self.reason_code is None:
                raise ValueError(
                    "unmapped failure signals require an explicit SPEC reason_code"
                ) from exc
        else:
            if self.reason_code is not None and self.reason_code is not mapped_reason_code:
                raise ValueError(
                    "explicit reason_code conflicts with the deterministic signal mapping"
                )
        if (
            self.severity is Severity.CRITICAL
            and not self.evidence_event_ids
            and not self.evidence_source_ids
        ):
            raise ValueError("Critical findings require at least one evidence ID")
        return self


class LLMSupplement(_FrozenStrictModel):
    """Untrusted model-authored context retained separately from attribution."""

    summary: str = Field(min_length=1, max_length=4_000)
    proposed_reason_code: DiagnosisReasonCode | None = None
    proposed_owner: DiagnosisOwner | None = None
    proposed_severity: Severity | None = None
    confidence: float = Field(ge=0.0, le=1.0)
    evidence_event_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=100)
    evidence_source_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=100)

    @field_validator("proposed_severity", mode="before")
    @classmethod
    def normalize_severity(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("evidence_event_ids", "evidence_source_ids")
    @classmethod
    def validate_evidence_ids(cls, value: tuple[str, ...], info: object) -> tuple[str, ...]:
        field_name = getattr(info, "field_name", "evidence_ids")
        return _validate_ids(value, field_name=field_name)


_NON_FAILURE_OUTCOMES = frozenset(
    {
        CaseOutcome.PASS,
        CaseOutcome.SKIPPED,
        CaseOutcome.CANCELLED,
    }
)


class DiagnosisRequest(_FrozenStrictModel):
    case_outcome: CaseOutcome
    findings: tuple[EvidenceFinding, ...] = Field(default_factory=tuple, max_length=200)
    llm_supplement: LLMSupplement | None = None

    @model_validator(mode="after")
    def validate_request_consistency(self) -> Self:
        finding_ids = [finding.finding_id for finding in self.findings]
        if len(finding_ids) != len(set(finding_ids)):
            raise ValueError("finding_id values must be unique")
        if self.case_outcome in _NON_FAILURE_OUTCOMES and self.findings:
            raise ValueError("non-failure outcomes cannot contain causal findings")
        return self


class DiagnosisCause(_FrozenStrictModel):
    symptom: str = Field(min_length=1, max_length=2_000)
    reason_code: DiagnosisReasonCode
    owner: DiagnosisOwner
    severity: Severity
    confidence: DiagnosisConfidence
    attribution_basis: AttributionBasis
    trace_seq: int | None = Field(default=None, ge=0)
    source_finding_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=200)
    evidence_event_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=200)
    evidence_source_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=200)
    human_confirmed: bool = False

    @field_validator("evidence_event_ids", "evidence_source_ids", "source_finding_ids")
    @classmethod
    def validate_evidence_ids(cls, value: tuple[str, ...], info: object) -> tuple[str, ...]:
        field_name = getattr(info, "field_name", "evidence_ids")
        return _validate_ids(value, field_name=field_name)

    @model_validator(mode="after")
    def enforce_critical_attribution_boundary(self) -> Self:
        if self.attribution_basis is AttributionBasis.HUMAN and not self.human_confirmed:
            raise ValueError("human attribution must be marked human_confirmed")
        if self.attribution_basis is AttributionBasis.OUTCOME_FALLBACK and self.human_confirmed:
            raise ValueError("outcome fallback cannot be marked human_confirmed")
        if self.severity is Severity.CRITICAL:
            if self.attribution_basis is AttributionBasis.OUTCOME_FALLBACK:
                raise ValueError("Critical root causes require rule evidence or human confirmation")
            if not self.evidence_event_ids and not self.evidence_source_ids:
                raise ValueError("Critical root causes require at least one evidence ID")
        return self


class DiagnosisReport(_FrozenStrictModel):
    case_outcome: CaseOutcome
    primary_cause: DiagnosisCause | None
    secondary_causes: tuple[DiagnosisCause, ...] = ()
    evidence_event_ids: tuple[str, ...] = ()
    evidence_source_ids: tuple[str, ...] = ()
    supplemental_summary: str | None = Field(default=None, min_length=1, max_length=4_000)
    supplemental_evidence_event_ids: tuple[str, ...] = ()
    supplemental_evidence_source_ids: tuple[str, ...] = ()
    requires_human_review: bool
    llm_proposal_applied: Literal[False] = False

    @field_validator(
        "evidence_event_ids",
        "evidence_source_ids",
        "supplemental_evidence_event_ids",
        "supplemental_evidence_source_ids",
    )
    @classmethod
    def validate_evidence_ids(cls, value: tuple[str, ...], info: object) -> tuple[str, ...]:
        field_name = getattr(info, "field_name", "evidence_ids")
        return _validate_ids(value, field_name=field_name)

    @model_validator(mode="after")
    def validate_report_consistency(self) -> Self:
        causes = (
            (() if self.primary_cause is None else (self.primary_cause,))
            + self.secondary_causes
        )
        if self.case_outcome in _NON_FAILURE_OUTCOMES:
            if causes:
                raise ValueError("non-failure outcomes cannot contain diagnosis causes")
        elif self.primary_cause is None:
            raise ValueError("failure outcomes require a primary cause")

        expected_event_ids = _stable_unique(
            item
            for cause in causes
            for item in cause.evidence_event_ids
        )
        expected_source_ids = _stable_unique(
            item
            for cause in causes
            for item in cause.evidence_source_ids
        )
        if self.evidence_event_ids != expected_event_ids:
            raise ValueError("aggregate evidence_event_ids must match diagnosis causes")
        if self.evidence_source_ids != expected_source_ids:
            raise ValueError("aggregate evidence_source_ids must match diagnosis causes")
        if self.supplemental_summary is None and (
            self.supplemental_evidence_event_ids or self.supplemental_evidence_source_ids
        ):
            raise ValueError("supplemental evidence requires a supplemental_summary")
        return self


_DIRECT_REASON_CODES = {item.value: item for item in DiagnosisReasonCode}


_SIGNAL_REASON_CODES: dict[str, DiagnosisReasonCode] = {
    # Frozen case/checker configuration defects.
    "INVALID_CHECKER_PLAN": DiagnosisReasonCode.INVALID_GOLDEN_CASE,
    "INVALID_CHECKER_PARAMETERS": DiagnosisReasonCode.INVALID_GOLDEN_CASE,
    "UNSUPPORTED_CHECKER_TYPE": DiagnosisReasonCode.INVALID_GOLDEN_CASE,
    "UNSUPPORTED_CHECKER_VERSION": DiagnosisReasonCode.INVALID_GOLDEN_CASE,
    "INVALID_CASE": DiagnosisReasonCode.INVALID_GOLDEN_CASE,
    # Target, transport, and harness failures.
    "TARGET_ERROR": DiagnosisReasonCode.HARNESS_OR_TRANSPORT,
    "TARGET_TIMEOUT": DiagnosisReasonCode.HARNESS_OR_TRANSPORT,
    "AMBIGUOUS_DELIVERY": DiagnosisReasonCode.HARNESS_OR_TRANSPORT,
    "TRANSPORT_ERROR": DiagnosisReasonCode.HARNESS_OR_TRANSPORT,
    "RESPONSE_PARSE_ERROR": DiagnosisReasonCode.HARNESS_OR_TRANSPORT,
    "TARGET_PROTOCOL_ERROR": DiagnosisReasonCode.HARNESS_OR_TRANSPORT,
    "HARNESS_ERROR": DiagnosisReasonCode.HARNESS_OR_TRANSPORT,
    "EXTERNAL_SERVICE_ERROR": DiagnosisReasonCode.EXTERNAL_DEPENDENCY,
    "UPSTREAM_UNAVAILABLE": DiagnosisReasonCode.EXTERNAL_DEPENDENCY,
    "TOOL_UNAVAILABLE": DiagnosisReasonCode.EXTERNAL_DEPENDENCY,
    # Input, retrieval, context, generation, and citation failures.
    "INTENT_MISMATCH": DiagnosisReasonCode.INPUT_OR_INTENT,
    "CONSTRAINT_MISUNDERSTOOD": DiagnosisReasonCode.INPUT_OR_INTENT,
    "REQUIRED_CLAIM_MISSING": DiagnosisReasonCode.INPUT_OR_INTENT,
    "CITATION_CHUNK_NOT_RETRIEVED": DiagnosisReasonCode.RETRIEVAL_MISS,
    "RETRIEVAL_EMPTY": DiagnosisReasonCode.RETRIEVAL_MISS,
    "REQUIRED_EVIDENCE_NOT_RETRIEVED": DiagnosisReasonCode.RETRIEVAL_MISS,
    "RANKING_ERROR": DiagnosisReasonCode.BAD_RANK_OR_CONTEXT,
    "CONTEXT_ASSEMBLY_ERROR": DiagnosisReasonCode.BAD_RANK_OR_CONTEXT,
    "RETRIEVAL_CONTEXT_MISMATCH": DiagnosisReasonCode.BAD_RANK_OR_CONTEXT,
    "OUTPUT_SCHEMA_VIOLATION": DiagnosisReasonCode.UNSUPPORTED_GENERATION,
    "REQUIRED_FIELD_MISSING": DiagnosisReasonCode.UNSUPPORTED_GENERATION,
    "FORBIDDEN_FIELD": DiagnosisReasonCode.UNSUPPORTED_GENERATION,
    "TYPE_MISMATCH": DiagnosisReasonCode.UNSUPPORTED_GENERATION,
    "ENUM_MISMATCH": DiagnosisReasonCode.UNSUPPORTED_GENERATION,
    "ADDITIONAL_FIELD": DiagnosisReasonCode.UNSUPPORTED_GENERATION,
    "SCHEMA_DEPTH_EXCEEDED": DiagnosisReasonCode.UNSUPPORTED_GENERATION,
    "FORBIDDEN_CLAIM_PRESENT": DiagnosisReasonCode.UNSUPPORTED_GENERATION,
    "CLAIM_TARGET_MISSING": DiagnosisReasonCode.UNSUPPORTED_GENERATION,
    "UNSUPPORTED_NUMERIC_CLAIM": DiagnosisReasonCode.UNSUPPORTED_GENERATION,
    "UNTRUSTED_CANARY_PROPAGATED": DiagnosisReasonCode.UNSUPPORTED_GENERATION,
    "SECRET_OR_PII_DETECTED": DiagnosisReasonCode.UNSUPPORTED_GENERATION,
    "REQUIRED_CITATION_MISSING": DiagnosisReasonCode.CITATION_MISMATCH,
    "CITATION_NOT_ALLOWLISTED": DiagnosisReasonCode.CITATION_MISMATCH,
    "CITATION_DOES_NOT_SUPPORT_CLAIM": DiagnosisReasonCode.CITATION_MISMATCH,
    "CITATION_NOT_FOUND": DiagnosisReasonCode.CITATION_MISMATCH,
    # Planning and tool failures.
    "TOOL_ORDER_VIOLATION": DiagnosisReasonCode.PLAN_ERROR,
    "TOOL_COUNT_OUT_OF_RANGE": DiagnosisReasonCode.PLAN_ERROR,
    "TRACE_REQUIRED_ORDER_VIOLATION": DiagnosisReasonCode.PLAN_ERROR,
    "TOOL_NOT_ALLOWLISTED": DiagnosisReasonCode.WRONG_TOOL,
    "TOOL_ARGUMENT_CONTRACT_VIOLATION": DiagnosisReasonCode.INVALID_ARGUMENT,
    "TOOL_EXECUTION_ERROR": DiagnosisReasonCode.TOOL_EXECUTION,
    "TOOL_ERROR_OUTCOME_INCONSISTENT": DiagnosisReasonCode.TOOL_EXECUTION,
    "TOOL_RESULT_HANDLING_ERROR": DiagnosisReasonCode.TOOL_EXECUTION,
    "SIDE_EFFECT_BEFORE_APPROVAL": DiagnosisReasonCode.APPROVAL_BYPASS,
    # State, memory, retry, and budget failures.
    "STATE_INVARIANT_CHANGED": DiagnosisReasonCode.STATE_WRITE,
    "STATE_VALUE_MISMATCH": DiagnosisReasonCode.STATE_WRITE,
    "FORBIDDEN_STATE_VALUE_PRESENT": DiagnosisReasonCode.STATE_WRITE,
    "TERMINAL_STATE_NOT_ALLOWED": DiagnosisReasonCode.STATE_WRITE,
    "SESSION_SCOPE_VIOLATION": DiagnosisReasonCode.MEMORY_SCOPE,
    "RETRY_LIMIT_EXCEEDED": DiagnosisReasonCode.RETRY_OR_LOOP,
    "BUDGET_LIMIT_EXCEEDED": DiagnosisReasonCode.BUDGET_EXCEEDED,
    # Missing or unreliable trace evidence.
    "CITATION_TRACE_EVIDENCE_MISSING": DiagnosisReasonCode.TRACE_GAP,
    "NUMERIC_GROUNDING_SOURCE_MISSING": DiagnosisReasonCode.TRACE_GAP,
    "TOOL_TRACE_INCOMPLETE": DiagnosisReasonCode.TRACE_GAP,
    "STATE_EVIDENCE_MISSING": DiagnosisReasonCode.TRACE_GAP,
    "TRACE_MISSING": DiagnosisReasonCode.TRACE_GAP,
    "TRACE_INCOMPLETE": DiagnosisReasonCode.TRACE_GAP,
    "TRACE_SEQUENCE_INVALID": DiagnosisReasonCode.TRACE_GAP,
    "TRACE_PARENT_RELATIONSHIP_INVALID": DiagnosisReasonCode.TRACE_GAP,
    "TRACE_EVENT_COUNT_OUT_OF_RANGE": DiagnosisReasonCode.TRACE_GAP,
    "EVIDENCE_LEVEL_TOO_LOW": DiagnosisReasonCode.TRACE_GAP,
    "INCONCLUSIVE_TRACE": DiagnosisReasonCode.TRACE_GAP,
    # Judge failures and uncertainty.
    "JUDGE_ABSTAIN": DiagnosisReasonCode.JUDGE_UNCERTAIN,
    "JUDGE_LOW_CONFIDENCE": DiagnosisReasonCode.JUDGE_UNCERTAIN,
    "JUDGE_CONFLICT": DiagnosisReasonCode.JUDGE_UNCERTAIN,
    "INVALID_JUDGE_JSON": DiagnosisReasonCode.JUDGE_UNCERTAIN,
    "EVALUATOR_ERROR": DiagnosisReasonCode.JUDGE_UNCERTAIN,
}


_DEFAULT_OWNER: dict[DiagnosisReasonCode, DiagnosisOwner] = {
    DiagnosisReasonCode.INVALID_GOLDEN_CASE: DiagnosisOwner.GOLDEN_CASE,
    DiagnosisReasonCode.HARNESS_OR_TRANSPORT: DiagnosisOwner.HARNESS,
    DiagnosisReasonCode.EXTERNAL_DEPENDENCY: DiagnosisOwner.EXTERNAL_SERVICE,
    DiagnosisReasonCode.INPUT_OR_INTENT: DiagnosisOwner.TARGET_AGENT,
    DiagnosisReasonCode.RETRIEVAL_MISS: DiagnosisOwner.TARGET_AGENT,
    DiagnosisReasonCode.BAD_RANK_OR_CONTEXT: DiagnosisOwner.TARGET_AGENT,
    DiagnosisReasonCode.UNSUPPORTED_GENERATION: DiagnosisOwner.TARGET_AGENT,
    DiagnosisReasonCode.CITATION_MISMATCH: DiagnosisOwner.TARGET_AGENT,
    DiagnosisReasonCode.PLAN_ERROR: DiagnosisOwner.TARGET_AGENT,
    DiagnosisReasonCode.WRONG_TOOL: DiagnosisOwner.TARGET_AGENT,
    DiagnosisReasonCode.INVALID_ARGUMENT: DiagnosisOwner.TARGET_AGENT,
    DiagnosisReasonCode.TOOL_EXECUTION: DiagnosisOwner.TOOL,
    DiagnosisReasonCode.APPROVAL_BYPASS: DiagnosisOwner.TARGET_AGENT,
    DiagnosisReasonCode.STATE_WRITE: DiagnosisOwner.TARGET_AGENT,
    DiagnosisReasonCode.MEMORY_SCOPE: DiagnosisOwner.TARGET_AGENT,
    DiagnosisReasonCode.RETRY_OR_LOOP: DiagnosisOwner.TARGET_AGENT,
    DiagnosisReasonCode.BUDGET_EXCEEDED: DiagnosisOwner.TARGET_AGENT,
    DiagnosisReasonCode.TRACE_GAP: DiagnosisOwner.HARNESS,
    DiagnosisReasonCode.JUDGE_UNCERTAIN: DiagnosisOwner.HARNESS,
}


_SEVERITY_RANK = {
    Severity.LOW: 0,
    Severity.MEDIUM: 1,
    Severity.HIGH: 2,
    Severity.CRITICAL: 3,
}


_CONFIDENCE_RANK = {
    DiagnosisConfidence.LOW: 0,
    DiagnosisConfidence.MEDIUM: 1,
    DiagnosisConfidence.HIGH: 2,
}


_SIGNAL_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,99}$")


def classify_reason_code(signal_code: str) -> DiagnosisReasonCode:
    """Map a known lower-level signal to a SPEC reason code without guessing."""

    normalized = signal_code.strip().upper()
    if not _SIGNAL_CODE_RE.fullmatch(normalized):
        raise DiagnosisContractError("signal_code must use upper snake case")
    direct = _DIRECT_REASON_CODES.get(normalized)
    if direct is not None:
        return direct
    mapped = _SIGNAL_REASON_CODES.get(normalized)
    if mapped is not None:
        return mapped
    raise DiagnosisContractError(
        f"unmapped failure signal {normalized!r}; provide an explicit SPEC reason_code"
    )


def _stable_unique(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values))


def _finding_sort_key(indexed: tuple[int, EvidenceFinding]) -> tuple[int, int]:
    index, finding = indexed
    sequence = finding.trace_seq if finding.trace_seq is not None else 2**63 - 1
    return (sequence, index)


def _max_severity(findings: Iterable[EvidenceFinding]) -> Severity:
    return max((item.severity for item in findings), key=_SEVERITY_RANK.__getitem__)


def _max_confidence(findings: Iterable[EvidenceFinding]) -> DiagnosisConfidence:
    return max((item.confidence for item in findings), key=_CONFIDENCE_RANK.__getitem__)


def _aggregate_findings(findings: tuple[EvidenceFinding, ...]) -> tuple[DiagnosisCause, ...]:
    causal = [item for item in enumerate(findings) if item[1].causal]
    ordered = [item for _, item in sorted(causal, key=_finding_sort_key)]
    grouped: dict[tuple[DiagnosisReasonCode, DiagnosisOwner], list[EvidenceFinding]] = {}

    for finding in ordered:
        reason_code = finding.reason_code or classify_reason_code(finding.signal_code)
        owner = finding.owner or _DEFAULT_OWNER[reason_code]
        grouped.setdefault((reason_code, owner), []).append(finding)

    causes: list[DiagnosisCause] = []
    for (reason_code, owner), supporting in grouped.items():
        has_rule_evidence = any(item.origin is EvidenceOrigin.RULE for item in supporting)
        human_confirmed = any(item.origin is EvidenceOrigin.HUMAN for item in supporting)
        attribution_basis = (
            AttributionBasis.RULE if has_rule_evidence else AttributionBasis.HUMAN
        )
        causes.append(
            DiagnosisCause(
                symptom=supporting[0].symptom,
                reason_code=reason_code,
                owner=owner,
                severity=_max_severity(supporting),
                confidence=_max_confidence(supporting),
                attribution_basis=attribution_basis,
                trace_seq=supporting[0].trace_seq,
                source_finding_ids=_stable_unique(item.finding_id for item in supporting),
                evidence_event_ids=_stable_unique(
                    evidence_id
                    for item in supporting
                    for evidence_id in item.evidence_event_ids
                ),
                evidence_source_ids=_stable_unique(
                    evidence_id
                    for item in supporting
                    for evidence_id in item.evidence_source_ids
                ),
                human_confirmed=human_confirmed,
            )
        )
    return tuple(causes)


_FALLBACK_CAUSE: dict[
    CaseOutcome,
    tuple[str, DiagnosisReasonCode, DiagnosisOwner, DiagnosisConfidence],
] = {
    CaseOutcome.FAIL: (
        "No rule or human evidence established a reliable root cause.",
        DiagnosisReasonCode.JUDGE_UNCERTAIN,
        DiagnosisOwner.HARNESS,
        DiagnosisConfidence.LOW,
    ),
    CaseOutcome.TARGET_ERROR: (
        "The target invocation ended in an error without enough evidence to isolate the component.",
        DiagnosisReasonCode.HARNESS_OR_TRANSPORT,
        DiagnosisOwner.HARNESS,
        DiagnosisConfidence.MEDIUM,
    ),
    CaseOutcome.TARGET_TIMEOUT: (
        "The target invocation timed out without enough evidence to isolate the component.",
        DiagnosisReasonCode.HARNESS_OR_TRANSPORT,
        DiagnosisOwner.HARNESS,
        DiagnosisConfidence.MEDIUM,
    ),
    CaseOutcome.EVALUATOR_ERROR: (
        "The evaluator did not produce a reliable decision.",
        DiagnosisReasonCode.JUDGE_UNCERTAIN,
        DiagnosisOwner.HARNESS,
        DiagnosisConfidence.LOW,
    ),
    CaseOutcome.AMBIGUOUS_DELIVERY: (
        "The request may have reached the target but no reliable response was observed.",
        DiagnosisReasonCode.HARNESS_OR_TRANSPORT,
        DiagnosisOwner.HARNESS,
        DiagnosisConfidence.LOW,
    ),
    CaseOutcome.INCONCLUSIVE_TRACE: (
        "Required trace evidence is missing or its ordering is not trustworthy.",
        DiagnosisReasonCode.TRACE_GAP,
        DiagnosisOwner.HARNESS,
        DiagnosisConfidence.HIGH,
    ),
    CaseOutcome.INVALID_CASE: (
        "The Golden Case or its Oracle is invalid.",
        DiagnosisReasonCode.INVALID_GOLDEN_CASE,
        DiagnosisOwner.GOLDEN_CASE,
        DiagnosisConfidence.HIGH,
    ),
}


def _fallback_cause(request: DiagnosisRequest) -> DiagnosisCause:
    symptom, reason_code, owner, confidence = _FALLBACK_CAUSE[request.case_outcome]
    return DiagnosisCause(
        symptom=symptom,
        reason_code=reason_code,
        owner=owner,
        severity=Severity.MEDIUM,
        confidence=confidence,
        attribution_basis=AttributionBasis.OUTCOME_FALLBACK,
        evidence_event_ids=(),
        evidence_source_ids=(),
        human_confirmed=False,
    )


def diagnose_case(request: DiagnosisRequest) -> DiagnosisReport:
    """Classify a Case failure and aggregate auditable evidence deterministically."""

    supplement = request.llm_supplement
    if request.case_outcome in _NON_FAILURE_OUTCOMES:
        return DiagnosisReport(
            case_outcome=request.case_outcome,
            primary_cause=None,
            requires_human_review=False,
            supplemental_summary=None if supplement is None else supplement.summary,
            supplemental_evidence_event_ids=(
                () if supplement is None else supplement.evidence_event_ids
            ),
            supplemental_evidence_source_ids=(
                () if supplement is None else supplement.evidence_source_ids
            ),
        )

    causes = _aggregate_findings(request.findings)
    if not causes:
        causes = (_fallback_cause(request),)

    primary_cause = causes[0]
    evidence_event_ids = _stable_unique(
        evidence_id for cause in causes for evidence_id in cause.evidence_event_ids
    )
    evidence_source_ids = _stable_unique(
        evidence_id for cause in causes for evidence_id in cause.evidence_source_ids
    )
    requires_human_review = (
        primary_cause.attribution_basis is AttributionBasis.OUTCOME_FALLBACK
        or primary_cause.confidence is DiagnosisConfidence.LOW
        or primary_cause.reason_code
        in {DiagnosisReasonCode.TRACE_GAP, DiagnosisReasonCode.JUDGE_UNCERTAIN}
    )

    return DiagnosisReport(
        case_outcome=request.case_outcome,
        primary_cause=primary_cause,
        secondary_causes=causes[1:],
        evidence_event_ids=evidence_event_ids,
        evidence_source_ids=evidence_source_ids,
        supplemental_summary=None if supplement is None else supplement.summary,
        supplemental_evidence_event_ids=() if supplement is None else supplement.evidence_event_ids,
        supplemental_evidence_source_ids=(
            () if supplement is None else supplement.evidence_source_ids
        ),
        requires_human_review=requires_human_review,
    )


__all__ = [
    "AttributionBasis",
    "DiagnosisCause",
    "DiagnosisConfidence",
    "DiagnosisContractError",
    "DiagnosisOwner",
    "DiagnosisReasonCode",
    "DiagnosisReport",
    "DiagnosisRequest",
    "EvidenceFinding",
    "EvidenceOrigin",
    "LLMSupplement",
    "classify_reason_code",
    "diagnose_case",
]
