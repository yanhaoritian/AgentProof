from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from agentproof.adapters.judges import build_judge_runtime
from agentproof.application.approve_golden_set import approve_golden_set
from agentproof.application.day4_processors import process_one_evaluation_job
from agentproof.application.day5_processors import process_one_day5_job
from agentproof.application.runner_processor import process_one_runner_job
from agentproof.config import Settings, get_settings
from agentproof.domain.enums import TestCaseReviewState as ReviewState
from agentproof.domain.state_machines import transition_case_review
from agentproof.infrastructure.db.models import (
    AuditLog,
    Comparison,
    Diagnosis,
    EvaluationRun,
    GoldenSetVersion,
    Job,
    Report,
    TestCase as CaseModel,
    TraceEventRecord,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.seed_demo import seed_demo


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
) -> uuid.UUID:
    payload: dict[str, object] = {
        "golden_set_version_id": seeded.golden_set_version_id,
        "target_version_id": target_version_id,
        "mode": "DEMO",
        "enable_judge": True,
        "limits": {
            "max_cases": 10,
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
        assert "JUDGE_RELIABILITY_INSUFFICIENT" in candidate_report.gate_reasons
        assert comparison is not None and comparison.strictly_comparable is True
        assert comparison.raw_pair_counts["fixed"] >= 1
        assert candidate_report.paired_changes["fixed"]
        assert diagnosis_count >= 1
        assert all(job.state == "SUCCEEDED" for job in day5_jobs)
        assert len(report_audits) >= 5
        assert len(candidate_report.checksum) == 64
        assert candidate_report.json_artifact_id != candidate_report.html_artifact_id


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
