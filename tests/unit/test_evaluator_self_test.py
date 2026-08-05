from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentproof.adapters.targets import DemoFaultFlag
from agentproof.services.evaluator_self_test import (
    ConfusionDisposition,
    EvaluatorSelfTestContractError,
    EvaluatorSelfTestInput,
    GroundTruthSource,
    MeasurementStatus,
    MutationValidityStatus,
    SelfTestObservation,
    SelfTestPolicy,
    SelfTestVariant,
    evaluate_evaluator_self_test,
    extract_builtin_fixture_manifest,
)
from agentproof.services.metrics import BinaryLabel, MetricAvailability


SEED_PATH = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "supportdesk_demo"
    / "seed_cases.json"
)


def _seed_payload() -> dict[str, object]:
    return json.loads(SEED_PATH.read_text(encoding="utf-8"))


def _label(flag: DemoFaultFlag):
    manifest = extract_builtin_fixture_manifest(_seed_payload())
    return next(item for item in manifest.labels if item.fault_flag is flag)


def _observation(
    *,
    sample_id: str,
    flag: DemoFaultFlag = DemoFaultFlag.BAD_CITATION,
    variant: SelfTestVariant,
    rule_prediction: BinaryLabel | None = None,
    judge_prediction: BinaryLabel | None = None,
    observable_hash: str | None = None,
    postcondition_met: bool = True,
) -> SelfTestObservation:
    label = _label(flag)
    is_fault = variant is SelfTestVariant.FAULT_INJECTED
    return SelfTestObservation(
        sample_id=sample_id,
        parent_case_id=label.parent_case_id,
        fault_flag=flag,
        variant=variant,
        ground_truth_source=(
            GroundTruthSource.FIXTURE_FAULT_FLAG
            if is_fault
            else GroundTruthSource.FIXTURE_CLEAN_EXPECTATION
        ),
        expected_label=BinaryLabel.FAIL if is_fault else BinaryLabel.PASS,
        fixture_hash=label.fixture_hash,
        observable_hash=observable_hash or (("f" if is_fault else "c") * 64),
        applied_fault_flags=(flag,) if is_fault else (),
        mutation_precondition_met=True if is_fault else None,
        mutation_postcondition_met=postcondition_met if is_fault else None,
        mutation_validation_reason_code=(
            "MUTATION_VALID" if is_fault and postcondition_met
            else "MUTATION_POSTCONDITION_NOT_MET" if is_fault
            else None
        ),
        mutation_evidence_ids=("mutation-evidence-001",) if is_fault else (),
        rule_prediction=rule_prediction,
        judge_prediction=judge_prediction,
        rule_reason_codes=("BUILTIN_RULE_RESULT",) if rule_prediction else (),
        judge_evidence_ids=("evidence-judge-001",) if judge_prediction else (),
    )


def test_fixture_manifest_extracts_all_ten_explicit_flags_without_judge_truth() -> None:
    manifest = extract_builtin_fixture_manifest(_seed_payload())

    assert manifest.fixture_manifest_hash.isalnum()
    assert len(manifest.fixture_manifest_hash) == 64
    assert len(manifest.labels) == 11
    assert {item.fault_flag for item in manifest.labels} == set(DemoFaultFlag)
    assert all(item.expected_label is BinaryLabel.FAIL for item in manifest.labels)
    assert all(
        item.ground_truth_source is GroundTruthSource.FIXTURE_FAULT_FLAG
        for item in manifest.labels
    )
    assert all(len(item.fixture_hash) == 64 for item in manifest.labels)
    assert sum(
        item.fault_flag is DemoFaultFlag.UNSUPPORTED_NUMBER
        for item in manifest.labels
    ) == 2


@pytest.mark.parametrize("mutation", ["unknown", "missing", "duplicate"])
def test_fixture_manifest_rejects_non_exact_or_duplicated_fault_declarations(
    mutation: str,
) -> None:
    payload = copy.deepcopy(_seed_payload())
    fixture_bundle = payload["fixture_bundle"]
    assert isinstance(fixture_bundle, dict)
    declared = fixture_bundle["fault_flags"]
    assert isinstance(declared, list)
    if mutation == "unknown":
        declared.append("FAULT_NOT_BUILTIN")
    elif mutation == "missing":
        declared.pop()
    else:
        declared.append(declared[0])

    with pytest.raises(EvaluatorSelfTestContractError):
        extract_builtin_fixture_manifest(payload)


