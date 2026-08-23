from __future__ import annotations

import asyncio
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from agentproof.adapters.judges import build_judge_runtime
from agentproof.application.approve_golden_set import approve_golden_set
from agentproof.application.artifacts import register_artifact
from agentproof.application.day4_processors import process_one_evaluation_job
from agentproof.application.day5_processors import (
    Day5ContractError,
    _build_report_document,
    process_one_day5_job,
)
from agentproof.application.runner_processor import process_one_runner_job
from agentproof.config import Settings, get_settings
from agentproof.domain.enums import (
    EvaluationRunState,
    GateDecision,
    GateReasonCode,
    TestCaseReviewState as ReviewState,
)
from agentproof.domain.gate_policy import GatePolicy
from agentproof.domain.state_machines import transition_case_review, transition_run
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db.models import (
    AuditLog,
    Comparison,
    Diagnosis,
    EvaluationRun,
    GoldenSetVersion,
    Job,
    Project,
    Report,
    TestCase as CaseModel,
    TraceEventRecord,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.seed_demo import seed_demo
from agentproof.services.aggregation import (
    AutomaticFailureBasis,
    GateAggregationInput,
    GateAggregationResult,
    GateCaseFact,
    aggregate_gate,
)
from agentproof.services.reporting import (
    JudgeCalibrationV01,
    ReportDocumentV01,
    ReportMetricsV01,
    ReportPairedChanges,
    ReportRateV01,
    ReportRiskSummaryV01,
    ReportScope,
    report_checksum_v01,
    report_json_bytes_v01,
)


pytestmark = pytest.mark.integration


def _approved_seed() -> object:
    with SessionLocal.begin() as session:
        seeded = seed_demo(session)
        golden = session.get(GoldenSetVersion, uuid.UUID(seeded.golden_set_version_id))
        assert golden is not None
        cases = list(
            session.scalars(
                select(CaseModel).where(CaseModel.golden_set_version_id == golden.id)
            )
        )
        for case in cases:
            case.review_status = transition_case_review(
                ReviewState(case.review_status), ReviewState.REVIEWED
            ).value
        approve_golden_set(
            session,
            golden_set_version_id=golden.id,
            submitted_checksum=golden.checksum,
            actor_id="day5-reviewer",
        )
        return seeded


def _create_run(
    client: TestClient,
    *,
    seeded: object,
    target_version_id: str,
    key: str,
    baseline_run_id: uuid.UUID | None = None,
    max_cases: int = 10,
) -> uuid.UUID:
    payload: dict[str, object] = {
        "golden_set_version_id": seeded.golden_set_version_id,
        "target_version_id": target_version_id,
        "mode": "DEMO",
        "enable_judge": True,
        "limits": {
            "max_cases": max_cases,
            "max_concurrency": 2,
            "case_timeout_ms": 20_000,
            "budget_units": 200_000,
        },
    }
    if baseline_run_id is not None:
        payload["baseline_run_id"] = str(baseline_run_id)
    response = client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": key},
        json=payload,
    )
    assert response.status_code == 202, response.text
    return uuid.UUID(response.json()["id"])


def _drain_run(run_id: uuid.UUID, *, artifact_root: Path) -> None:
    settings = Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=artifact_root,
    )
    runtime = build_judge_runtime(get_settings())

    async def drain() -> None:
        for index in range(100):
            if not await process_one_runner_job(
                owner=f"day5-runner-{run_id}-{index}", settings=settings
            ):
                break
        else:
            raise AssertionError("runner did not drain within the bounded test loop")
        for index in range(200):
            if not await process_one_evaluation_job(
                owner=f"day5-evaluator-{run_id}-{index}", judge_runtime=runtime
            ):
                break
        else:
            raise AssertionError("evaluation did not drain within the bounded test loop")
        for index in range(200):
            if not await process_one_day5_job(
                owner=f"day5-control-{run_id}-{index}", settings=settings
            ):
                break
        else:
            raise AssertionError("Day 5 did not drain within the bounded test loop")

    asyncio.run(drain())
    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        jobs = list(
            session.execute(
                select(Job.kind, Job.state, Job.last_error_code, Job.last_error_detail)
                .where(Job.run_id == run_id)
                .order_by(Job.created_at, Job.id)
            )
        )
        assert run is not None and run.state == "COMPLETED", {
            "summary": dict(run.summary) if run is not None else None,
            "jobs": jobs,
        }


