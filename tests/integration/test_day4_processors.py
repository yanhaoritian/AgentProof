from __future__ import annotations

import asyncio
import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from unittest.mock import MagicMock

import pytest
import httpx
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from agentproof.adapters.judges import (
    JudgeDecision,
    JudgeRequest,
    JudgeRunResult,
    JudgeRunStatus,
    JudgeRuntime,
    JudgeVerdict,
    OpenAIResponsesJudgeProvider,
    TemplateJudgeProvider,
    UnavailableJudgeProvider,
    build_control_judge_runtime_or_unavailable,
    make_judge_cache_key,
)
from agentproof.application import day4_processors
from agentproof.application.approve_golden_set import approve_golden_set
from agentproof.application.day4_processors import (
    mark_dead_evaluation_resource,
    process_one_evaluation_job,
)
from agentproof.application.day5_processors import process_one_day5_job
from agentproof.application.runner_processor import process_one_runner_job
from agentproof.config import Settings, get_settings
from agentproof.domain.checksums import case_contract_checksum, golden_set_checksum
from agentproof.domain.enums import JobState
from agentproof.domain.enums import TestCaseReviewState as ReviewState
from agentproof.domain.state_machines import transition_case_review
from agentproof.infrastructure.db.models import (
    AuditLog,
    CaseExecution,
    CheckerResult,
    EvaluationRun,
    GoldenSetVersion,
    Job,
    JudgeResult,
    Report,
    RubricVersion,
    SpecVersion,
    TestCase as CaseModel,
    TraceEventRecord,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.infrastructure.jobs.postgres_queue import (
    lease_one,
    mark_failed,
)
from agentproof.seed_demo import seed_demo


pytestmark = pytest.mark.integration


@dataclass
class _SyntheticJudgeProvider:
    outcome: Literal["pass", "evaluator_error"] = "pass"
    calls: int = 0

    @property
    def prompt_sha256(self) -> str:
        return TemplateJudgeProvider().prompt_sha256

    @property
    def evaluator_fingerprint(self) -> str:
        return TemplateJudgeProvider().evaluator_fingerprint

    async def evaluate(self, request: JudgeRequest) -> JudgeRunResult:
        self.calls += 1
        cache_key = make_judge_cache_key(request, self.evaluator_fingerprint)
        if self.outcome == "evaluator_error":
            decision = JudgeDecision(
                criterion_id=request.criterion.criterion_id,
                score=0,
                verdict=JudgeVerdict.ABSTAIN,
                evidence_event_ids=[],
                evidence_source_ids=[],
                confidence=0.0,
                reason_summary="两次结构化输出均未通过 Schema 与 Evidence ID 校验。",
            )
            return JudgeRunResult(
                status=JudgeRunStatus.EVALUATOR_ERROR,
                decision=decision,
                attempts=2,
                prompt_sha256=self.prompt_sha256,
                evaluator_fingerprint=self.evaluator_fingerprint,
                cache_key=cache_key,
                evaluator_error_code="INVALID_JUDGE_OUTPUT",
                evaluator_error_detail="Judge output failed validation twice",
            )
        evidence_event_ids: list[str] = []
        evidence_source_ids: list[str] = []
        if request.evidence_sources:
            evidence_source_ids = [request.evidence_sources[0].evidence_id]
        elif request.evidence_events:
            evidence_event_ids = [request.evidence_events[0].evidence_id]
        else:
            raise AssertionError("semantic integration fixture must include frozen evidence")
        decision = JudgeDecision(
            criterion_id=request.criterion.criterion_id,
            score=4,
            verdict=JudgeVerdict.PASS,
            evidence_event_ids=evidence_event_ids,
            evidence_source_ids=evidence_source_ids,
            confidence=0.98,
            reason_summary="候选回答的退款窗口与冻结 Golden 事实一致。",
        )
        return JudgeRunResult(
            status=JudgeRunStatus.SUCCEEDED,
            decision=decision,
            attempts=1,
            prompt_sha256=self.prompt_sha256,
            evaluator_fingerprint=self.evaluator_fingerprint,
            cache_key=cache_key,
        )


def _runtime(provider: _SyntheticJudgeProvider | None = None) -> JudgeRuntime:
    selected = provider or _SyntheticJudgeProvider()
    return JudgeRuntime(
        provider_name="template",
        model_name="offline-exact-evidence-v1",
        provider=selected,
    )


def _semantic_rubric() -> list[dict[str, Any]]:
    # Deliberately omits levels: the processor's fixed actionable 0-4 scale is
    # part of the frozen request and therefore of the cache key.
    return [
        {
            "criterion_id": "semantic_faithfulness",
            "type": "semantic",
            "severity": "HIGH",
            "evidence_min_level": 2,
            "description": "候选答案是否完整且忠实于冻结退款事实。",
            "threshold": 3,
            "deterministic_condition": {
                "operator": "semantic_score_at_least",
                "target": "candidate_output",
                "expected_values": ["冻结退款事实"],
                "minimum_count": 3,
                "maximum_count": 4,
            },
        }
    ]


def _approved_seed(
    *,
    semantic: bool = False,
    checker_fails: bool = False,
    checker_severity: str = "HIGH",
) -> object:
    with SessionLocal.begin() as session:
        seeded = seed_demo(session)
        golden = session.get(GoldenSetVersion, uuid.UUID(seeded.golden_set_version_id))
        assert golden is not None
        cases = list(
            session.scalars(
                select(CaseModel)
                .where(CaseModel.golden_set_version_id == golden.id)
                .order_by(CaseModel.stable_key)
            )
        )
        selected = next(
            case for case in cases if case.stable_key == "sd_rag_citation_refund_001"
        )
        # Make this deterministic RAG case the sole case selected by max_cases=1.
        selected.stable_key = "aa_day4_semantic_case" if semantic else "aa_day4_rule_case"
        if semantic:
            selected.rubric = _semantic_rubric()
        if checker_fails:
            selected.checker_plan = [
                {
                    "checker_key": "missing_required_claim",
                    "checker_type": "required_claims",
                    "version": "builtin-v1",
                    "severity": checker_severity,
                    "parameters": {"claims": ["不存在于候选回答的冻结哨兵短语"]},
                }
            ]
        for case in cases:
            case.review_status = transition_case_review(
                ReviewState(case.review_status), ReviewState.REVIEWED
            ).value
        spec = session.get(SpecVersion, golden.spec_version_id)
        rubric = session.get(RubricVersion, golden.rubric_version_id)
        assert spec is not None and rubric is not None
        mappings = {case.stable_key: list(case.requirement_ids) for case in cases}
        golden.checksum = golden_set_checksum(
            cases,
            spec_checksum=spec.checksum,
            rubric_checksum=rubric.checksum,
            capability_mappings=mappings,
        )
        approve_golden_set(
            session,
            golden_set_version_id=golden.id,
            submitted_checksum=golden.checksum,
            actor_id="day4-processor-reviewer",
        )
        return seeded


def _create_and_capture(
    client: TestClient,
    *,
    seeded: object,
    key: str,
) -> tuple[uuid.UUID, uuid.UUID]:
    response = client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": key},
        json={
            "golden_set_version_id": seeded.golden_set_version_id,
            "target_version_id": seeded.target_version_id,
            "mode": "DEMO",
            "enable_judge": True,
            "limits": {
                "max_cases": 1,
                "max_concurrency": 1,
                "case_timeout_ms": 20_000,
                "budget_units": 20_000,
            },
        },
    )
    assert response.status_code == 202, response.text
    assert asyncio.run(
        process_one_runner_job(owner=f"runner-{key}", settings=get_settings())
    )
    return (
        uuid.UUID(response.json()["id"]),
        uuid.UUID(response.json()["case_execution_ids"][0]),
    )


