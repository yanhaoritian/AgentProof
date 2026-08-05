from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentproof.adapters.targets import DemoFaultFlag
from agentproof.services.evaluator_self_test import (
    ConfusionDisposition,
    GroundTruthSource,
    MeasurementStatus,
    MutationValidityStatus,
    SelfTestVariant,
)
from agentproof.services.evaluator_self_test_runner import (
    CodeShaSource,
    EvaluatorSelfTestRun,
    run_evaluator_self_test_sync,
)
from agentproof.day7_self_test import verify_evaluator_self_test_bundle
from agentproof.services.metrics import MetricAvailability


pytestmark = pytest.mark.integration

CODE_SHA = "533738d885dd0c1491972ad1c6d1a8ba8aa9d61a"
IMAGE_DIGEST = f"sha256:{'1' * 64}"
BEFORE_CONFUSION = {
    "true_positive": 6,
    "false_positive": 0,
    "true_negative": 11,
    "false_negative": 5,
    "total": 22,
}


def test_runner_produces_raw_ten_type_evaluator_confusion_evidence() -> None:
    result = run_evaluator_self_test_sync(
        code_sha=CODE_SHA,
        image_digest=IMAGE_DIGEST,
    )
    report = result.report

    assert result.code_sha == CODE_SHA
    assert result.agentproof_image_digest == IMAGE_DIGEST
    assert result.code_sha_source is CodeShaSource.ARGUMENT
    assert result.fixture_manifest_hash == report.fixture_manifest_hash
    assert len(result.source_tree_sha256) == 64
    assert result.observation_count == 22
    assert len(result.observations) == 22
    assert sum(
        item.observation.variant is SelfTestVariant.CLEAN_CONTROL
        for item in result.observations
    ) == 11
    assert sum(
        item.observation.variant is SelfTestVariant.FAULT_INJECTED
        for item in result.observations
    ) == 11
    assert report.expected_defect_type_count == 10
    assert report.covered_defect_type_count == 10
    assert report.measured_defect_type_count == 1
    assert report.invalid_mutation_count == 0
    assert report.invalid_mutation_types == ()
    assert report.unmeasured_defect_types == ()
    assert len(report.insufficient_defect_types) == 9
    assert report.status is MeasurementStatus.INSUFFICIENT_SAMPLE
    assert BEFORE_CONFUSION == {
        "true_positive": 6,
        "false_positive": 0,
        "true_negative": 11,
        "false_negative": 5,
        "total": 22,
    }

    assert result.confusion.model_dump() == {
        "true_positive": 11,
        "false_positive": 0,
        "true_negative": 11,
        "false_negative": 0,
        "total": 22,
    }
    recall = result.ratios.defect_detection_recall
    assert recall.numerator == 11
    assert recall.denominator == 11
    assert recall.availability is MetricAvailability.AVAILABLE
    assert recall.wilson_95 is not None
    clean_fpr = result.ratios.clean_false_positive_rate
    assert clean_fpr.numerator == 0
    assert clean_fpr.denominator == 11
    assert clean_fpr.wilson_95 is not None

    assert report.overall_metrics.rule.confusion == result.confusion
    assert report.overall_metrics.judge.measured_samples == 0
    assert report.overall_metrics.judge.missing_predictions == 22

    recorded_by_id = {
        item.observation.sample_id: item for item in result.observations
    }
    for item in result.observations:
        observation = item.observation
        if observation.variant is SelfTestVariant.FAULT_INJECTED:
            assert item.disposition is ConfusionDisposition.TRUE_POSITIVE
            assert item.mutation_validity is MutationValidityStatus.VALID
            assert item.mutation_validity_reason_code == "MUTATION_VALID"
            assert observation.ground_truth_source is GroundTruthSource.FIXTURE_FAULT_FLAG
            assert observation.mutation_precondition_met is True
            assert observation.mutation_postcondition_met is True
        else:
            assert item.disposition is ConfusionDisposition.TRUE_NEGATIVE
            assert item.mutation_validity is MutationValidityStatus.NOT_APPLICABLE
            assert (
                observation.ground_truth_source
                is GroundTruthSource.FIXTURE_CLEAN_EXPECTATION
            )
    report_sample_ids = {
        detail.sample_id
        for class_report in report.class_reports
        for detail in class_report.hit_details
    }
    assert set(recorded_by_id) == report_sample_ids

    by_flag = {item.fault_flag: item for item in report.class_reports}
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


def test_python_module_cli_writes_the_complete_machine_readable_result(
    tmp_path: Path,
) -> None:
    repository_root = Path(__file__).resolve().parents[2]
    output_root = tmp_path / "evaluator-self-test"
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(repository_root / "src")
    environment["AGENTPROOF_IMAGE_DIGEST"] = IMAGE_DIGEST

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "agentproof.day7_self_test",
            "--output-root",
            str(output_root),
            "--generation-id",
            "integration-self-test-001",
            "--code-sha",
            CODE_SHA,
            "--image-digest",
            IMAGE_DIGEST,
        ],
        cwd=repository_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    stdout = json.loads(completed.stdout)
    bundle = verify_evaluator_self_test_bundle(
        Path(stdout["bundle_root"]),
        output_root=output_root,
    )
    payload = json.loads(bundle.evidence_path.read_text(encoding="utf-8"))
    validated = EvaluatorSelfTestRun.model_validate(payload)
    assert stdout["observation_count"] == 22
    assert validated.code_sha == CODE_SHA
    assert validated.agentproof_image_digest == IMAGE_DIGEST
    assert stdout["manifest"] == str(bundle.manifest_path)
    assert payload["fixture_manifest_hash"] == stdout["fixture_manifest_hash"]
    assert payload["observation_count"] == len(payload["observations"]) == 22
    assert payload["confusion"] == {
        "false_negative": 0,
        "false_positive": 0,
        "total": 22,
        "true_negative": 11,
        "true_positive": 11,
    }
    assert payload["ratios"]["defect_detection_recall"]["wilson_95"] is not None
    assert payload["ratios"]["clean_false_positive_rate"]["wilson_95"] is not None
