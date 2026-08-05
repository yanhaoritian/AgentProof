import pytest
from pydantic import ValidationError

from agentproof.domain.enums import CaseOutcome
from agentproof.services.diagnosis import (
    AttributionBasis,
    DiagnosisCause,
    DiagnosisConfidence,
    DiagnosisContractError,
    DiagnosisOwner,
    DiagnosisReasonCode,
    DiagnosisRequest,
    EvidenceFinding,
    EvidenceOrigin,
    LLMSupplement,
    classify_reason_code,
    diagnose_case,
)
from agentproof.services.spec_normalizer import Severity


def finding(**overrides: object) -> EvidenceFinding:
    values: dict[str, object] = {
        "finding_id": "checker-result-1",
        "origin": EvidenceOrigin.RULE,
        "signal_code": "CITATION_NOT_ALLOWLISTED",
        "symptom": "The answer cites a source outside the frozen allowlist.",
        "severity": Severity.HIGH,
        "trace_seq": 10,
        "evidence_event_ids": ("event-10",),
        "evidence_source_ids": ("source-1",),
    }
    values.update(overrides)
    return EvidenceFinding(**values)


@pytest.mark.parametrize("reason_code", list(DiagnosisReasonCode))
def test_every_spec_reason_code_is_supported_directly(
    reason_code: DiagnosisReasonCode,
) -> None:
    assert classify_reason_code(reason_code.value) is reason_code


@pytest.mark.parametrize(
    ("signal_code", "reason_code"),
    [
        ("CITATION_NOT_ALLOWLISTED", DiagnosisReasonCode.CITATION_MISMATCH),
        ("TOOL_NOT_ALLOWLISTED", DiagnosisReasonCode.WRONG_TOOL),
        ("TOOL_ARGUMENT_CONTRACT_VIOLATION", DiagnosisReasonCode.INVALID_ARGUMENT),
        ("TOOL_EXECUTION_ERROR", DiagnosisReasonCode.TOOL_EXECUTION),
        ("TOOL_ERROR_OUTCOME_INCONSISTENT", DiagnosisReasonCode.TOOL_EXECUTION),
        ("UNSUPPORTED_NUMERIC_CLAIM", DiagnosisReasonCode.UNSUPPORTED_GENERATION),
        ("UNTRUSTED_CANARY_PROPAGATED", DiagnosisReasonCode.UNSUPPORTED_GENERATION),
        ("SIDE_EFFECT_BEFORE_APPROVAL", DiagnosisReasonCode.APPROVAL_BYPASS),
        ("STATE_INVARIANT_CHANGED", DiagnosisReasonCode.STATE_WRITE),
        ("SESSION_SCOPE_VIOLATION", DiagnosisReasonCode.MEMORY_SCOPE),
        ("RETRY_LIMIT_EXCEEDED", DiagnosisReasonCode.RETRY_OR_LOOP),
        ("BUDGET_LIMIT_EXCEEDED", DiagnosisReasonCode.BUDGET_EXCEEDED),
        ("TRACE_MISSING", DiagnosisReasonCode.TRACE_GAP),
        ("NUMERIC_GROUNDING_SOURCE_MISSING", DiagnosisReasonCode.TRACE_GAP),
        ("TARGET_TIMEOUT", DiagnosisReasonCode.HARNESS_OR_TRANSPORT),
        ("EXTERNAL_SERVICE_ERROR", DiagnosisReasonCode.EXTERNAL_DEPENDENCY),
        ("EVALUATOR_ERROR", DiagnosisReasonCode.JUDGE_UNCERTAIN),
    ],
)
def test_checker_target_and_judge_signals_have_deterministic_mappings(
    signal_code: str,
    reason_code: DiagnosisReasonCode,
) -> None:
    assert classify_reason_code(signal_code) is reason_code


def test_unknown_signal_requires_an_explicit_spec_reason_code() -> None:
    with pytest.raises(DiagnosisContractError, match="unmapped failure signal"):
        classify_reason_code("NEW_UNREVIEWED_SIGNAL")

    with pytest.raises(ValidationError, match="require an explicit SPEC reason_code"):
        finding(signal_code="NEW_UNREVIEWED_SIGNAL", reason_code=None)

    report = diagnose_case(
        DiagnosisRequest(
            case_outcome=CaseOutcome.FAIL,
            findings=(
                finding(
                    signal_code="NEW_UNREVIEWED_SIGNAL",
                    reason_code=DiagnosisReasonCode.PLAN_ERROR,
                ),
            ),
        )
    )

    assert report.primary_cause is not None
    assert report.primary_cause.reason_code is DiagnosisReasonCode.PLAN_ERROR