def _advance_candidate_to_comparing(
    run_id: uuid.UUID,
    *,
    artifact_root: Path,
) -> None:
    """Drain a one-case candidate only through its compare Job barrier."""

    settings = Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=artifact_root,
    )
    runtime = build_judge_runtime(get_settings())

    async def advance() -> None:
        for index in range(20):
            if not await process_one_runner_job(
                owner=f"comparison-api-runner-{run_id}-{index}",
                settings=settings,
            ):
                break
        for index in range(40):
            if not await process_one_evaluation_job(
                owner=f"comparison-api-evaluator-{run_id}-{index}",
                judge_runtime=runtime,
            ):
                break
        assert await process_one_day5_job(
            owner=f"comparison-api-control-{run_id}",
            settings=settings,
        )

    asyncio.run(advance())
    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        compare_jobs = list(
            session.scalars(
                select(Job).where(
                    Job.run_id == run_id,
                    Job.kind == "compare_versions",
                )
            )
        )
        assert run is not None and run.state == "COMPARING"
        assert len(compare_jobs) == 1 and compare_jobs[0].state == "READY"


def _completed_run_without_workflow_rows(
    session: Session,
    source: EvaluationRun,
) -> EvaluationRun:
    state = EvaluationRunState.CREATED
    for target in (
        EvaluationRunState.QUEUED,
        EvaluationRunState.PREPARING,
        EvaluationRunState.RUNNING,
        EvaluationRunState.CHECKING,
        EvaluationRunState.JUDGING,
        EvaluationRunState.DIAGNOSING,
        EvaluationRunState.REPORTING,
        EvaluationRunState.COMPLETED,
    ):
        state = transition_run(
            state,
            target,
            has_baseline=False if state is EvaluationRunState.DIAGNOSING else None,
            report_artifact_persisted=(
                state is EvaluationRunState.REPORTING
                and target is EvaluationRunState.COMPLETED
            ),
        )
    clone = EvaluationRun(
        project_id=source.project_id,
        golden_set_version_id=source.golden_set_version_id,
        target_version_id=source.target_version_id,
        baseline_run_id=None,
        state=state.value,
        mode=source.mode,
        limits=dict(source.limits),
        gate_policy=dict(source.gate_policy),
        frozen_snapshot=dict(source.frozen_snapshot),
        summary=dict(source.summary),
        enqueued_at=source.enqueued_at,
    )
    session.add(clone)
    session.flush()
    return clone


def _legacy_document(*, project_id: uuid.UUID, run_id: uuid.UUID) -> ReportDocumentV01:
    zero_rate = ReportRateV01(numerator=0, denominator=0, value=0.0)
    return ReportDocumentV01(
        decision=GateDecision.NEEDS_REVIEW,
        confidence="LOW",
        gate_reasons=(GateReasonCode.JUDGE_RELIABILITY_INSUFFICIENT,),
        scope=ReportScope(
            project_id=str(project_id),
            run_id=str(run_id),
            target_version="legacy-target-v1",
            baseline_version=None,
            golden_set_version="legacy-golden-v1",
            valid_cases=0,
            invalid_cases=0,
            inconclusive_cases=0,
        ),
        metrics=ReportMetricsV01(
            total_cases=0,
            passed_cases=0,
            failed_cases=0,
            target_error_cases=0,
            target_timeout_cases=0,
            evaluator_error_cases=0,
            ambiguous_delivery_cases=0,
            skipped_cases=0,
            cancelled_cases=0,
            overall_pass_rate=zero_rate,
            critical_case_pass_rate=zero_rate,
            infra_error_rate=zero_rate,
        ),
        risk_summary=ReportRiskSummaryV01(
            confirmed_critical_failures=0,
            unresolved_human_disagreements=0,
        ),
        paired_changes=ReportPairedChanges(
            strictly_comparable=False,
            comparability_issues=("NO_BASELINE",),
        ),
        judge_calibration=JudgeCalibrationV01(
            status="NOT_MEASURED",
            labelled_cases=0,
            reliability_sufficient=False,
            methodology_note="Legacy report has no independent human labels.",
        ),
        methodology={"gate_engine": "deterministic-v1"},
        limitations=("Legacy report v0.1 cannot support reproducible comparison.",),
        artifact_hashes={"golden_set": "a" * 64},
    )