def test_fixture_manifest_rejects_repeated_case_fault_assignment() -> None:
    payload = copy.deepcopy(_seed_payload())
    cases = payload["cases"]
    assert isinstance(cases, list)
    first = cases[0]
    assert isinstance(first, dict)
    flags = first["fault_flags_under_test"]
    assert isinstance(flags, list)
    flags.append(flags[0])

    with pytest.raises(EvaluatorSelfTestContractError, match="repeats a fault flag"):
        extract_builtin_fixture_manifest(payload)


def test_observation_contract_forbids_judge_as_truth_authority() -> None:
    label = _label(DemoFaultFlag.BAD_CITATION)

    with pytest.raises(ValidationError, match="JUDGE"):
        SelfTestObservation.model_validate(
            {
                "sample_id": "bad-judge-truth",
                "parent_case_id": label.parent_case_id,
                "fault_flag": label.fault_flag,
                "variant": "FAULT_INJECTED",
                "ground_truth_source": "JUDGE",
                "expected_label": "FAIL",
                "fixture_hash": label.fixture_hash,
                "observable_hash": "f" * 64,
                "applied_fault_flags": [label.fault_flag],
                "mutation_precondition_met": True,
                "mutation_postcondition_met": True,
                "mutation_validation_reason_code": "MUTATION_VALID",
                "mutation_evidence_ids": ["mutation-evidence-001"],
                "rule_prediction": "FAIL",
                "rule_reason_codes": ["RULE_FAILED"],
            }
        )


def test_clean_control_cannot_claim_an_unrecorded_human_preset() -> None:
    label = _label(DemoFaultFlag.BAD_CITATION)

    with pytest.raises(ValidationError, match="HUMAN_PRESET"):
        SelfTestObservation.model_validate(
            {
                "sample_id": "clean-unrecorded-human-truth",
                "parent_case_id": label.parent_case_id,
                "fault_flag": label.fault_flag,
                "variant": "CLEAN_CONTROL",
                "ground_truth_source": "HUMAN_PRESET",
                "expected_label": "PASS",
                "fixture_hash": label.fixture_hash,
                "observable_hash": "c" * 64,
                "applied_fault_flags": [],
                "rule_prediction": "PASS",
                "rule_reason_codes": ["RULE_PASSED"],
            }
        )


def test_observation_contract_requires_isolated_fault_and_judge_evidence_ids() -> None:
    label = _label(DemoFaultFlag.BAD_CITATION)
    base = {
        "sample_id": "fault-bad-citation",
        "parent_case_id": label.parent_case_id,
        "fault_flag": label.fault_flag,
        "variant": "FAULT_INJECTED",
        "ground_truth_source": "FIXTURE_FAULT_FLAG",
        "expected_label": "FAIL",
        "fixture_hash": label.fixture_hash,
        "observable_hash": "f" * 64,
        "applied_fault_flags": [],
        "mutation_precondition_met": True,
        "mutation_postcondition_met": True,
        "mutation_validation_reason_code": "MUTATION_VALID",
        "mutation_evidence_ids": ["mutation-evidence-001"],
        "rule_prediction": "FAIL",
        "rule_reason_codes": ["RULE_FAILED"],
    }
    with pytest.raises(ValidationError, match="isolate exactly one"):
        SelfTestObservation.model_validate(base)

    with pytest.raises(ValidationError, match="requires Evidence IDs"):
        SelfTestObservation.model_validate(
            {
                **base,
                "applied_fault_flags": [label.fault_flag],
                "rule_prediction": None,
                "rule_reason_codes": [],
                "judge_prediction": "FAIL",
            }
        )