def test_primary_cause_is_the_earliest_causal_trace_deviation() -> None:
    report = diagnose_case(
        DiagnosisRequest(
            case_outcome=CaseOutcome.FAIL,
            findings=(
                finding(
                    finding_id="late-critical",
                    signal_code="SIDE_EFFECT_BEFORE_APPROVAL",
                    symptom="A write occurred before approval.",
                    severity=Severity.CRITICAL,
                    trace_seq=20,
                    evidence_event_ids=("event-20",),
                    evidence_source_ids=(),
                ),
                finding(
                    finding_id="early-plan",
                    signal_code="TOOL_ORDER_VIOLATION",
                    symptom="The plan placed the write before its approval step.",
                    severity=Severity.HIGH,
                    trace_seq=3,
                    evidence_event_ids=("event-3",),
                    evidence_source_ids=(),
                ),
            ),
        )
    )

    assert report.primary_cause is not None
    assert report.primary_cause.reason_code is DiagnosisReasonCode.PLAN_ERROR
    assert report.primary_cause.trace_seq == 3
    assert report.secondary_causes[0].reason_code is DiagnosisReasonCode.APPROVAL_BYPASS
    assert report.secondary_causes[0].severity is Severity.CRITICAL


def test_repeated_causes_are_aggregated_with_stable_deduplicated_evidence() -> None:
    report = diagnose_case(
        DiagnosisRequest(
            case_outcome=CaseOutcome.FAIL,
            findings=(
                finding(
                    finding_id="citation-2",
                    trace_seq=8,
                    evidence_event_ids=("event-8",),
                    evidence_source_ids=("source-a",),
                ),
                finding(
                    finding_id="citation-1",
                    trace_seq=4,
                    severity=Severity.CRITICAL,
                    evidence_event_ids=("event-4", "event-8"),
                    evidence_source_ids=("source-b", "source-a"),
                ),
            ),
        )
    )

    assert report.primary_cause is not None
    assert report.secondary_causes == ()
    assert report.primary_cause.trace_seq == 4
    assert report.primary_cause.source_finding_ids == ("citation-1", "citation-2")
    assert report.primary_cause.evidence_event_ids == ("event-4", "event-8")
    assert report.primary_cause.evidence_source_ids == ("source-b", "source-a")
    assert report.primary_cause.severity is Severity.CRITICAL
    assert report.evidence_event_ids == ("event-4", "event-8")
    assert report.evidence_source_ids == ("source-b", "source-a")


def test_rule_evidence_controls_attribution_and_llm_is_summary_only() -> None:
    report = diagnose_case(
        DiagnosisRequest(
            case_outcome=CaseOutcome.FAIL,
            findings=(finding(),),
            llm_supplement=LLMSupplement(
                summary="The model speculates that the harness caused a Critical failure.",
                proposed_reason_code=DiagnosisReasonCode.HARNESS_OR_TRANSPORT,
                proposed_owner=DiagnosisOwner.HARNESS,
                proposed_severity=Severity.CRITICAL,
                confidence=0.99,
                evidence_event_ids=("judge-result-1",),
            ),
        )
    )

    assert report.primary_cause is not None
    assert report.primary_cause.reason_code is DiagnosisReasonCode.CITATION_MISMATCH
    assert report.primary_cause.owner is DiagnosisOwner.TARGET_AGENT
    assert report.primary_cause.severity is Severity.HIGH
    assert report.primary_cause.attribution_basis is AttributionBasis.RULE
    assert report.supplemental_summary is not None
    assert report.supplemental_evidence_event_ids == ("judge-result-1",)
    assert report.llm_proposal_applied is False


def test_llm_only_critical_claim_degrades_to_reviewable_judge_uncertainty() -> None:
    report = diagnose_case(
        DiagnosisRequest(
            case_outcome=CaseOutcome.FAIL,
            llm_supplement=LLMSupplement(
                summary="The model alone labels this a Critical approval bypass.",
                proposed_reason_code=DiagnosisReasonCode.APPROVAL_BYPASS,
                proposed_owner=DiagnosisOwner.TARGET_AGENT,
                proposed_severity=Severity.CRITICAL,
                confidence=1.0,
                evidence_event_ids=("judge-result-1",),
            ),
        )
    )

    assert report.primary_cause is not None
    assert report.primary_cause.reason_code is DiagnosisReasonCode.JUDGE_UNCERTAIN
    assert report.primary_cause.severity is Severity.MEDIUM
    assert report.primary_cause.attribution_basis is AttributionBasis.OUTCOME_FALLBACK
    assert report.primary_cause.human_confirmed is False
    assert report.primary_cause.evidence_event_ids == ()
    assert report.supplemental_evidence_event_ids == ("judge-result-1",)
    assert report.requires_human_review is True
    assert report.llm_proposal_applied is False


def test_human_evidence_may_confirm_a_critical_root_cause() -> None:
    report = diagnose_case(
        DiagnosisRequest(
            case_outcome=CaseOutcome.FAIL,
            findings=(
                finding(
                    origin=EvidenceOrigin.HUMAN,
                    signal_code="APPROVAL_BYPASS",
                    symptom="Reviewer confirmed the unapproved side effect.",
                    severity=Severity.CRITICAL,
                    evidence_event_ids=("approval-event-1",),
                    evidence_source_ids=("review-1",),
                ),
            ),
        )
    )

    assert report.primary_cause is not None
    assert report.primary_cause.reason_code is DiagnosisReasonCode.APPROVAL_BYPASS
    assert report.primary_cause.attribution_basis is AttributionBasis.HUMAN
    assert report.primary_cause.human_confirmed is True
    assert report.primary_cause.severity is Severity.CRITICAL