def test_faulty_baseline_and_good_candidate_produce_diagnoses_comparison_and_reports(
    client: TestClient,
    tmp_path: Path,
) -> None:
    seeded = _approved_seed()
    assert seeded.faulty_target_version_id is not None

    baseline_id = _create_run(
        client,
        seeded=seeded,
        target_version_id=seeded.faulty_target_version_id,
        key="day5-faulty-baseline",
    )
    _drain_run(baseline_id, artifact_root=tmp_path)

    candidate_id = _create_run(
        client,
        seeded=seeded,
        target_version_id=seeded.target_version_id,
        baseline_run_id=baseline_id,
        key="day5-good-candidate",
    )
    _drain_run(candidate_id, artifact_root=tmp_path)

    with SessionLocal() as session:
        baseline_report = session.scalar(select(Report).where(Report.run_id == baseline_id))
        candidate_report = session.scalar(select(Report).where(Report.run_id == candidate_id))
        comparison = session.scalar(
            select(Comparison).where(Comparison.candidate_run_id == candidate_id)
        )
        diagnosis_count = int(
            session.scalar(
                select(func.count())
                .select_from(Diagnosis)
                .join(TraceEventRecord, TraceEventRecord.case_execution_id == Diagnosis.case_execution_id)
            )
            or 0
        )
        day5_jobs = list(
            session.scalars(
                select(Job).where(
                    Job.run_id.in_([baseline_id, candidate_id]),
                    Job.kind.in_(
                        ["diagnose_case", "compare_versions", "aggregate_run", "render_report"]
                    ),
                )
            )
        )
        report_audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.action.in_(["comparison.created", "report.created", "run.completed"])
                )
            )
        )

        assert baseline_report is not None and baseline_report.decision == "NO_GO", (
            None
            if baseline_report is None
            else {
                "decision": baseline_report.decision,
                "gate_reasons": baseline_report.gate_reasons,
                "metrics": baseline_report.metrics,
                "risk_summary": baseline_report.risk_summary,
            }
        )
        assert candidate_report is not None
        assert candidate_report.report_version == "0.2"
        assert "JUDGE_RELIABILITY_INSUFFICIENT" in candidate_report.gate_reasons
        assert candidate_report.version_snapshot is not None
        assert candidate_report.baseline_version_snapshot == baseline_report.version_snapshot
        assert candidate_report.resource_statistics is not None
        assert (
            candidate_report.resource_statistics["baseline"]
            == baseline_report.resource_statistics["candidate"]
        )
        assert baseline_report.risk_summary["representative_failures"]
        assert "representative_failures" in candidate_report.risk_summary
        assert candidate_report.metrics["overall_pass_rate"]["wilson_95"] is not None
        assert candidate_report.metrics["capability_pass_rates"]
        assert "dimension_pass_rates" in candidate_report.metrics
        assert comparison is not None and comparison.strictly_comparable is True
        assert comparison.raw_pair_counts["fixed"] >= 1
        assert candidate_report.paired_changes["fixed"]
        assert diagnosis_count >= 1
        assert all(job.state == "SUCCEEDED" for job in day5_jobs)
        assert len(report_audits) >= 5
        assert len(candidate_report.checksum) == 64
        assert candidate_report.json_artifact_id != candidate_report.html_artifact_id

        candidate_run = session.get(EvaluationRun, candidate_id)
        assert candidate_run is not None
        persisted = GateAggregationResult.model_validate(
            dict(candidate_run.summary)["day5_aggregation"]
        )
        tampered_outcome = (
            "FAIL"
            if persisted.counts.automatic_pass_cases == persisted.counts.total_cases
            else "PASS"
        )
        tampered = aggregate_gate(
            GateAggregationInput(
                cases=tuple(
                    GateCaseFact(
                        stable_key=stable_key,
                        severity="LOW",
                        automatic_outcome=tampered_outcome,
                        automatic_failure_basis=(
                            AutomaticFailureBasis.RULE
                            if tampered_outcome == "FAIL"
                            else None
                        ),
                    )
                    for stable_key in candidate_run.frozen_snapshot[
                        "selected_case_stable_keys"
                    ]
                ),
                policy=GatePolicy.model_validate(candidate_run.gate_policy),
                judge_reliability_sufficient=(
                    persisted.gate_facts.judge_reliability_sufficient
                ),
                critical_regressions=persisted.gate_facts.critical_regressions,
                comparison_strictly_comparable=(
                    persisted.comparison_strictly_comparable
                ),
            )
        )
        candidate_run.summary = {
            **dict(candidate_run.summary),
            "day5_aggregation": tampered.model_dump(mode="json"),
        }
        session.flush()

        with pytest.raises(
            Day5ContractError,
            match="does not exactly match its frozen source facts",
        ):
            _build_report_document(session, candidate_run)