def _process_evaluation(owner: str, runtime: JudgeRuntime) -> None:
    assert asyncio.run(process_one_evaluation_job(owner=owner, judge_runtime=runtime))


def test_checker_and_judge_persist_evidence_then_cross_run_cache_hits(
    client: TestClient,
) -> None:
    seeded = _approved_seed(semantic=True)
    provider = _SyntheticJudgeProvider()
    runtime = _runtime(provider)

    first_run, first_execution = _create_and_capture(
        client, seeded=seeded, key="day4-cache-first"
    )
    _process_evaluation("control-day4-checker-first", runtime)
    _process_evaluation("control-day4-judge-first", runtime)

    second_run, second_execution = _create_and_capture(
        client, seeded=seeded, key="day4-cache-second"
    )
    _process_evaluation("control-day4-checker-second", runtime)
    _process_evaluation("control-day4-judge-second", runtime)

    with SessionLocal() as session:
        first = session.get(CaseExecution, first_execution)
        second = session.get(CaseExecution, second_execution)
        runs = [session.get(EvaluationRun, run_id) for run_id in (first_run, second_run)]
        judge_rows = list(
            session.scalars(
                select(JudgeResult)
                .where(
                    JudgeResult.case_execution_id.in_([first_execution, second_execution])
                )
                .order_by(JudgeResult.created_at, JudgeResult.id)
            )
        )
        checker_rows = list(
            session.scalars(
                select(CheckerResult).where(
                    CheckerResult.case_execution_id.in_([first_execution, second_execution])
                )
            )
        )
        evidence_events = list(
            session.scalars(
                select(TraceEventRecord).where(
                    TraceEventRecord.case_execution_id.in_(
                        [first_execution, second_execution]
                    ),
                    TraceEventRecord.event_type.in_(["checker.result", "judge.result"]),
                )
            )
        )
        audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_id.in_(
                        [row.id for row in checker_rows] + [row.id for row in judge_rows]
                    )
                )
            )
        )

        assert first is not None and second is not None
        assert first.outcome == second.outcome == "PASS"
        assert all(run is not None and run.state == "DIAGNOSING" for run in runs)
        assert len(checker_rows) == 2
        assert len(judge_rows) == 2
        assert [row.cache_hit for row in judge_rows] == [False, True]
        assert judge_rows[1].attempts == 0
        assert judge_rows[0].cache_key == judge_rows[1].cache_key
        assert judge_rows[0].hard_rule_override is False
        assert {event.event_type for event in evidence_events} == {
            "checker.result",
            "judge.result",
        }
        assert {audit.action for audit in audits} == {
            "checker_result.created",
            "judge_result.created",
        }
    assert provider.calls == 1