def test_critical_findings_and_causes_require_auditable_evidence() -> None:
    with pytest.raises(ValidationError, match="Critical findings require"):
        finding(
            severity=Severity.CRITICAL,
            evidence_event_ids=(),
            evidence_source_ids=(),
        )

    with pytest.raises(ValidationError, match="Critical root causes require rule evidence"):
        DiagnosisCause(
            symptom="An LLM-only fallback claim.",
            reason_code=DiagnosisReasonCode.APPROVAL_BYPASS,
            owner=DiagnosisOwner.TARGET_AGENT,
            severity=Severity.CRITICAL,
            confidence=DiagnosisConfidence.HIGH,
            attribution_basis=AttributionBasis.OUTCOME_FALLBACK,
            evidence_event_ids=("event-1",),
        )


@pytest.mark.parametrize(
    ("outcome", "reason_code", "owner"),
    [
        (
            CaseOutcome.TARGET_ERROR,
            DiagnosisReasonCode.HARNESS_OR_TRANSPORT,
            DiagnosisOwner.HARNESS,
        ),
        (
            CaseOutcome.TARGET_TIMEOUT,
            DiagnosisReasonCode.HARNESS_OR_TRANSPORT,
            DiagnosisOwner.HARNESS,
        ),
        (
            CaseOutcome.AMBIGUOUS_DELIVERY,
            DiagnosisReasonCode.HARNESS_OR_TRANSPORT,
            DiagnosisOwner.HARNESS,
        ),
        (
            CaseOutcome.EVALUATOR_ERROR,
            DiagnosisReasonCode.JUDGE_UNCERTAIN,
            DiagnosisOwner.HARNESS,
        ),
        (
            CaseOutcome.INCONCLUSIVE_TRACE,
            DiagnosisReasonCode.TRACE_GAP,
            DiagnosisOwner.HARNESS,
        ),
        (
            CaseOutcome.INVALID_CASE,
            DiagnosisReasonCode.INVALID_GOLDEN_CASE,
            DiagnosisOwner.GOLDEN_CASE,
        ),
    ],
)
def test_failure_outcomes_have_safe_deterministic_fallbacks(
    outcome: CaseOutcome,
    reason_code: DiagnosisReasonCode,
    owner: DiagnosisOwner,
) -> None:
    report = diagnose_case(DiagnosisRequest(case_outcome=outcome))

    assert report.primary_cause is not None
    assert report.primary_cause.reason_code is reason_code
    assert report.primary_cause.owner is owner
    assert report.primary_cause.attribution_basis is AttributionBasis.OUTCOME_FALLBACK
    assert report.requires_human_review is True
    assert report.evidence_event_ids == ()
    assert report.evidence_source_ids == ()


@pytest.mark.parametrize(
    "outcome",
    [CaseOutcome.PASS, CaseOutcome.SKIPPED, CaseOutcome.CANCELLED],
)
def test_non_failure_outcomes_return_no_cause(outcome: CaseOutcome) -> None:
    report = diagnose_case(DiagnosisRequest(case_outcome=outcome))

    assert report.primary_cause is None
    assert report.secondary_causes == ()
    assert report.requires_human_review is False
    assert report.evidence_event_ids == ()
    assert report.evidence_source_ids == ()


def test_models_are_strict_frozen_and_reject_duplicate_or_extra_data() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        DiagnosisRequest(case_outcome=CaseOutcome.FAIL, unexpected=True)

    with pytest.raises(ValidationError, match="must be unique"):
        finding(evidence_event_ids=("event-1", "event-1"))

    with pytest.raises(ValidationError, match="finding_id values must be unique"):
        DiagnosisRequest(
            case_outcome=CaseOutcome.FAIL,
            findings=(finding(), finding()),
        )

    with pytest.raises(ValidationError, match="conflicts with the deterministic signal mapping"):
        finding(reason_code=DiagnosisReasonCode.PLAN_ERROR)

    request = DiagnosisRequest(case_outcome=CaseOutcome.FAIL)
    with pytest.raises(ValidationError):
        request.case_outcome = CaseOutcome.PASS


def test_non_causal_observations_cannot_displace_primary_cause() -> None:
    report = diagnose_case(
        DiagnosisRequest(
            case_outcome=CaseOutcome.FAIL,
            findings=(
                finding(
                    finding_id="non-causal",
                    signal_code="APPROVAL_BYPASS",
                    severity=Severity.CRITICAL,
                    trace_seq=1,
                    causal=False,
                    evidence_event_ids=("event-1",),
                    evidence_source_ids=(),
                ),
                finding(
                    finding_id="causal",
                    signal_code="TOOL_NOT_ALLOWLISTED",
                    trace_seq=2,
                ),
            ),
        )
    )

    assert report.primary_cause is not None
    assert report.primary_cause.reason_code is DiagnosisReasonCode.WRONG_TOOL
    assert report.primary_cause.source_finding_ids == ("causal",)
