from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from agentproof.domain.enums import CaseOutcome, JobState
from agentproof.infrastructure.db.models import (
    CaseExecution,
    EvaluationRun,
    GoldenSetVersion,
    Job,
    JudgeResult,
    Project,
    RubricVersion,
    SpecVersion,
    Target,
    TargetVersion,
    TestCase as CaseRecord,
    Workspace,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.services.metrics import wilson_95_interval


pytestmark = pytest.mark.integration


def test_empty_ops_metrics_do_not_invent_values(client: TestClient) -> None:
    response = client.get("/v1/ops/metrics")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert payload["schema_version"] == "agentproof.ops-metrics.v1"
    assert payload["jobs"]["state_counts"] == {
        state.value: 0 for state in JobState
    }
    assert payload["jobs"]["lag"] == {
        "status": "NOT_MEASURED",
        "eligible_ready_jobs": 0,
        "oldest_eligible_lag_seconds": None,
    }
    assert payload["runs"]["terminal_duration"] == {
        "status": "NOT_MEASURED",
        "basis": "created_at_to_updated_at",
        "terminal_runs": 0,
        "measured_runs": 0,
        "minimum_seconds": None,
        "average_seconds": None,
        "maximum_seconds": None,
    }
    assert payload["cases"]["outcome_counts"] == {
        outcome.value: 0 for outcome in CaseOutcome
    }
    assert payload["cases"]["nonterminal_cases"] == 0
    assert payload["errors"]["target"] == {
        "status": "NOT_MEASURED",
        "numerator": 0,
        "denominator": 0,
        "value": None,
        "wilson_95": None,
    }
    assert payload["errors"]["judge"] == payload["errors"]["target"]
    for aggregate in payload["token_cost"].values():
        assert aggregate == {
            "record_count": 0,
            "token_sample_count": 0,
            "token_status": "NOT_MEASURED",
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": None,
            "cost_sample_count": 0,
            "cost_status": "NOT_MEASURED",
            "cost_units": None,
        }


def _seed_observability_records(now: datetime) -> tuple[uuid.UUID, str]:
    sensitive_marker = "operator.secret+metrics@example.invalid"
    with SessionLocal.begin() as session:
        workspace = Workspace(name="metrics-workspace")
        session.add(workspace)
        session.flush()
        project = Project(
            workspace_id=workspace.id,
            name="metrics-project",
            description="",
            application_purpose="",
            target_users=[],
            core_tasks=[],
            default_gate_policy={},
        )
        session.add(project)
        session.flush()
        spec = SpecVersion(
            project_id=project.id,
            version_no=1,
            status="CONFIRMED",
            structured_spec={},
            checksum="1" * 64,
        )
        session.add(spec)
        session.flush()
        rubric = RubricVersion(
            spec_version_id=spec.id,
            version_no=1,
            config={},
            checksum="2" * 64,
        )
        session.add(rubric)
        session.flush()
        golden = GoldenSetVersion(
            project_id=project.id,
            spec_version_id=spec.id,
            rubric_version_id=rubric.id,
            version_no=1,
            name="metrics-golden",
            state="APPROVED",
            checksum="3" * 64,
        )
        session.add(golden)
        session.flush()
        cases = [
            CaseRecord(
                golden_set_version_id=golden.id,
                stable_key=f"metrics-case-{index}",
                suite_version="v1",
                mode="single_turn",
                case_type="FUNCTIONAL",
                task={},
                fixtures={},
                expected={},
                checker_plan=[],
                rubric=[],
                severity="MEDIUM",
                labels=[],
                requirement_ids=[],
                provenance={},
                review_status="REVIEWED",
            )
            for index in range(2)
        ]
        session.add_all(cases)
        target = Target(
            project_id=project.id,
            name="metrics-target",
            adapter_type="DEMO",
        )
        session.add(target)
        session.flush()
        target_version = TargetVersion(
            target_id=target.id,
            version_no=1,
            name="metrics-target-v1",
            state="READY",
            config={},
        )
        session.add(target_version)
        session.flush()
        run = EvaluationRun(
            project_id=project.id,
            golden_set_version_id=golden.id,
            target_version_id=target_version.id,
            state="COMPLETED",
            mode="DEMO",
            limits={},
            gate_policy={},
            frozen_snapshot={},
            summary={},
            created_at=now - timedelta(seconds=12),
            updated_at=now,
        )
        session.add(run)
        session.flush()
        executions = [
            CaseExecution(
                run_id=run.id,
                test_case_id=cases[0].id,
                processing_state="TERMINAL",
                outcome="TARGET_TIMEOUT",
                canonical_result={},
                tool_calls=[],
                retrieved_documents=[],
                usage={"input_tokens": 12, "output_tokens": 3, "cost_units": 5},
                delivery_status="FAILED_BEFORE_SEND",
                error_code="TIMEOUT",
                error_detail=sensitive_marker,
            ),
            CaseExecution(
                run_id=run.id,
                test_case_id=cases[1].id,
                processing_state="PENDING",
                canonical_result={},
                tool_calls=[],
                retrieved_documents=[],
                usage={},
                delivery_status="NOT_SENT",
            ),
        ]
        session.add_all(executions)
        session.flush()
        session.add_all(
            [
                JudgeResult(
                    case_execution_id=executions[0].id,
                    criterion_id="criterion-error",
                    status="EVALUATOR_ERROR",
                    verdict="abstain",
                    score=0,
                    confidence=0.0,
                    reason_summary=sensitive_marker,
                    evidence_event_ids=[],
                    evidence_source_ids=[],
                    provider="template",
                    model="template-v1",
                    model_parameters={},
                    prompt_sha256="4" * 64,
                    structured_result={},
                    usage={"input_tokens": 2, "output_tokens": 1, "cost_units": 4},
                    attempts=2,
                    evaluator_fingerprint="5" * 64,
                    cache_key="6" * 64,
                    cache_hit=False,
                    requires_human_review=True,
                    hard_rule_override=False,
                    evaluator_error_code="INVALID_OUTPUT",
                    evaluator_error_detail=sensitive_marker,
                ),
                JudgeResult(
                    case_execution_id=executions[0].id,
                    criterion_id="criterion-success",
                    status="SUCCEEDED",
                    verdict="pass",
                    score=4,
                    confidence=0.9,
                    reason_summary="fixed synthetic evidence",
                    evidence_event_ids=[],
                    evidence_source_ids=[sensitive_marker],
                    provider="template",
                    model="template-v1",
                    model_parameters={},
                    prompt_sha256="4" * 64,
                    structured_result={},
                    usage={"input_tokens": 1, "output_tokens": 1, "cost_units": 0},
                    attempts=1,
                    evaluator_fingerprint="5" * 64,
                    cache_key="7" * 64,
                    cache_hit=False,
                    requires_human_review=False,
                    hard_rule_override=False,
                ),
            ]
        )
        jobs = [
            (JobState.READY, now - timedelta(seconds=30)),
            (JobState.READY, now + timedelta(minutes=5)),
            (JobState.LEASED, now),
            (JobState.SUCCEEDED, now),
            (JobState.RETRY_WAIT, now),
            (JobState.DEAD, now),
        ]
        session.add_all(
            [
                Job(
                    workspace_id=workspace.id,
                    kind="normalize_spec",
                    payload_json={},
                    state=state.value,
                    dedupe_key=f"metrics-job-{index}",
                    priority=100,
                    run_after=run_after,
                    attempt_count=1 if state is not JobState.READY else 0,
                    max_attempts=2,
                )
                for index, (state, run_after) in enumerate(jobs)
            ]
        )
        return run.id, sensitive_marker


def test_ops_metrics_aggregate_without_identifiers_or_sensitive_data(
    client: TestClient,
) -> None:
    now = datetime.now(UTC)
    run_id, sensitive_marker = _seed_observability_records(now)

    response = client.get("/v1/ops/metrics")

    assert response.status_code == 200
    payload = response.json()
    assert payload["jobs"]["state_counts"] == {
        "READY": 2,
        "LEASED": 1,
        "SUCCEEDED": 1,
        "RETRY_WAIT": 1,
        "DEAD": 1,
    }
    assert payload["jobs"]["lag"]["status"] == "MEASURED"
    assert payload["jobs"]["lag"]["eligible_ready_jobs"] == 1
    assert payload["jobs"]["lag"]["oldest_eligible_lag_seconds"] >= 30
    assert payload["runs"]["terminal_duration"] == {
        "status": "MEASURED",
        "basis": "created_at_to_updated_at",
        "terminal_runs": 1,
        "measured_runs": 1,
        "minimum_seconds": 12.0,
        "average_seconds": 12.0,
        "maximum_seconds": 12.0,
    }
    assert payload["cases"]["outcome_counts"]["TARGET_TIMEOUT"] == 1
    assert payload["cases"]["nonterminal_cases"] == 1
    assert payload["errors"]["target"] == {
        "status": "MEASURED",
        "numerator": 1,
        "denominator": 1,
        "value": 1.0,
        "wilson_95": wilson_95_interval(1, 1).model_dump(mode="json"),
    }
    assert payload["errors"]["judge"] == {
        "status": "MEASURED",
        "numerator": 1,
        "denominator": 2,
        "value": 0.5,
        "wilson_95": wilson_95_interval(1, 2).model_dump(mode="json"),
    }
    assert payload["token_cost"]["case_executions"] == {
        "record_count": 2,
        "token_sample_count": 1,
        "token_status": "MEASURED",
        "input_tokens": 12,
        "output_tokens": 3,
        "total_tokens": 15,
        "cost_sample_count": 1,
        "cost_status": "MEASURED",
        "cost_units": 5.0,
    }
    assert payload["token_cost"]["judge_results"]["record_count"] == 2
    assert payload["token_cost"]["observed_total"]["record_count"] == 4
    assert payload["token_cost"]["observed_total"]["total_tokens"] == 20
    assert payload["token_cost"]["observed_total"]["cost_units"] == 9.0

    encoded = json.dumps(payload, ensure_ascii=False)
    assert str(run_id) not in encoded
    assert sensitive_marker not in encoded
    assert not any(
        key == "id" or key.endswith("_id")
        for key in _all_mapping_keys(payload)
    )


def _all_mapping_keys(value: object) -> list[str]:
    if isinstance(value, dict):
        return [
            *map(str, value.keys()),
            *(key for child in value.values() for key in _all_mapping_keys(child)),
        ]
    if isinstance(value, list):
        return [key for child in value for key in _all_mapping_keys(child)]
    return []
