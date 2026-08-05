from __future__ import annotations

import uuid
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from agentproof.api.routes import reports as report_routes
from agentproof.api.schemas.reports import (
    ComparisonEnsure,
    ComparisonOperationResponse,
)
from agentproof.application.comparison_workflow import (
    ComparisonWorkflowError,
    _validate_baseline_report,
    _validate_compare_job,
    _validate_comparison,
)
from agentproof.application.day5_processors import (
    COMPARE_JOB_KIND,
    COMPARE_STAGE_VERSION,
    compare_job_dedupe_key,
)
from agentproof.application.report_access import ReportContractError


BASELINE_ID = uuid.UUID("10000000-0000-0000-0000-000000000001")
CANDIDATE_ID = uuid.UUID("20000000-0000-0000-0000-000000000002")
PROJECT_ID = uuid.UUID("30000000-0000-0000-0000-000000000003")
WORKSPACE_ID = uuid.UUID("40000000-0000-0000-0000-000000000004")


def _runs() -> tuple[SimpleNamespace, SimpleNamespace]:
    baseline = SimpleNamespace(id=BASELINE_ID, project_id=PROJECT_ID)
    candidate = SimpleNamespace(
        id=CANDIDATE_ID,
        project_id=PROJECT_ID,
        baseline_run_id=BASELINE_ID,
    )
    return baseline, candidate


def _job() -> SimpleNamespace:
    return SimpleNamespace(
        workspace_id=WORKSPACE_ID,
        run_id=CANDIDATE_ID,
        kind=COMPARE_JOB_KIND,
        dedupe_key=compare_job_dedupe_key(
            candidate_run_id=CANDIDATE_ID,
            baseline_run_id=BASELINE_ID,
        ),
        payload_json={
            "operation": COMPARE_JOB_KIND,
            "run_id": str(CANDIDATE_ID),
            "stage_version": COMPARE_STAGE_VERSION,
            "baseline_run_id": str(BASELINE_ID),
        },
    )


def test_comparison_request_is_closed_and_requires_distinct_runs() -> None:
    valid = ComparisonEnsure(
        baseline_run_id=BASELINE_ID,
        candidate_run_id=CANDIDATE_ID,
    )
    assert valid.baseline_run_id == BASELINE_ID

    with pytest.raises(ValidationError, match="must be distinct"):
        ComparisonEnsure(
            baseline_run_id=BASELINE_ID,
            candidate_run_id=BASELINE_ID,
        )
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ComparisonEnsure.model_validate(
            {
                "baseline_run_id": str(BASELINE_ID),
                "candidate_run_id": str(CANDIDATE_ID),
                "synchronous": True,
            }
        )


def test_operation_response_cannot_claim_success_without_comparison() -> None:
    job_id = uuid.uuid4()
    with pytest.raises(ValidationError, match="requires its Comparison"):
        ComparisonOperationResponse(
            operation_id=job_id,
            operation_status="SUCCEEDED",
            job_id=job_id,
            job_state="SUCCEEDED",
            comparison_id=None,
            baseline_run_id=BASELINE_ID,
            candidate_run_id=CANDIDATE_ID,
        )


def test_comparison_post_maps_integrity_conflicts_without_report_share_wording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StubSession:
        @staticmethod
        def begin() -> object:
            return nullcontext()

    def raise_integrity_error(*_args: object, **_kwargs: object) -> object:
        raise IntegrityError(
            "INSERT INTO idempotency_records ...",
            {},
            RuntimeError("synthetic duplicate key"),
        )

    monkeypatch.setattr(
        report_routes,
        "ensure_comparison_operation",
        raise_integrity_error,
    )

    with pytest.raises(HTTPException) as captured:
        report_routes.post_comparison(
            ComparisonEnsure(
                baseline_run_id=BASELINE_ID,
                candidate_run_id=CANDIDATE_ID,
            ),
            Response(),
            idempotency_key="synthetic-comparison-conflict",
            session=StubSession(),  # type: ignore[arg-type]
        )

    assert captured.value.status_code == 409
    assert captured.value.detail == "comparison operation conflicts with current data"
    assert "report share" not in str(captured.value.detail)
    assert captured.value.headers == {
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }


def test_compare_job_contract_rejects_any_payload_or_dedupe_drift() -> None:
    baseline, candidate = _runs()
    job = _job()
    _validate_compare_job(
        job,
        workspace_id=WORKSPACE_ID,
        baseline=baseline,
        candidate=candidate,
    )

    job.payload_json = {**job.payload_json, "unexpected": True}
    with pytest.raises(ComparisonWorkflowError, match="does not match"):
        _validate_compare_job(
            job,
            workspace_id=WORKSPACE_ID,
            baseline=baseline,
            candidate=candidate,
        )

    job = _job()
    job.dedupe_key = "0" * 64
    with pytest.raises(ComparisonWorkflowError, match="does not match"):
        _validate_compare_job(
            job,
            workspace_id=WORKSPACE_ID,
            baseline=baseline,
            candidate=candidate,
        )


def test_baseline_requires_a_checksum_valid_v02_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def reject_report(*_args: object, **_kwargs: object) -> object:
        raise ReportContractError("synthetic checksum mismatch")

    monkeypatch.setattr(
        "agentproof.application.comparison_workflow.load_report_document_by_run",
        reject_report,
    )
    baseline, _candidate = _runs()
    project = SimpleNamespace(id=PROJECT_ID, workspace_id=WORKSPACE_ID)

    with pytest.raises(ComparisonWorkflowError, match="checksum-valid Report v0.2"):
        _validate_baseline_report(
            SimpleNamespace(),
            baseline=baseline,
            project=project,
        )


def test_existing_comparison_must_equal_recomputed_frozen_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline, candidate = _runs()
    expected = {
        "comparison_version": "stable-key-v1",
        "strictly_comparable": True,
        "baseline_frozen_hashes": {"run_snapshot_hash": "a" * 64},
        "candidate_frozen_hashes": {"run_snapshot_hash": "b" * 64},
        "comparability_reasons": [],
        "paired_case_count": 1,
        "baseline_only_case_count": 0,
        "candidate_only_case_count": 0,
        "raw_pair_counts": {"intersection": 1},
        "categories": {"pass_to_pass": []},
        "statistics": {"baseline": {}, "candidate": {}},
    }
    monkeypatch.setattr(
        "agentproof.application.comparison_workflow.build_comparison_contract",
        lambda *_args, **_kwargs: expected,
    )
    comparison = SimpleNamespace(
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        baseline_run_id=BASELINE_ID,
        candidate_run_id=CANDIDATE_ID,
        **expected,
    )
    _validate_comparison(
        SimpleNamespace(),
        comparison,
        workspace_id=WORKSPACE_ID,
        baseline=baseline,
        candidate=candidate,
    )

    comparison.statistics = {"baseline": {"sample_count": 999}, "candidate": {}}
    with pytest.raises(ComparisonWorkflowError, match="recomputed frozen evidence"):
        _validate_comparison(
            SimpleNamespace(),
            comparison,
            workspace_id=WORKSPACE_ID,
            baseline=baseline,
            candidate=candidate,
        )