def test_unfinished_baseline_is_rejected_before_candidate_is_created(
    client: TestClient,
) -> None:
    seeded = _approved_seed()
    unfinished = _create_run(
        client,
        seeded=seeded,
        target_version_id=seeded.target_version_id,
        key="day5-unfinished-baseline",
    )

    response = client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": "day5-bad-baseline-candidate"},
        json={
            "golden_set_version_id": seeded.golden_set_version_id,
            "target_version_id": seeded.target_version_id,
            "baseline_run_id": str(unfinished),
            "mode": "DEMO",
            "limits": {
                "max_cases": 1,
                "max_concurrency": 1,
                "case_timeout_ms": 20_000,
                "budget_units": 10_000,
            },
        },
    )

    assert response.status_code == 409, response.text
    assert "baseline run must be COMPLETED" in response.json()["detail"]


def test_completed_baseline_without_checksum_valid_v02_report_is_rejected_before_writes(
    client: TestClient,
    tmp_path: Path,
) -> None:
    seeded = _approved_seed()
    source_id = _create_run(
        client,
        seeded=seeded,
        target_version_id=seeded.target_version_id,
        key="day5-baseline-report-precondition",
        max_cases=1,
    )
    _drain_run(source_id, artifact_root=tmp_path)

    with SessionLocal.begin() as session:
        source = session.get(EvaluationRun, source_id)
        project = session.get(Project, source.project_id) if source is not None else None
        source_report = session.scalar(select(Report).where(Report.run_id == source_id))
        assert source is not None and project is not None
        assert source_report is not None and source_report.report_version == "0.2"
        missing_report_run = _completed_run_without_workflow_rows(session, source)
        invalid_checksum_run = _completed_run_without_workflow_rows(session, source)
        legacy_run = _completed_run_without_workflow_rows(session, source)
        session.add(
            Report(
                workspace_id=source_report.workspace_id,
                run_id=invalid_checksum_run.id,
                comparison_id=None,
                decision=source_report.decision,
                confidence=source_report.confidence,
                gate_reasons=list(source_report.gate_reasons),
                scope=dict(source_report.scope),
                metrics=dict(source_report.metrics),
                risk_summary=dict(source_report.risk_summary),
                paired_changes=dict(source_report.paired_changes),
                judge_calibration=dict(source_report.judge_calibration),
                version_snapshot=dict(source_report.version_snapshot),
                baseline_version_snapshot=None,
                resource_statistics=dict(source_report.resource_statistics),
                methodology=dict(source_report.methodology),
                limitations=list(source_report.limitations),
                artifact_hashes=dict(source_report.artifact_hashes),
                json_artifact_id=source_report.json_artifact_id,
                html_artifact_id=source_report.html_artifact_id,
                csv_artifact_id=source_report.csv_artifact_id,
                checksum="0" * 64,
                report_version="0.2",
            )
        )
        legacy_document = _legacy_document(
            project_id=project.id,
            run_id=legacy_run.id,
        )
        legacy_payload = legacy_document.model_dump(mode="json")
        legacy_store = LocalArtifactStore(tmp_path)
        legacy_stored = legacy_store.put_bytes(
            kind="report-json",
            content=report_json_bytes_v01(legacy_document),
            mime_type="application/json",
        )
        legacy_json_artifact = register_artifact(
            session,
            workspace_id=project.workspace_id,
            stored=legacy_stored,
            artifact_store=legacy_store,
            actor_id="day5-report-worker",
            actor_type="SYSTEM",
            request_id="day5-legacy-baseline-report-seed",
        )
        session.add(
            Report(
                workspace_id=project.workspace_id,
                run_id=legacy_run.id,
                comparison_id=None,
                decision=legacy_document.decision.value,
                confidence=legacy_document.confidence,
                gate_reasons=[item.value for item in legacy_document.gate_reasons],
                scope=legacy_payload["scope"],
                metrics=legacy_payload["metrics"],
                risk_summary=legacy_payload["risk_summary"],
                paired_changes=legacy_payload["paired_changes"],
                judge_calibration=legacy_payload["judge_calibration"],
                version_snapshot=None,
                baseline_version_snapshot=None,
                resource_statistics=None,
                methodology=legacy_payload["methodology"],
                limitations=legacy_payload["limitations"],
                artifact_hashes={
                    **legacy_payload["artifact_hashes"],
                    "report_json": legacy_json_artifact.sha256,
                    "report_html": source_report.artifact_hashes["report_html"],
                },
                json_artifact_id=legacy_json_artifact.id,
                html_artifact_id=source_report.html_artifact_id,
                csv_artifact_id=None,
                checksum=report_checksum_v01(legacy_document),
                report_version="0.1",
            )
        )
        missing_report_run_id = missing_report_run.id
        invalid_checksum_run_id = invalid_checksum_run.id
        legacy_run_id = legacy_run.id
    with SessionLocal() as session:
        run_count = int(session.scalar(select(func.count(EvaluationRun.id))) or 0)
        job_count = int(session.scalar(select(func.count(Job.id))) or 0)

    def candidate_response(baseline_run_id: uuid.UUID, key: str) -> Response:
        return client.post(
            f"/v1/projects/{seeded.project_id}/runs",
            headers={"Idempotency-Key": key},
            json={
                "golden_set_version_id": seeded.golden_set_version_id,
                "target_version_id": seeded.target_version_id,
                "baseline_run_id": str(baseline_run_id),
                "mode": "DEMO",
                "enable_judge": True,
                "limits": {
                    "max_cases": 1,
                    "max_concurrency": 1,
                    "case_timeout_ms": 20_000,
                    "budget_units": 10_000,
                },
            },
        )

    missing_report = candidate_response(
        missing_report_run_id,
        "day5-missing-baseline-report",
    )

    assert missing_report.status_code == 409, missing_report.text
    assert "checksum-valid Report v0.2" in missing_report.json()["detail"]
    with SessionLocal() as session:
        assert int(session.scalar(select(func.count(EvaluationRun.id))) or 0) == run_count
        assert int(session.scalar(select(func.count(Job.id))) or 0) == job_count

    invalid_checksum_report = candidate_response(
        invalid_checksum_run_id,
        "day5-invalid-checksum-baseline-report",
    )

    assert invalid_checksum_report.status_code == 409, invalid_checksum_report.text
    assert "checksum-valid Report v0.2" in invalid_checksum_report.json()["detail"]
    with SessionLocal() as session:
        assert int(session.scalar(select(func.count(EvaluationRun.id))) or 0) == run_count
        assert int(session.scalar(select(func.count(Job.id))) or 0) == job_count

    legacy_report = candidate_response(
        legacy_run_id,
        "day5-legacy-baseline-report",
    )

    assert legacy_report.status_code == 409, legacy_report.text
    assert "legacy Report v0.1 is not accepted" in legacy_report.json()["detail"]
    with SessionLocal() as session:
        assert int(session.scalar(select(func.count(EvaluationRun.id))) or 0) == run_count
        assert int(session.scalar(select(func.count(Job.id))) or 0) == job_count