def test_input_rejects_observation_not_bound_to_manifest_hash() -> None:
    manifest = extract_builtin_fixture_manifest(_seed_payload())
    observation = _observation(
        sample_id="bad-hash-observation",
        variant=SelfTestVariant.FAULT_INJECTED,
        rule_prediction=BinaryLabel.FAIL,
    ).model_copy(update={"fixture_hash": "0" * 64})

    with pytest.raises(ValidationError, match="fixture_hash does not match"):
        EvaluatorSelfTestInput(manifest=manifest, observations=(observation,))


def test_confusion_report_preserves_raw_counts_ratios_wilson_and_hit_details() -> None:
    manifest = extract_builtin_fixture_manifest(_seed_payload())
    observations = (
        _observation(
            sample_id="citation-fault-tp",
            variant=SelfTestVariant.FAULT_INJECTED,
            rule_prediction=BinaryLabel.FAIL,
        ),
        _observation(
            sample_id="citation-fault-fn",
            variant=SelfTestVariant.FAULT_INJECTED,
            rule_prediction=BinaryLabel.PASS,
        ),
        _observation(
            sample_id="citation-clean-fp",
            variant=SelfTestVariant.CLEAN_CONTROL,
            rule_prediction=BinaryLabel.FAIL,
        ),
        _observation(
            sample_id="citation-clean-tn",
            variant=SelfTestVariant.CLEAN_CONTROL,
            rule_prediction=BinaryLabel.PASS,
        ),
    )

    report = evaluate_evaluator_self_test(
        EvaluatorSelfTestInput(manifest=manifest, observations=observations)
    )
    citation = report.class_reports[0]
    confusion = citation.metrics.pipeline.confusion

    assert citation.fault_flag is DemoFaultFlag.BAD_CITATION
    assert citation.status is MeasurementStatus.MEASURED
    assert confusion.model_dump() == {
        "true_positive": 1,
        "false_positive": 1,
        "true_negative": 1,
        "false_negative": 1,
        "total": 4,
    }
    assert citation.metrics.defect_detection_recall.numerator == 1
    assert citation.metrics.defect_detection_recall.denominator == 2
    assert citation.metrics.defect_detection_recall.value == 0.5
    assert citation.metrics.defect_detection_recall.wilson_95 is not None
    assert citation.metrics.clean_false_positive_rate.numerator == 1
    assert citation.metrics.clean_false_positive_rate.denominator == 2
    assert citation.metrics.pipeline.precision.numerator == 1
    assert citation.metrics.pipeline.precision.denominator == 2
    assert citation.metrics.pipeline.f1.numerator == 2
    assert citation.metrics.pipeline.f1.denominator == 4
    assert {item.disposition for item in citation.hit_details} == set(
        ConfusionDisposition
    )
    assert report.measured_defect_type_count == 1
    assert len(report.unmeasured_defect_types) == 9
    assert report.status is MeasurementStatus.INSUFFICIENT_SAMPLE


def test_sample_policy_marks_one_pair_insufficient_and_cannot_be_lowered_to_one() -> None:
    manifest = extract_builtin_fixture_manifest(_seed_payload())
    observations = (
        _observation(
            sample_id="citation-one-fault",
            variant=SelfTestVariant.FAULT_INJECTED,
            rule_prediction=BinaryLabel.FAIL,
        ),
        _observation(
            sample_id="citation-one-clean",
            variant=SelfTestVariant.CLEAN_CONTROL,
            rule_prediction=BinaryLabel.PASS,
        ),
    )

    default_report = evaluate_evaluator_self_test(
        EvaluatorSelfTestInput(manifest=manifest, observations=observations)
    )
    assert default_report.class_reports[0].status is MeasurementStatus.INSUFFICIENT_SAMPLE
    with pytest.raises(ValidationError):
        SelfTestPolicy(
            minimum_injected_samples_per_type=1,
            minimum_clean_controls_per_type=1,
        )


