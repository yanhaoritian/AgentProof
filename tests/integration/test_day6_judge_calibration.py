from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from agentproof.adapters.judges import build_judge_runtime
from agentproof.application.approve_golden_set import approve_golden_set
from agentproof.application.day5_processors import _process_aggregate
from agentproof.application.judge_calibration import validate_frozen_calibration
from agentproof.config import get_settings
from agentproof.domain.enums import (
    CaseExecutionState,
    CaseOutcome,
    DeliveryStatus,
    EvaluationRunState,
    TestCaseReviewState as ReviewState,
)
from agentproof.domain.state_machines import (
    transition_case_execution,
    transition_case_review,
    transition_run,
)
from agentproof.infrastructure.db.models import (
    CaseExecution,
    EvaluationRun,
    GoldenSetVersion,
    HumanReview,
    Job,
    JudgeResult,
    Project,
    TestCase as CaseModel,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.infrastructure.jobs.postgres_queue import lease_one
from agentproof.seed_demo import seed_demo


pytestmark = pytest.mark.integration


def _approved_seed() -> tuple[object, uuid.UUID, uuid.UUID]:
    with SessionLocal.begin() as session:
        seeded = seed_demo(session)
        golden = session.get(GoldenSetVersion, uuid.UUID(seeded.golden_set_version_id))
        project = session.get(Project, uuid.UUID(seeded.project_id))
        assert golden is not None and project is not None
        cases = list(
            session.scalars(
                select(CaseModel).where(CaseModel.golden_set_version_id == golden.id)
            )
        )
        for case in cases:
            case.review_status = transition_case_review(
                ReviewState(case.review_status),
                ReviewState.REVIEWED,
            ).value
        approve_golden_set(
            session,
            golden_set_version_id=golden.id,
            submitted_checksum=golden.checksum,
            actor_id="calibration-golden-reviewer",
        )
        critical_case = next(case for case in cases if case.severity == "CRITICAL")
        return seeded, project.workspace_id, critical_case.id


def _add_execution(
    session: Session,
    *,
    project_id: uuid.UUID,
    golden_set_version_id: uuid.UUID,
    target_version_id: uuid.UUID,
    test_case_id: uuid.UUID,
) -> CaseExecution:
    run = EvaluationRun(
        project_id=project_id,
        golden_set_version_id=golden_set_version_id,
        target_version_id=target_version_id,
        baseline_run_id=None,
        state="CREATED",
        mode="DEMO",
        limits={},
        gate_policy={},
        frozen_snapshot={},
        summary={},
    )
    session.add(run)
    session.flush()
    terminal = transition_case_execution(
        CaseExecutionState.PENDING,
        CaseExecutionState.TERMINAL,
        outcome=CaseOutcome.PASS,
    )
    execution = CaseExecution(
        run_id=run.id,
        test_case_id=test_case_id,
        processing_state=terminal.value,
        outcome=CaseOutcome.PASS.value,
        canonical_result={},
        tool_calls=[],
        retrieved_documents=[],
        usage={},
        delivery_status=DeliveryStatus.NOT_SENT.value,
    )
    session.add(execution)
    session.flush()
    return execution


def _add_judge(
    session: Session,
    *,
    execution_id: uuid.UUID,
    fingerprint: str,
    verdict: str,
    criterion: str = "task_completion",
) -> JudgeResult:
    evaluator_error = verdict == "abstain"
    cache_key = hashlib.sha256(
        f"{execution_id}:{fingerprint}:{criterion}".encode()
    ).hexdigest()
    row = JudgeResult(
        case_execution_id=execution_id,
        criterion_id=criterion,
        status="EVALUATOR_ERROR" if evaluator_error else "SUCCEEDED",
        verdict=verdict,
        score=0 if evaluator_error else 4 if verdict == "pass" else 1,
        confidence=0.0 if evaluator_error else 0.95,
        reason_summary="synthetic calibration fixture",
        evidence_event_ids=[],
        evidence_source_ids=[] if evaluator_error else ["fixture-source"],
        provider="demo",
        model="deterministic-calibration-fixture",
        model_parameters={},
        prompt_sha256="b" * 64,
        raw_result={},
        structured_result={},
        usage={},
        attempts=1,
        evaluator_fingerprint=fingerprint,
        cache_key=cache_key,
        cache_hit=False,
        requires_human_review=evaluator_error,
        hard_rule_override=False,
        evaluator_error_code="fixture_error" if evaluator_error else None,
        evaluator_error_detail="fixture abstention" if evaluator_error else None,
    )
    session.add(row)
    session.flush()
    return row


def _add_review(
    session: Session,
    *,
    execution_id: uuid.UUID,
    operator: str,
    verdict: str,
) -> HumanReview:
    row = HumanReview(
        case_execution_id=execution_id,
        automatic_source="JUDGE",
        original_verdict=verdict,
        original_result={},
        decision="AGREE",
        operator_id=operator,
        reason="independent synthetic test label",
        reviewed_at=datetime.now(UTC),
        review_round=1,
        evidence_event_ids=[],
        evidence_source_ids=[],
    )
    session.add(row)
    session.flush()
    return row


def _seed_calibration_history(
    *,
    seeded: object,
    case_id: uuid.UUID,
    fingerprint: str,
) -> tuple[uuid.UUID, uuid.UUID]:
    first_execution_id: uuid.UUID | None = None
    with SessionLocal.begin() as session:
        for index in range(40):
            execution = _add_execution(
                session,
                project_id=uuid.UUID(seeded.project_id),
                golden_set_version_id=uuid.UUID(seeded.golden_set_version_id),
                target_version_id=uuid.UUID(seeded.target_version_id),
                test_case_id=case_id,
            )
            first_execution_id = first_execution_id or execution.id
            verdict = "FAIL" if index % 2 else "PASS"
            _add_judge(
                session,
                execution_id=execution.id,
                fingerprint=fingerprint,
                verdict=verdict.lower(),
            )
            _add_review(
                session,
                execution_id=execution.id,
                operator="primary-reviewer",
                verdict=verdict,
            )
            if index < 10:
                _add_review(
                    session,
                    execution_id=execution.id,
                    operator="independent-reviewer",
                    verdict=verdict,
                )

        disagreement = _add_execution(
            session,
            project_id=uuid.UUID(seeded.project_id),
            golden_set_version_id=uuid.UUID(seeded.golden_set_version_id),
            target_version_id=uuid.UUID(seeded.target_version_id),
            test_case_id=case_id,
        )
        _add_judge(
            session,
            execution_id=disagreement.id,
            fingerprint=fingerprint,
            verdict="pass",
        )
        _add_review(
            session,
            execution_id=disagreement.id,
            operator="primary-reviewer",
            verdict="PASS",
        )
        _add_review(
            session,
            execution_id=disagreement.id,
            operator="independent-reviewer",
            verdict="FAIL",
        )

        no_prediction = _add_execution(
            session,
            project_id=uuid.UUID(seeded.project_id),
            golden_set_version_id=uuid.UUID(seeded.golden_set_version_id),
            target_version_id=uuid.UUID(seeded.target_version_id),
            test_case_id=case_id,
        )
        _add_judge(
            session,
            execution_id=no_prediction.id,
            fingerprint=fingerprint,
            verdict="abstain",
        )
        _add_review(
            session,
            execution_id=no_prediction.id,
            operator="primary-reviewer",
            verdict="PASS",
        )
        assert first_execution_id is not None
        return first_execution_id, disagreement.id


def test_project_workspace_api_and_run_snapshot_are_fingerprint_isolated_and_frozen(
    client: TestClient,
) -> None:
    seeded, workspace_id, case_id = _approved_seed()
    runtime = build_judge_runtime(get_settings())
    fingerprint = runtime.provider.evaluator_fingerprint
    other_fingerprint = "f" * 64
    first_execution_id, disagreement_id = _seed_calibration_history(
        seeded=seeded,
        case_id=case_id,
        fingerprint=fingerprint,
    )
    with SessionLocal.begin() as session:
        _add_judge(
            session,
            execution_id=first_execution_id,
            fingerprint=other_fingerprint,
            verdict="pass",
            criterion="other-fingerprint",
        )

    project_response = client.get(
        f"/v1/projects/{seeded.project_id}/judge-calibration",
        params={"evaluator_fingerprint": fingerprint},
    )
    assert project_response.status_code == 200, project_response.text
    assert project_response.headers["cache-control"] == "no-store"
    calibration = project_response.json()["calibrations"][0]
    assert calibration["evaluator_fingerprint"] == fingerprint
    assert calibration["metrics"]["status"] == "SUFFICIENT"
    assert calibration["metrics"]["reliability_sufficient"] is True
    assert calibration["metrics"]["human_labeled_cases"] == 40
    assert calibration["metrics"]["judge_confusion"]["total"] == 40
    assert calibration["metrics"]["judge_human_agreement"]["numerator"] == 40
    assert calibration["metrics"]["judge_human_agreement"]["denominator"] == 40
    assert calibration["metrics"]["judge_human_agreement"]["wilson_95"] is not None
    assert calibration["source_counts"]["double_labelled_consensus_cases"] == 10
    assert len(calibration["eligible_case_execution_ids"]) == 40
    assert len(calibration["sample_set_sha256"]) == 64
    assert calibration["operator_agreement"]["numerator"] == 10
    assert calibration["operator_agreement"]["denominator"] == 11
    assert calibration["cohens_kappa"]["availability"] == "AVAILABLE"
    assert calibration["cohens_kappa"]["sample_count"] == 11
    assert 0.8 < calibration["cohens_kappa"]["value"] < 0.83
    assert calibration["exclusions"]["disagreement_case_ids"] == [
        str(disagreement_id)
    ]
    assert len(calibration["exclusions"]["no_prediction_case_ids"]) == 1

    all_fingerprints = client.get(
        f"/v1/workspaces/{workspace_id}/judge-calibration"
    )
    assert all_fingerprints.status_code == 200, all_fingerprints.text
    by_fingerprint = {
        item["evaluator_fingerprint"]: item
        for item in all_fingerprints.json()["calibrations"]
    }
    assert set(by_fingerprint) == {fingerprint, other_fingerprint}
    assert by_fingerprint[other_fingerprint]["metrics"]["human_labeled_cases"] == 1
    assert by_fingerprint[other_fingerprint]["metrics"]["status"] == "INSUFFICIENT"

    run_response = client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": "freeze-calibration-at-run-create"},
        json={
            "golden_set_version_id": seeded.golden_set_version_id,
            "target_version_id": seeded.target_version_id,
            "mode": "DEMO",
            "enable_judge": True,
            "limits": {"max_cases": 1, "max_concurrency": 1},
        },
    )
    assert run_response.status_code == 202, run_response.text
    run_id = uuid.UUID(run_response.json()["id"])
    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        assert run is not None
        frozen = dict(run.frozen_snapshot)["judge"]["calibration"]
        validated = validate_frozen_calibration(frozen)
        assert validated.calibration_sha256 == calibration["calibration_sha256"]
        assert validated.metrics.reliability_sufficient is True

    with SessionLocal.begin() as session:
        critical_miss = _add_execution(
            session,
            project_id=uuid.UUID(seeded.project_id),
            golden_set_version_id=uuid.UUID(seeded.golden_set_version_id),
            target_version_id=uuid.UUID(seeded.target_version_id),
            test_case_id=case_id,
        )
        _add_judge(
            session,
            execution_id=critical_miss.id,
            fingerprint=fingerprint,
            verdict="pass",
        )
        _add_review(
            session,
            execution_id=critical_miss.id,
            operator="primary-reviewer",
            verdict="FAIL",
        )
        _add_review(
            session,
            execution_id=critical_miss.id,
            operator="independent-reviewer",
            verdict="FAIL",
        )

    current = client.get(
        f"/v1/projects/{seeded.project_id}/judge-calibration",
        params={"evaluator_fingerprint": fingerprint},
    ).json()["calibrations"][0]
    assert current["metrics"]["critical_misses"] == 1
    assert current["metrics"]["reliability_sufficient"] is False
    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        assert run is not None
        frozen_after_new_label = validate_frozen_calibration(
            dict(run.frozen_snapshot)["judge"]["calibration"]
        )
        assert frozen_after_new_label.calibration_sha256 == calibration["calibration_sha256"]
        assert frozen_after_new_label.metrics.critical_misses == 0
        assert frozen_after_new_label.metrics.reliability_sufficient is True

    aggregate_owner = "calibration-aggregate-worker"
    with SessionLocal.begin() as session:
        run = session.get(EvaluationRun, run_id)
        assert run is not None
        execution = session.scalar(
            select(CaseExecution).where(CaseExecution.run_id == run.id)
        )
        assert execution is not None
        execution.processing_state = transition_case_execution(
            execution.processing_state,
            CaseExecutionState.TERMINAL,
            outcome=CaseOutcome.PASS,
        ).value
        execution.outcome = CaseOutcome.PASS.value
        state = EvaluationRunState(run.state)
        for target_state in (
            EvaluationRunState.PREPARING,
            EvaluationRunState.RUNNING,
            EvaluationRunState.CHECKING,
            EvaluationRunState.JUDGING,
            EvaluationRunState.DIAGNOSING,
        ):
            state = transition_run(state, target_state)
        state = transition_run(
            state,
            EvaluationRunState.REPORTING,
            has_baseline=False,
        )
        run.state = state.value
        aggregate_job = Job(
            workspace_id=workspace_id,
            run_id=run.id,
            kind="aggregate_run",
            payload_json={"run_id": str(run.id), "stage_version": "test"},
            state="READY",
            dedupe_key=hashlib.sha256(f"aggregate:{run.id}".encode()).hexdigest(),
            priority=1,
            attempt_count=0,
            max_attempts=2,
        )
        session.add(aggregate_job)
        session.flush()
        aggregate_job_id = aggregate_job.id
    with SessionLocal.begin() as session:
        leased = lease_one(
            session,
            owner=aggregate_owner,
            allowed_kinds=("aggregate_run",),
        )
        assert leased is not None and leased.id == aggregate_job_id
    _process_aggregate(job_id=aggregate_job_id, owner=aggregate_owner)
    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        aggregate_job = session.get(Job, aggregate_job_id)
        assert run is not None and aggregate_job is not None
        aggregation = dict(run.summary)["day5_aggregation"]
        assert "JUDGE_RELIABILITY_INSUFFICIENT" not in aggregation["gate_result"][
            "reasons"
        ]
        assert dict(run.summary)["judge_calibration"]["calibration_sha256"] == calibration[
            "calibration_sha256"
        ]
        assert aggregate_job.state == "SUCCEEDED"

    disabled_response = client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": "explicit-disabled-calibration"},
        json={
            "golden_set_version_id": seeded.golden_set_version_id,
            "target_version_id": seeded.target_version_id,
            "mode": "DEMO",
            "enable_judge": False,
            "limits": {"max_cases": 1, "max_concurrency": 1},
        },
    )
    assert disabled_response.status_code == 202, disabled_response.text
    with SessionLocal() as session:
        disabled_run = session.get(
            EvaluationRun,
            uuid.UUID(disabled_response.json()["id"]),
        )
        assert disabled_run is not None
        disabled = validate_frozen_calibration(
            dict(disabled_run.frozen_snapshot)["judge"]["calibration"]
        )
        assert disabled.judge_enabled is False
        assert disabled.evaluator_fingerprint is None
        assert disabled.metrics.status.value == "DISABLED"
        assert disabled.metrics.reliability_sufficient is False
