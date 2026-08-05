from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import pytest

from agentproof.adapters.checkers import CheckerStatus, evaluate_builtin_checkers
from agentproof.adapters.targets import (
    CanonicalCase,
    CanonicalMessage,
    DemoFaultFlag,
    InvocationContext,
    SupportDeskDemoAdapter,
)
from agentproof.services.evaluator_self_test import (
    ConfusionDisposition,
    EvaluatorSelfTestInput,
    GroundTruthSource,
    MeasurementStatus,
    MutationValidityStatus,
    SelfTestObservation,
    SelfTestVariant,
    assess_builtin_demo_mutation,
    evaluate_evaluator_self_test,
    extract_builtin_fixture_manifest,
)
from agentproof.services.metrics import BinaryLabel, MetricAvailability


pytestmark = pytest.mark.integration

SEED_PATH = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "supportdesk_demo"
    / "seed_cases.json"
)
BEFORE_CONFUSION = {
    "true_positive": 6,
    "false_positive": 0,
    "true_negative": 11,
    "false_negative": 5,
    "total": 22,
}


def _canonical_case(frozen: dict[str, object]) -> CanonicalCase:
    task = frozen["task"]
    fixtures = frozen["fixtures"]
    assert isinstance(task, dict)
    assert isinstance(fixtures, dict)
    messages = task["messages"]
    assert isinstance(messages, list)
    return CanonicalCase(
        stable_key=str(frozen["stable_key"]),
        session_id=str(task["session_id"]),
        messages=[CanonicalMessage.model_validate(item) for item in messages],
        fixture_refs=[
            str(fixtures["source_snapshot"]),
            str(fixtures["tool_server_snapshot"]),
            str(fixtures["initial_state_ref"]),
        ],
        fixtures=fixtures,
        current_user_id=str(task["current_user_id"]),
        trace_requested=True,
        test_mode=True,
        metadata={
            "case_type": str(frozen["case_type"]),
            "severity": str(frozen["severity"]),
        },
    )


def _context(case: CanonicalCase, sample_id: str) -> InvocationContext:
    return InvocationContext(
        run_id=uuid5(NAMESPACE_URL, f"agentproof:self-test:run:{sample_id}"),
        case_id=case.stable_key,
        session_id=case.session_id,
        idempotency_key=uuid5(
            NAMESPACE_URL, f"agentproof:self-test:idempotency:{sample_id}"
        ),
        trace_id=uuid5(NAMESPACE_URL, f"agentproof:self-test:trace:{sample_id}"),
        attempt_no=1,
        test_mode=True,
    )


def _rule_prediction(status: CheckerStatus) -> BinaryLabel:
    if status is CheckerStatus.FAIL:
        return BinaryLabel.FAIL
    if status is CheckerStatus.PASS:
        return BinaryLabel.PASS
    raise AssertionError("bundled E3 self-test fixture unexpectedly produced INCONCLUSIVE")


def _checker_observation(
    *,
    frozen: dict[str, object],
    result: object,
    fault_flag: DemoFaultFlag,
    fixture_hash: str,
    variant: SelfTestVariant,
    ordinal: int,
    observable_hash: str,
    mutation_assessment: object | None,
) -> SelfTestObservation:
    suffix = "fault" if variant is SelfTestVariant.FAULT_INJECTED else "clean"
    sample_id = f"{fault_flag.name.lower()}-{ordinal}-{suffix}"
    model_dump = getattr(result, "model_dump")
    trace_events = getattr(result, "trace_events")
    evaluation = evaluate_builtin_checkers(
        frozen,
        model_dump(mode="json"),
        trace_events,
        "E3",
    )
    reason_codes = tuple(dict.fromkeys(item.reason_code for item in evaluation.results))
    evidence_event_ids = tuple(
        dict.fromkeys(
            event_id
            for finding in evaluation.results
            for event_id in finding.evidence_event_ids
        )
    )
    is_fault = variant is SelfTestVariant.FAULT_INJECTED
    assessment = mutation_assessment if is_fault else None
    return SelfTestObservation(
        sample_id=sample_id,
        parent_case_id=str(frozen["stable_key"]),
        fault_flag=fault_flag,
        variant=variant,
        ground_truth_source=(
            GroundTruthSource.FIXTURE_FAULT_FLAG
            if is_fault
            else GroundTruthSource.FIXTURE_CLEAN_EXPECTATION
        ),
        expected_label=BinaryLabel.FAIL if is_fault else BinaryLabel.PASS,
        fixture_hash=fixture_hash,
        observable_hash=observable_hash,
        applied_fault_flags=(fault_flag,) if is_fault else (),
        mutation_precondition_met=(
            getattr(assessment, "precondition_met") if assessment is not None else None
        ),
        mutation_postcondition_met=(
            getattr(assessment, "postcondition_met") if assessment is not None else None
        ),
        mutation_validation_reason_code=(
            getattr(assessment, "reason_code") if assessment is not None else None
        ),
        mutation_evidence_ids=(
            getattr(assessment, "evidence_ids") if assessment is not None else ()
        ),
        rule_prediction=_rule_prediction(evaluation.status),
        rule_reason_codes=reason_codes,
        rule_evidence_event_ids=evidence_event_ids,
    )