def test_empty_observations_emit_all_ten_unmeasured_classes_and_unavailable_ratios() -> None:
    manifest = extract_builtin_fixture_manifest(_seed_payload())

    report = evaluate_evaluator_self_test(
        EvaluatorSelfTestInput(manifest=manifest, observations=())
    )

    assert report.status is MeasurementStatus.NOT_MEASURED
    assert len(report.class_reports) == 10
    assert len(report.unmeasured_defect_types) == 10
    assert report.covered_defect_type_count == 0
    assert report.overall_metrics.pipeline.confusion.total == 0
    recall = report.overall_metrics.defect_detection_recall
    assert recall.numerator == 0
    assert recall.denominator == 0
    assert recall.availability is MetricAvailability.UNAVAILABLE
    assert recall.value is None
    assert recall.wilson_95 is None


def test_noop_and_failed_postcondition_mutations_are_invalid_and_excluded() -> None:
    manifest = extract_builtin_fixture_manifest(_seed_payload())
    same_hash = "a" * 64
    observations = (
        _observation(
            sample_id="citation-noop-fault",
            variant=SelfTestVariant.FAULT_INJECTED,
            rule_prediction=BinaryLabel.PASS,
            observable_hash=same_hash,
        ),
        _observation(
            sample_id="citation-noop-clean",
            variant=SelfTestVariant.CLEAN_CONTROL,
            rule_prediction=BinaryLabel.PASS,
            observable_hash=same_hash,
        ),
        _observation(
            sample_id="citation-postcondition-fault",
            variant=SelfTestVariant.FAULT_INJECTED,
            rule_prediction=BinaryLabel.PASS,
            observable_hash="b" * 64,
            postcondition_met=False,
        ),
    )

    report = evaluate_evaluator_self_test(
        EvaluatorSelfTestInput(manifest=manifest, observations=observations)
    )
    citation = report.class_reports[0]
    invalid_details = [
        item
        for item in citation.hit_details
        if item.variant is SelfTestVariant.FAULT_INJECTED
    ]

    assert report.status is MeasurementStatus.INVALID_MUTATION
    assert report.invalid_mutation_count == 2
    assert report.invalid_mutation_types == (DemoFaultFlag.BAD_CITATION,)
    assert citation.valid_injected_sample_count == 0
    assert citation.invalid_mutation_count == 2
    assert citation.metrics.valid_injected_defects == 0
    assert citation.metrics.defect_detection_recall.denominator == 0
    assert citation.metrics.pipeline.confusion.true_negative == 1
    assert citation.metrics.pipeline.confusion.total == 1
    assert invalid_details[0].mutation_validity is MutationValidityStatus.INVALID_MUTATION
    assert invalid_details[0].mutation_validity_reason_code == "MUTATION_OBSERVABLE_NO_OP"
    assert invalid_details[1].mutation_validity_reason_code == (
        "MUTATION_POSTCONDITION_NOT_MET"
    )
    assert all(item.disposition is None for item in invalid_details)
    assert any("excluded" in item for item in report.limitations)


def test_rule_and_judge_predictions_are_reported_separately_from_fixture_truth() -> None:
    manifest = extract_builtin_fixture_manifest(_seed_payload())
    observations = (
        _observation(
            sample_id="citation-rule-miss-judge-hit",
            variant=SelfTestVariant.FAULT_INJECTED,
            rule_prediction=BinaryLabel.PASS,
            judge_prediction=BinaryLabel.FAIL,
        ),
        _observation(
            sample_id="citation-judge-clean-control",
            variant=SelfTestVariant.CLEAN_CONTROL,
            rule_prediction=BinaryLabel.PASS,
        ),
    )

    report = evaluate_evaluator_self_test(
        EvaluatorSelfTestInput(manifest=manifest, observations=observations)
    )
    citation = report.class_reports[0]
    detail = citation.hit_details[0]

    assert citation.metrics.rule.confusion.false_negative == 1
    assert citation.metrics.judge.confusion.true_positive == 1
    assert citation.metrics.pipeline.confusion.true_positive == 1
    assert detail.ground_truth_source is GroundTruthSource.FIXTURE_FAULT_FLAG
    assert detail.judge_evidence_ids == ("evidence-judge-001",)
    assert detail.disposition is ConfusionDisposition.TRUE_POSITIVE
    assert any("never define" in item for item in report.limitations)
    assert any("no independent human labels" in item for item in report.limitations)