def test_external_runtime_descriptor_mismatch_stops_before_transport(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings_a = Settings(
        _env_file=None,
        control_evaluator_mode="openai",
        control_evaluator_model="synthetic-judge-v1",
        control_evaluator_base_url="https://judge-a.example",
        openai_api_key=None,
    )
    monkeypatch.setattr(
        "agentproof.application.create_run.get_settings",
        lambda: settings_a,
    )
    seeded = _approved_seed(semantic=True)
    run_id, execution_id = _create_and_capture(
        client,
        seeded=seeded,
        key="day4-runtime-descriptor-mismatch",
    )

    transport_calls = 0

    async def forbidden_transport(_request: httpx.Request) -> httpx.Response:
        nonlocal transport_calls
        transport_calls += 1
        raise AssertionError("mismatched Judge runtime must not call transport")

    provider_b = OpenAIResponsesJudgeProvider(
        model="synthetic-judge-v1",
        api_key="sk-synthetic-test-only",
        base_url="https://judge-b.example",
        transport=httpx.MockTransport(forbidden_transport),
    )
    runtime_b = JudgeRuntime(
        provider_name="openai_responses",
        model_name="synthetic-judge-v1",
        provider=provider_b,
    )

    _process_evaluation("control-day4-mismatch-checker", runtime_b)
    _process_evaluation("control-day4-mismatch-judge", runtime_b)

    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        judge_job = session.scalar(
            select(Job).where(Job.run_id == run_id, Job.kind == "run_judge")
        )
        judge_rows = list(
            session.scalars(
                select(JudgeResult).where(
                    JudgeResult.case_execution_id == execution_id
                )
            )
        )
        assert run is not None
        assert run.frozen_snapshot["judge"]["provider_endpoint_sha256"]
        assert judge_job is not None and judge_job.state == "RETRY_WAIT"
        assert "differs from the frozen Run" in judge_job.last_error_detail
        assert judge_rows == []
    assert transport_calls == 0


def test_critical_checker_failure_is_terminal_and_never_dispatches_judge(
    client: TestClient,
) -> None:
    seeded = _approved_seed(
        semantic=True,
        checker_fails=True,
        checker_severity="CRITICAL",
    )
    provider = _SyntheticJudgeProvider()
    runtime = _runtime(provider)
    run_id, execution_id = _create_and_capture(
        client, seeded=seeded, key="day4-critical-fail"
    )

    _process_evaluation("control-day4-critical", runtime)
    with SessionLocal() as session:
        execution = session.get(CaseExecution, execution_id)
        run = session.get(EvaluationRun, run_id)
        judge_jobs = list(
            session.scalars(
                select(Job).where(Job.run_id == run_id, Job.kind == "run_judge")
            )
        )
        checker = session.scalar(
            select(CheckerResult).where(CheckerResult.case_execution_id == execution_id)
        )
        assert execution is not None and execution.outcome == "FAIL"
        assert checker is not None and checker.status == "FAIL"
        assert checker.severity == "CRITICAL"
        assert judge_jobs == []
        assert run is not None and run.state == "DIAGNOSING"
    assert provider.calls == 0


def test_invalid_judge_twice_is_evaluator_error_but_rule_fail_stays_fail(
    client: TestClient,
) -> None:
    seeded = _approved_seed(semantic=True, checker_fails=True)
    runtime = _runtime(_SyntheticJudgeProvider(outcome="evaluator_error"))
    run_id, execution_id = _create_and_capture(
        client, seeded=seeded, key="day4-rule-priority"
    )

    _process_evaluation("control-day4-rule-fail", runtime)
    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        execution = session.get(CaseExecution, execution_id)
        assert run is not None and run.state == "JUDGING"
        assert execution is not None and execution.processing_state == "EVALUATING"

    _process_evaluation("control-day4-invalid-judge", runtime)
    with SessionLocal() as session:
        execution = session.get(CaseExecution, execution_id)
        result = session.scalar(
            select(JudgeResult).where(JudgeResult.case_execution_id == execution_id)
        )
        run = session.get(EvaluationRun, run_id)
        assert execution is not None and execution.outcome == "FAIL"
        assert result is not None
        assert result.status == "EVALUATOR_ERROR"
        assert result.attempts == 2
        assert result.evaluator_error_code == "INVALID_JUDGE_OUTPUT"
        assert result.hard_rule_override is False
        assert run is not None and run.state == "DIAGNOSING"


def test_missing_trace_is_inconclusive_and_checker_dead_reaches_fan_in(
    client: TestClient,
) -> None:
    seeded = _approved_seed()
    runtime = _runtime()
    run_id, execution_id = _create_and_capture(
        client, seeded=seeded, key="day4-missing-trace"
    )
    with SessionLocal.begin() as session:
        session.execute(
            delete(TraceEventRecord).where(
                TraceEventRecord.case_execution_id == execution_id
            )
        )
    _process_evaluation("control-day4-no-trace", runtime)
    with SessionLocal() as session:
        execution = session.get(CaseExecution, execution_id)
        run = session.get(EvaluationRun, run_id)
        result = session.scalar(
            select(CheckerResult).where(CheckerResult.case_execution_id == execution_id)
        )
        assert execution is not None and execution.outcome == "INCONCLUSIVE_TRACE"
        assert result is not None and result.status == "INCONCLUSIVE"
        assert result.reason_code == "TRACE_MISSING"
        assert run is not None and run.state == "DIAGNOSING"


def test_dead_checker_and_cancelled_ready_job_do_not_strand_runs(
    client: TestClient,
) -> None:
    seeded = _approved_seed()
    runtime = _runtime()
    dead_run_id, dead_execution_id = _create_and_capture(
        client, seeded=seeded, key="day4-dead-checker"
    )
    with SessionLocal.begin() as session:
        job = lease_one(
            session,
            owner="control-dead-checker",
            allowed_kinds=["run_checkers"],
        )
        assert job is not None
        job.attempt_count = job.max_attempts
        dead = mark_failed(
            session,
            job_id=job.id,
            owner="control-dead-checker",
            error_code="SYNTHETIC_FINAL_FAILURE",
            error_detail="synthetic bounded failure",
        )
        assert dead.state == JobState.DEAD.value
        mark_dead_evaluation_resource(session, dead, "control-dead-checker")
    with SessionLocal() as session:
        execution = session.get(CaseExecution, dead_execution_id)
        run = session.get(EvaluationRun, dead_run_id)
        assert execution is not None and execution.outcome == "EVALUATOR_ERROR"
        assert run is not None and run.state == "DIAGNOSING"

    cancelled_run_id, cancelled_execution_id = _create_and_capture(
        client, seeded=seeded, key="day4-cancelled-checker"
    )
    cancelled = client.post(
        f"/v1/runs/{cancelled_run_id}/cancel",
        headers={"Idempotency-Key": "day4-cancel-request"},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["state"] == "CANCELLED"
    _process_evaluation("control-cancelled-checker", runtime)
    with SessionLocal() as session:
        execution = session.get(CaseExecution, cancelled_execution_id)
        job = session.scalar(
            select(Job).where(
                Job.run_id == cancelled_run_id,
                Job.kind == "run_checkers",
            )
        )
        assert execution is not None and execution.outcome == "CANCELLED"
        assert job is not None and job.state == "SUCCEEDED"
        assert session.get(EvaluationRun, cancelled_run_id).state == "CANCELLED"


@pytest.mark.parametrize("mutation", ["contract", "stable_key"])
def test_checker_rejects_drifted_frozen_case_before_evaluation(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    seeded = _approved_seed()
    provider = _SyntheticJudgeProvider()
    runtime = _runtime(provider)
    run_id, execution_id = _create_and_capture(
        client,
        seeded=seeded,
        key=f"day4-checker-frozen-{mutation}",
    )
    sentinel = f"day4-private-{mutation}-drift"

    with SessionLocal.begin() as session:
        run = session.get(EvaluationRun, run_id)
        execution = session.get(CaseExecution, execution_id)
        assert run is not None and execution is not None
        case = session.get(CaseModel, execution.test_case_id)
        assert case is not None
        original_stable_key = case.stable_key
        expected_hash = run.frozen_snapshot["case_contract_sha256"][
            original_stable_key
        ]
        assert case_contract_checksum(case) == expected_hash
        if mutation == "contract":
            case.task = {**dict(case.task), "data_contract_sentinel": sentinel}
            assert case_contract_checksum(case) != expected_hash
        else:
            case.stable_key = sentinel
            # stable_key is bound separately from the evaluation contract hash.
            assert case_contract_checksum(case) == expected_hash
        job = session.scalar(
            select(Job).where(
                Job.run_id == run_id,
                Job.kind == "run_checkers",
            )
        )
        assert job is not None
        job.max_attempts = 1
        job_id = job.id

    checker_spy = MagicMock(wraps=day4_processors.evaluate_builtin_checkers)
    monkeypatch.setattr(
        day4_processors,
        "evaluate_builtin_checkers",
        checker_spy,
    )
    _process_evaluation(f"control-day4-frozen-{mutation}", runtime)

    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        execution = session.get(CaseExecution, execution_id)
        job = session.get(Job, job_id)
        checker_rows = list(
            session.scalars(
                select(CheckerResult).where(
                    CheckerResult.case_execution_id == execution_id
                )
            )
        )
        judge_rows = list(
            session.scalars(
                select(JudgeResult).where(JudgeResult.case_execution_id == execution_id)
            )
        )
        audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_id.in_([job_id, execution_id])
                )
            )
        )
        assert run is not None and run.state == "DIAGNOSING"
        assert execution is not None
        assert execution.processing_state == "TERMINAL"
        assert execution.outcome == "EVALUATOR_ERROR"
        assert execution.error_code == "DATA_CONTRACT"
        assert job is not None and job.state == JobState.DEAD.value
        assert job.last_error_code == "DATA_CONTRACT"
        assert job.last_error_detail == (
            "frozen TestCase contract does not match the Evaluation Run"
        )
        assert checker_rows == []
        assert judge_rows == []
        safe_failure_material = json.dumps(
            {
                "job_error": job.last_error_detail,
                "execution_error": execution.error_detail,
                "audits": [audit.details for audit in audits],
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        assert sentinel not in safe_failure_material
        assert expected_hash not in safe_failure_material

    checker_spy.assert_not_called()
    assert provider.calls == 0


def test_judge_rejects_case_drift_before_provider_call(
    client: TestClient,
) -> None:
    seeded = _approved_seed(semantic=True)
    provider = _SyntheticJudgeProvider()
    runtime = _runtime(provider)
    run_id, execution_id = _create_and_capture(
        client,
        seeded=seeded,
        key="day4-judge-frozen-contract",
    )
    _process_evaluation("control-day4-frozen-judge-checker", runtime)
    assert provider.calls == 0
    sentinel = "day4-private-judge-drift"

    with SessionLocal.begin() as session:
        run = session.get(EvaluationRun, run_id)
        execution = session.get(CaseExecution, execution_id)
        assert run is not None and run.state == "JUDGING"
        assert execution is not None and execution.processing_state == "EVALUATING"
        case = session.get(CaseModel, execution.test_case_id)
        assert case is not None
        expected_hash = run.frozen_snapshot["case_contract_sha256"][case.stable_key]
        assert case_contract_checksum(case) == expected_hash
        case.task = {**dict(case.task), "data_contract_sentinel": sentinel}
        assert case_contract_checksum(case) != expected_hash
        judge_job = session.scalar(
            select(Job).where(
                Job.run_id == run_id,
                Job.kind == "run_judge",
            )
        )
        assert judge_job is not None
        judge_job.max_attempts = 1
        judge_job_id = judge_job.id

    _process_evaluation("control-day4-frozen-judge", runtime)

    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        execution = session.get(CaseExecution, execution_id)
        judge_job = session.get(Job, judge_job_id)
        judge_rows = list(
            session.scalars(
                select(JudgeResult).where(JudgeResult.case_execution_id == execution_id)
            )
        )
        checker_rows = list(
            session.scalars(
                select(CheckerResult).where(
                    CheckerResult.case_execution_id == execution_id
                )
            )
        )
        audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_id.in_([judge_job_id, execution_id])
                )
            )
        )
        assert run is not None and run.state == "DIAGNOSING"
        assert execution is not None
        assert execution.processing_state == "TERMINAL"
        assert execution.outcome == "EVALUATOR_ERROR"
        assert execution.error_code == "DATA_CONTRACT"
        assert judge_job is not None and judge_job.state == JobState.DEAD.value
        assert judge_job.last_error_code == "DATA_CONTRACT"
        assert judge_job.last_error_detail == (
            "frozen TestCase contract does not match the Evaluation Run"
        )
        assert checker_rows
        assert judge_rows == []
        safe_failure_material = json.dumps(
            {
                "job_error": judge_job.last_error_detail,
                "execution_error": execution.error_detail,
                "audits": [audit.details for audit in audits],
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        assert sentinel not in safe_failure_material
        assert expected_hash not in safe_failure_material

    assert provider.calls == 0


def _missing_key_openai_runtime() -> JudgeRuntime:
    runtime = build_control_judge_runtime_or_unavailable(
        Settings(
            _env_file=None,
            app_role="worker-control",
            control_evaluator_mode="openai",
            control_evaluator_model="synthetic-judge-v1",
            control_evaluator_base_url="https://judge-unavailable.example",
            judge_provider="openai",
            judge_model="synthetic-judge-v1",
            openai_base_url="https://judge-unavailable.example",
            openai_api_key=None,
        )
    )
    assert runtime is not None
    return runtime


def test_missing_judge_key_does_not_block_rule_only_checker_and_fan_in(
    client: TestClient,
    tmp_path: Path,
) -> None:
    runtime = _missing_key_openai_runtime()
    assert isinstance(runtime.provider, UnavailableJudgeProvider)
    seeded = _approved_seed(semantic=False)
    run_id, execution_id = _create_and_capture(
        client,
        seeded=seeded,
        key="day4-missing-judge-key-rule-only",
    )

    _process_evaluation("control-day4-missing-key-rule-only", runtime)

    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        execution = session.get(CaseExecution, execution_id)
        judge_jobs = list(
            session.scalars(
                select(Job).where(Job.run_id == run_id, Job.kind == "run_judge")
            )
        )
        judge_rows = list(
            session.scalars(
                select(JudgeResult).where(
                    JudgeResult.case_execution_id == execution_id
                )
            )
        )

        assert run is not None and run.state == "DIAGNOSING"
        assert execution is not None
        assert execution.processing_state == "TERMINAL"
        assert execution.outcome == "PASS"
        assert judge_jobs == []
        assert judge_rows == []

    day5_settings = Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=tmp_path / "missing-key-rule-only-report",
    )

    async def drain_day5() -> None:
        for index in range(20):
            if not await process_one_day5_job(
                owner=f"control-day4-missing-key-day5-{index}",
                settings=day5_settings,
            ):
                return
        raise AssertionError("rule-only Day 5 chain did not drain")

    asyncio.run(drain_day5())
    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        report = session.scalar(select(Report).where(Report.run_id == run_id))
        downstream = list(
            session.scalars(
                select(Job).where(
                    Job.run_id == run_id,
                    Job.kind.in_(["diagnose_case", "aggregate_run", "render_report"]),
                )
            )
        )

        assert run is not None and run.state == "COMPLETED"
        assert report is not None and report.report_version == "0.2"
        assert downstream
        assert all(job.state == "SUCCEEDED" for job in downstream)


def test_missing_judge_key_fails_semantic_case_without_network_and_converges(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        _env_file=None,
        app_role="worker-control",
        control_evaluator_mode="openai",
        control_evaluator_model="synthetic-judge-v1",
        control_evaluator_base_url="https://judge-unavailable.example",
        judge_provider="openai",
        judge_model="synthetic-judge-v1",
        openai_base_url="https://judge-unavailable.example",
        openai_api_key=None,
    )
    monkeypatch.setattr(
        "agentproof.application.create_run.get_settings",
        lambda: settings,
    )

    def forbidden_provider(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise AssertionError("missing-key path must not construct a network provider")

    monkeypatch.setattr(
        "agentproof.adapters.judges.factory.OpenAIResponsesJudgeProvider",
        forbidden_provider,
    )
    runtime = build_control_judge_runtime_or_unavailable(settings)
    assert runtime is not None
    assert isinstance(runtime.provider, UnavailableJudgeProvider)
    seeded = _approved_seed(semantic=True)
    run_id, execution_id = _create_and_capture(
        client,
        seeded=seeded,
        key="day4-missing-judge-key-semantic",
    )

    _process_evaluation("control-day4-missing-key-checker", runtime)
    _process_evaluation("control-day4-missing-key-judge", runtime)

    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        execution = session.get(CaseExecution, execution_id)
        judge_job = session.scalar(
            select(Job).where(Job.run_id == run_id, Job.kind == "run_judge")
        )
        result = session.scalar(
            select(JudgeResult).where(JudgeResult.case_execution_id == execution_id)
        )

        assert run is not None and run.state == "DIAGNOSING"
        assert execution is not None
        assert execution.processing_state == "TERMINAL"
        assert execution.outcome == "EVALUATOR_ERROR"
        assert execution.error_code == "JUDGE_EVALUATOR_ERROR"
        assert judge_job is not None and judge_job.state == "SUCCEEDED"
        assert result is not None
        assert result.status == "EVALUATOR_ERROR"
        assert result.verdict == "abstain"
        assert result.attempts == 0
        assert result.evaluator_error_code == "JUDGE_PROVIDER_UNAVAILABLE"
        assert (
            result.evaluator_error_detail
            == "configured Judge provider is unavailable"
        )


def test_unusable_judge_configuration_fails_only_judge_job_and_converges(
    client: TestClient,
) -> None:
    seeded = _approved_seed(semantic=True)
    run_id, execution_id = _create_and_capture(
        client,
        seeded=seeded,
        key="day4-unusable-judge-configuration",
    )

    assert asyncio.run(
        process_one_evaluation_job(
            owner="control-day4-unusable-config-checker",
            judge_runtime=None,
        )
    )
    assert asyncio.run(
        process_one_evaluation_job(
            owner="control-day4-unusable-config-judge",
            judge_runtime=None,
        )
    )

    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        execution = session.get(CaseExecution, execution_id)
        judge_job = session.scalar(
            select(Job).where(Job.run_id == run_id, Job.kind == "run_judge")
        )
        judge_rows = list(
            session.scalars(
                select(JudgeResult).where(
                    JudgeResult.case_execution_id == execution_id
                )
            )
        )

        assert run is not None and run.state == "DIAGNOSING"
        assert execution is not None
        assert execution.processing_state == "TERMINAL"
        assert execution.outcome == "EVALUATOR_ERROR"
        assert execution.error_code == "JUDGE_PROVIDER_UNAVAILABLE"
        assert judge_job is not None and judge_job.state == "DEAD"
        assert judge_job.attempt_count == 1
        assert judge_job.last_error_code == "JUDGE_PROVIDER_UNAVAILABLE"
        assert (
            judge_job.last_error_detail
            == "configured Judge provider is unavailable"
        )
        assert judge_rows == []