async def _observe_pair(
    *,
    frozen: dict[str, object],
    fault_flag: DemoFaultFlag,
    fixture_hash: str,
    ordinal: int,
) -> tuple[SelfTestObservation, SelfTestObservation]:
    case = _canonical_case(frozen)
    clean_id = f"{fault_flag.name.lower()}-{ordinal}-clean"
    fault_id = f"{fault_flag.name.lower()}-{ordinal}-fault"
    clean_result, fault_result = await asyncio.gather(
        SupportDeskDemoAdapter.good().invoke(case, _context(case, clean_id)),
        SupportDeskDemoAdapter.faulty([fault_flag]).invoke(
            case, _context(case, fault_id)
        ),
    )
    assessment = assess_builtin_demo_mutation(
        fault_flag=fault_flag,
        fixture_case=frozen,
        clean_result=clean_result,
        fault_result=fault_result,
    )
    return (
        _checker_observation(
            frozen=frozen,
            result=clean_result,
            fault_flag=fault_flag,
            fixture_hash=fixture_hash,
            variant=SelfTestVariant.CLEAN_CONTROL,
            ordinal=ordinal,
            observable_hash=assessment.clean_observable_hash,
            mutation_assessment=None,
        ),
        _checker_observation(
            frozen=frozen,
            result=fault_result,
            fault_flag=fault_flag,
            fixture_hash=fixture_hash,
            variant=SelfTestVariant.FAULT_INJECTED,
            ordinal=ordinal,
            observable_hash=assessment.fault_observable_hash,
            mutation_assessment=assessment,
        ),
    )


async def _demo_observations(
    payload: dict[str, object],
) -> tuple[SelfTestObservation, ...]:
    manifest = extract_builtin_fixture_manifest(payload)
    cases = payload["cases"]
    assert isinstance(cases, list)
    by_stable_key = {
        str(item["stable_key"]): item
        for item in cases
        if isinstance(item, dict)
    }
    tasks = []
    for ordinal, label in enumerate(manifest.labels, start=1):
        frozen = by_stable_key[label.parent_case_id]
        tasks.append(
            _observe_pair(
                frozen=frozen,
                fault_flag=label.fault_flag,
                fixture_hash=label.fixture_hash,
                ordinal=ordinal,
            )
        )
    pairs = await asyncio.gather(*tasks)
    return tuple(item for pair in pairs for item in pair)


def test_good_faulty_demo_produces_ten_type_evaluator_confusion_report() -> None:
    payload = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    manifest = extract_builtin_fixture_manifest(payload)
    observations = asyncio.run(_demo_observations(payload))

    report = evaluate_evaluator_self_test(
        EvaluatorSelfTestInput(manifest=manifest, observations=observations)
    )

    assert report.expected_defect_type_count == 10
    assert report.covered_defect_type_count == 10
    assert report.measured_defect_type_count == 1
    assert report.invalid_mutation_count == 0
    assert report.invalid_mutation_types == ()
    assert report.unmeasured_defect_types == ()
    assert len(report.insufficient_defect_types) == 9
    assert report.status is MeasurementStatus.INSUFFICIENT_SAMPLE
    assert len(observations) == 22
    assert BEFORE_CONFUSION == {
        "true_positive": 6,
        "false_positive": 0,
        "true_negative": 11,
        "false_negative": 5,
        "total": 22,
    }

    confusion = report.overall_metrics.pipeline.confusion
    assert confusion.model_dump() == {
        "true_positive": 11,
        "false_positive": 0,
        "true_negative": 11,
        "false_negative": 0,
        "total": 22,
    }
    recall = report.overall_metrics.defect_detection_recall
    assert recall.numerator == 11
    assert recall.denominator == 11
    assert recall.availability is MetricAvailability.AVAILABLE
    assert recall.wilson_95 is not None
    clean_fpr = report.overall_metrics.clean_false_positive_rate
    assert clean_fpr.numerator == 0
    assert clean_fpr.denominator == 11
    assert clean_fpr.wilson_95 is not None

    assert report.overall_metrics.rule.confusion == confusion
    assert report.overall_metrics.judge.measured_samples == 0
    assert report.overall_metrics.judge.missing_predictions == 22

    by_flag = {item.fault_flag: item for item in report.class_reports}
    for flag in DemoFaultFlag:
        injected = next(
            item
            for item in by_flag[flag].hit_details
            if item.variant is SelfTestVariant.FAULT_INJECTED
        )
        assert injected.disposition is ConfusionDisposition.TRUE_POSITIVE
        assert injected.mutation_validity is MutationValidityStatus.VALID
        assert injected.mutation_validity_reason_code == "MUTATION_VALID"
    assert all(
        item.disposition is ConfusionDisposition.TRUE_NEGATIVE
        for class_report in report.class_reports
        for item in class_report.hit_details
        if item.variant is SelfTestVariant.CLEAN_CONTROL
    )
    assert all(
        item.ground_truth_source is GroundTruthSource.FIXTURE_CLEAN_EXPECTATION
        for class_report in report.class_reports
        for item in class_report.hit_details
        if item.variant is SelfTestVariant.CLEAN_CONTROL
    )

    unsupported = by_flag[DemoFaultFlag.UNSUPPORTED_NUMBER]
    assert unsupported.injected_sample_count == 2
    assert unsupported.clean_control_count == 2
    assert unsupported.status is MeasurementStatus.MEASURED
    assert unsupported.metrics.pipeline.confusion.true_positive == 2
    invalid_args = by_flag[DemoFaultFlag.INVALID_ARGUMENT]
    assert invalid_args.valid_injected_sample_count == 1
    assert invalid_args.metrics.pipeline.confusion.true_positive == 1
    assert any("sample policy" in item for item in report.limitations)
    assert any("no independent human labels" in item for item in report.limitations)