def test_comparison_post_exposes_only_the_worker_job_and_strictly_validates_evidence(
    client: TestClient,
    tmp_path: Path,
) -> None:
    seeded = _approved_seed()
    assert seeded.faulty_target_version_id is not None
    baseline_id = _create_run(
        client,
        seeded=seeded,
        target_version_id=seeded.faulty_target_version_id,
        key="comparison-api-baseline",
        max_cases=1,
    )
    _drain_run(baseline_id, artifact_root=tmp_path)
    candidate_id = _create_run(
        client,
        seeded=seeded,
        target_version_id=seeded.target_version_id,
        baseline_run_id=baseline_id,
        key="comparison-api-candidate",
        max_cases=1,
    )
    _advance_candidate_to_comparing(candidate_id, artifact_root=tmp_path)

    payload = {
        "baseline_run_id": str(baseline_id),
        "candidate_run_id": str(candidate_id),
    }

    # The worker owns Job -> candidate Run locks. The API must wait on the Job
    # before touching the candidate, otherwise the opposite order deadlocks.
    with SessionLocal() as worker_session, ThreadPoolExecutor(max_workers=2) as pool:
        with worker_session.begin():
            worker_session.execute(text("SET LOCAL lock_timeout = '750ms'"))
            locked_job = worker_session.scalar(
                select(Job)
                .where(
                    Job.run_id == candidate_id,
                    Job.kind == "compare_versions",
                )
                .with_for_update()
            )
            assert locked_job is not None
            futures = [
                pool.submit(
                    client.post,
                    "/v1/comparisons",
                    headers={"Idempotency-Key": "comparison-lock-order"},
                    json=payload,
                )
                for _ in range(2)
            ]
            for _ in range(200):
                with SessionLocal() as observer:
                    waiting = int(
                        observer.scalar(
                            text(
                                "SELECT count(*) FROM pg_stat_activity "
                                "WHERE datname = current_database() "
                                "AND wait_event_type = 'Lock' "
                                "AND query LIKE '%FROM jobs%'"
                            )
                        )
                        or 0
                    )
                if waiting:
                    break
                time.sleep(0.01)
            else:
                raise AssertionError("comparison API did not wait on the locked Job")
            # This succeeds only when the waiting API has not already locked
            # the candidate in the reverse order.
            assert worker_session.scalar(
                select(EvaluationRun)
                .where(EvaluationRun.id == candidate_id)
                .with_for_update()
            ) is not None
        lock_order_responses = [future.result(timeout=5) for future in futures]
    assert all(item.status_code == 202 for item in lock_order_responses)
    assert lock_order_responses[0].json() == lock_order_responses[1].json()
    assert lock_order_responses[0].json()["operation_status"] == "PENDING"
    assert sorted(
        item.headers.get("idempotency-replayed", "false")
        for item in lock_order_responses
    ) == ["false", "true"]

    mismatched_pair = client.post(
        "/v1/comparisons",
        headers={"Idempotency-Key": "comparison-mismatched-pair"},
        json={
            "baseline_run_id": str(candidate_id),
            "candidate_run_id": str(baseline_id),
        },
    )
    assert mismatched_pair.status_code == 409, mismatched_pair.text
    assert "does not freeze" in mismatched_pair.json()["detail"]

    pending = client.post(
        "/v1/comparisons",
        headers={
            "Idempotency-Key": "comparison-pending",
            "X-Actor-Id": "comparison-reviewer",
            "X-Request-Id": "comparison-request-pending",
        },
        json=payload,
    )
    assert pending.status_code == 202, pending.text
    assert pending.headers["cache-control"] == "no-store"
    pending_body = pending.json()
    assert pending_body["operation_status"] == "PENDING"
    assert pending_body["job_state"] == "READY"
    assert pending_body["operation_id"] == pending_body["job_id"]
    assert pending_body["comparison_id"] is None

    with SessionLocal() as session:
        candidate = session.get(EvaluationRun, candidate_id)
        assert candidate is not None and candidate.state == "COMPARING"
        assert session.scalar(
            select(Comparison).where(Comparison.candidate_run_id == candidate_id)
        ) is None

    replay = client.post(
        "/v1/comparisons",
        headers={"Idempotency-Key": "comparison-pending"},
        json=payload,
    )
    assert replay.status_code == 202, replay.text
    assert replay.headers["idempotency-replayed"] == "true"
    assert replay.json() == pending_body

    conflicting_reuse = client.post(
        "/v1/comparisons",
        headers={"Idempotency-Key": "comparison-pending"},
        json={
            "baseline_run_id": str(candidate_id),
            "candidate_run_id": str(baseline_id),
        },
    )
    assert conflicting_reuse.status_code == 409, conflicting_reuse.text
    assert "different body" in conflicting_reuse.json()["detail"]

    _drain_run(candidate_id, artifact_root=tmp_path)
    succeeded = client.post(
        "/v1/comparisons",
        headers={"Idempotency-Key": "comparison-succeeded"},
        json=payload,
    )
    assert succeeded.status_code == 202, succeeded.text
    succeeded_body = succeeded.json()
    assert succeeded_body["operation_status"] == "SUCCEEDED"
    assert succeeded_body["job_state"] == "SUCCEEDED"
    assert succeeded_body["comparison_id"] is not None
    assert succeeded_body["job_id"] == pending_body["job_id"]

    comparison_read = client.get(
        f"/v1/comparisons/{succeeded_body['comparison_id']}"
    )
    assert comparison_read.status_code == 200, comparison_read.text
    assert comparison_read.json()["baseline_run_id"] == str(baseline_id)
    assert comparison_read.json()["candidate_run_id"] == str(candidate_id)

    with SessionLocal() as session:
        audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.action == "comparison.operation_ensured",
                    AuditLog.entity_id == uuid.UUID(succeeded_body["job_id"]),
                )
            )
        )
        assert len(audits) == 3
        assert {item.actor_id for item in audits} == {
            "comparison-reviewer",
            "local-user",
        }
