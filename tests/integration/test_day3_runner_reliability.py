from __future__ import annotations

import asyncio
import hashlib
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from agentproof.adapters.targets.base import DeliveryStatus, InvocationResult, Usage
from agentproof.application import runner_processor
from agentproof.application.approve_golden_set import approve_golden_set
from agentproof.config import Settings, get_settings
from agentproof.domain.enums import CaseExecutionState, CaseOutcome, EvaluationRunState
from agentproof.domain.enums import TestCaseReviewState as ReviewState
from agentproof.domain.state_machines import (
    transition_case_execution,
    transition_case_review,
    transition_run,
)
from agentproof.infrastructure.db.models import (
    AuditLog,
    CaseExecution,
    EvaluationRun,
    ExecutionAttempt,
    GoldenSetVersion,
    Job,
    Target,
    TargetVersion,
    TestCase as CaseModel,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.infrastructure.jobs.postgres_queue import (
    lease_one,
    recover_expired_leases,
    release_due_retries,
)
from agentproof.seed_demo import seed_demo


pytestmark = pytest.mark.integration


def _approved_seed() -> Any:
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
        for case in cases:
            case.review_status = transition_case_review(
                ReviewState(case.review_status), ReviewState.REVIEWED
            ).value
        approve_golden_set(
            session,
            golden_set_version_id=golden.id,
            submitted_checksum=golden.checksum,
            actor_id="runner-reliability-reviewer",
        )
        return seeded


def _ready_http_target(*, project_id: str, supports_idempotency: bool) -> uuid.UUID:
    with SessionLocal.begin() as session:
        target = Target(
            project_id=uuid.UUID(project_id),
            name=f"reliability-http-{supports_idempotency}",
            adapter_type="GENERIC_HTTP",
        )
        session.add(target)
        session.flush()
        version = TargetVersion(
            target_id=target.id,
            version_no=1,
            name="reliability-http-v1",
            state="READY",
            config={
                "adapter_type": "GENERIC_HTTP",
                "url": "https://target.example/invoke",
                "method": "POST",
                "preset": "agentproof_canonical",
                "headers": {},
                "supports_idempotency": supports_idempotency,
                "declared_read_only": True,
                "test_environment": True,
            },
            build_sha=None,
            secret_ref=None,
            endpoint_fingerprint=hashlib.sha256(
                b"https://target.example:443"
            ).hexdigest(),
            last_validation={"response_contract": True},
            validated_at=datetime.now(UTC),
        )
        session.add(version)
        session.flush()
        return version.id


def _create_live_run(
    client: TestClient,
    *,
    seeded: Any,
    target_version_id: uuid.UUID,
    max_cases: int = 1,
    case_timeout_ms: int = 20_000,
    budget_units: int = 200_000,
    budget_metric: str | None = None,
) -> dict[str, Any]:
    limits: dict[str, Any] = {
        "max_cases": max_cases,
        "max_concurrency": 1,
        "case_timeout_ms": case_timeout_ms,
        "budget_units": budget_units,
    }
    if budget_metric is not None:
        limits["budget_metric"] = budget_metric
    response = client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": f"runner-reliability-{uuid.uuid4()}"},
        json={
            "golden_set_version_id": seeded.golden_set_version_id,
            "target_version_id": str(target_version_id),
            "mode": "LIVE_HTTP",
            "limits": limits,
            "gate_policy": {
                "critical_case_pass_rate": 1.0,
                "overall_pass_rate": 0.9,
                "max_critical_regressions": 0,
                "max_infra_error_rate": 0.02,
            },
        },
    )
    assert response.status_code == 202, response.text
    return response.json()


def _runner_settings(tmp_path: Path) -> Settings:
    return get_settings().model_copy(update={"artifact_root": tmp_path})


def _process_one(settings: Settings, *, owner: str) -> None:
    assert asyncio.run(
        runner_processor.process_one_runner_job(owner=owner, settings=settings)
    )


def _failure_outcome(
    bundle: runner_processor.InvocationBundle,
    *,
    delivery_status: DeliveryStatus,
) -> runner_processor.AdapterOutcome:
    provisional = (
        CaseOutcome.AMBIGUOUS_DELIVERY
        if delivery_status is DeliveryStatus.AMBIGUOUS
        else CaseOutcome.TARGET_ERROR
    )
    return runner_processor.AdapterOutcome(
        runner_processor._failure_result(
            bundle,
            code="SYNTHETIC_TRANSPORT_FAILURE",
            delivery_status=delivery_status,
            http_status=None,
        ),
        provisional_outcome=provisional,
    )


def _success_outcome(
    *,
    cost_units: int | None = 0,
) -> runner_processor.AdapterOutcome:
    return runner_processor.AdapterOutcome(
        InvocationResult(
            final_text="synthetic success",
            structured_output={"ok": True},
            citations=[],
            tool_calls=[],
            retrieved_documents=[],
            raw_response_bytes=b'{"answer":"synthetic success"}',
            trace_events=[],
            latency_ms=1,
            usage=Usage(input_tokens=1, output_tokens=1, cost_units=cost_units),
            http_status=200,
            delivery_status=DeliveryStatus.DELIVERED,
            model="runner-reliability-fixture",
        )
    )


def test_failed_before_send_retries_once_and_records_two_attempts(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seeded = _approved_seed()
    target_version_id = _ready_http_target(
        project_id=seeded.project_id,
        supports_idempotency=False,
    )
    run = _create_live_run(
        client,
        seeded=seeded,
        target_version_id=target_version_id,
    )
    invocation_keys: list[str] = []

    async def always_fails_before_send(
        bundle: runner_processor.InvocationBundle,
        _settings: Settings,
    ) -> runner_processor.AdapterOutcome:
        invocation_keys.append(str(bundle.context.idempotency_key))
        return _failure_outcome(
            bundle,
            delivery_status=DeliveryStatus.FAILED_BEFORE_SEND,
        )

    monkeypatch.setattr(runner_processor, "_invoke_adapter", always_fails_before_send)
    _process_one(_runner_settings(tmp_path), owner="runner-failed-before-send")

    execution_id = uuid.UUID(run["case_execution_ids"][0])
    with SessionLocal() as session:
        execution = session.get(CaseExecution, execution_id)
        attempts = list(
            session.scalars(
                select(ExecutionAttempt)
                .where(ExecutionAttempt.case_execution_id == execution_id)
                .order_by(ExecutionAttempt.attempt_no)
            )
        )
        job = session.get(Job, uuid.UUID(run["job_ids"][0]))
        assert execution is not None
        assert execution.error_code == CaseOutcome.TARGET_ERROR.value
        assert execution.delivery_status == DeliveryStatus.FAILED_BEFORE_SEND.value
        assert [attempt.attempt_no for attempt in attempts] == [1, 2]
        assert [attempt.delivery_status for attempt in attempts] == [
            DeliveryStatus.FAILED_BEFORE_SEND.value,
            DeliveryStatus.FAILED_BEFORE_SEND.value,
        ]
        assert all(attempt.finished_at is not None for attempt in attempts)
        assert job is not None and job.state == "SUCCEEDED"
    assert len(invocation_keys) == 2
    assert len(set(invocation_keys)) == 1


def test_ambiguous_non_idempotent_target_is_not_retried(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seeded = _approved_seed()
    target_version_id = _ready_http_target(
        project_id=seeded.project_id,
        supports_idempotency=False,
    )
    run = _create_live_run(
        client,
        seeded=seeded,
        target_version_id=target_version_id,
    )
    invocation_keys: list[str] = []

    async def ambiguous(
        bundle: runner_processor.InvocationBundle,
        _settings: Settings,
    ) -> runner_processor.AdapterOutcome:
        invocation_keys.append(str(bundle.context.idempotency_key))
        return _failure_outcome(bundle, delivery_status=DeliveryStatus.AMBIGUOUS)

    monkeypatch.setattr(runner_processor, "_invoke_adapter", ambiguous)
    _process_one(_runner_settings(tmp_path), owner="runner-ambiguous-non-idempotent")

    execution_id = uuid.UUID(run["case_execution_ids"][0])
    with SessionLocal() as session:
        execution = session.get(CaseExecution, execution_id)
        attempts = list(
            session.scalars(
                select(ExecutionAttempt).where(
                    ExecutionAttempt.case_execution_id == execution_id
                )
            )
        )
        assert execution is not None
        assert execution.error_code == CaseOutcome.AMBIGUOUS_DELIVERY.value
        assert execution.delivery_status == DeliveryStatus.AMBIGUOUS.value
        assert len(attempts) == 1
        assert attempts[0].delivery_status == DeliveryStatus.AMBIGUOUS.value
    assert len(invocation_keys) == 1


def test_ambiguous_idempotent_target_retries_with_same_idempotency_key(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seeded = _approved_seed()
    target_version_id = _ready_http_target(
        project_id=seeded.project_id,
        supports_idempotency=True,
    )
    run = _create_live_run(
        client,
        seeded=seeded,
        target_version_id=target_version_id,
    )
    invocation_keys: list[str] = []

    async def ambiguous_then_success(
        bundle: runner_processor.InvocationBundle,
        _settings: Settings,
    ) -> runner_processor.AdapterOutcome:
        invocation_keys.append(str(bundle.context.idempotency_key))
        if len(invocation_keys) == 1:
            return _failure_outcome(bundle, delivery_status=DeliveryStatus.AMBIGUOUS)
        return _success_outcome()

    monkeypatch.setattr(runner_processor, "_invoke_adapter", ambiguous_then_success)
    _process_one(_runner_settings(tmp_path), owner="runner-ambiguous-idempotent")

    execution_id = uuid.UUID(run["case_execution_ids"][0])
    with SessionLocal() as session:
        execution = session.get(CaseExecution, execution_id)
        attempts = list(
            session.scalars(
                select(ExecutionAttempt)
                .where(ExecutionAttempt.case_execution_id == execution_id)
                .order_by(ExecutionAttempt.attempt_no)
            )
        )
        assert execution is not None
        assert execution.error_code is None
        assert execution.delivery_status == DeliveryStatus.DELIVERED.value
        assert [attempt.delivery_status for attempt in attempts] == [
            DeliveryStatus.AMBIGUOUS.value,
            DeliveryStatus.DELIVERED.value,
        ]
    assert len(invocation_keys) == 2
    assert len(set(invocation_keys)) == 1


def test_run_case_timeout_is_captured_as_target_timeout(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seeded = _approved_seed()
    target_version_id = _ready_http_target(
        project_id=seeded.project_id,
        supports_idempotency=False,
    )
    run = _create_live_run(
        client,
        seeded=seeded,
        target_version_id=target_version_id,
        case_timeout_ms=100,
    )
    invocations = 0

    async def slower_than_case_timeout(
        _bundle: runner_processor.InvocationBundle,
        _settings: Settings,
    ) -> runner_processor.AdapterOutcome:
        nonlocal invocations
        invocations += 1
        await asyncio.sleep(60)
        return _success_outcome()

    monkeypatch.setattr(runner_processor, "_invoke_adapter", slower_than_case_timeout)
    _process_one(_runner_settings(tmp_path), owner="runner-case-timeout")

    execution_id = uuid.UUID(run["case_execution_ids"][0])
    with SessionLocal() as session:
        execution = session.get(CaseExecution, execution_id)
        attempts = list(
            session.scalars(
                select(ExecutionAttempt).where(
                    ExecutionAttempt.case_execution_id == execution_id
                )
            )
        )
        assert execution is not None
        assert execution.error_code == CaseOutcome.TARGET_TIMEOUT.value
        assert execution.canonical_result["provisional_outcome"] == (
            CaseOutcome.TARGET_TIMEOUT.value
        )
        assert execution.delivery_status == DeliveryStatus.AMBIGUOUS.value
        assert len(attempts) == 1
        assert attempts[0].delivery_status == DeliveryStatus.AMBIGUOUS.value
    assert invocations == 1


def test_missing_cost_telemetry_fails_budget_closed_before_next_dispatch(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seeded = _approved_seed()
    target_version_id = _ready_http_target(
        project_id=seeded.project_id,
        supports_idempotency=False,
    )
    run = _create_live_run(
        client,
        seeded=seeded,
        target_version_id=target_version_id,
        max_cases=2,
        budget_units=5,
    )
    job_ids = [uuid.UUID(value) for value in run["job_ids"]]
    with SessionLocal.begin() as session:
        for priority, job_id in enumerate(job_ids, start=1):
            job = session.get(Job, job_id)
            assert job is not None
            job.priority = priority

    invocations = 0

    async def succeeds_without_cost(
        _bundle: runner_processor.InvocationBundle,
        _settings: Settings,
    ) -> runner_processor.AdapterOutcome:
        nonlocal invocations
        invocations += 1
        return _success_outcome(cost_units=None)

    monkeypatch.setattr(runner_processor, "_invoke_adapter", succeeds_without_cost)
    settings = _runner_settings(tmp_path)
    _process_one(settings, owner="runner-budget-unknown-first")
    _process_one(settings, owner="runner-budget-unknown-second")

    first_execution_id, second_execution_id = [
        uuid.UUID(value) for value in run["case_execution_ids"]
    ]
    with SessionLocal() as session:
        first = session.get(CaseExecution, first_execution_id)
        second = session.get(CaseExecution, second_execution_id)
        evaluation_run = session.get(EvaluationRun, uuid.UUID(run["id"]))
        assert first is not None and second is not None and evaluation_run is not None
        assert first.usage == {"input_tokens": 1, "output_tokens": 1}
        assert second.processing_state == "TERMINAL"
        assert second.outcome == CaseOutcome.SKIPPED.value
        assert second.error_code == "RUN_BUDGET_TELEMETRY_UNAVAILABLE"
        assert second.delivery_status == DeliveryStatus.NOT_SENT.value
        assert evaluation_run.summary["budget"] == {
            "metric": "cost_units",
            "status": "NOT_MEASURED",
            "limit_units": 5,
            "consumed_units": None,
            "known_consumed_units": 0,
            "remaining_units": None,
            "unknown_observations": 1,
            "exhausted": None,
        }
    assert invocations == 1


def test_budget_exhaustion_skips_later_case_without_invocation(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seeded = _approved_seed()
    target_version_id = _ready_http_target(
        project_id=seeded.project_id,
        supports_idempotency=False,
    )
    run = _create_live_run(
        client,
        seeded=seeded,
        target_version_id=target_version_id,
        max_cases=2,
        budget_units=5,
    )
    job_ids = [uuid.UUID(value) for value in run["job_ids"]]
    with SessionLocal.begin() as session:
        for priority, job_id in enumerate(job_ids, start=1):
            job = session.get(Job, job_id)
            assert job is not None
            job.priority = priority

    invocations = 0

    async def consumes_entire_budget(
        _bundle: runner_processor.InvocationBundle,
        _settings: Settings,
    ) -> runner_processor.AdapterOutcome:
        nonlocal invocations
        invocations += 1
        return _success_outcome(cost_units=5)

    monkeypatch.setattr(runner_processor, "_invoke_adapter", consumes_entire_budget)
    settings = _runner_settings(tmp_path)
    _process_one(settings, owner="runner-budget-first")
    _process_one(settings, owner="runner-budget-second")

    first_execution_id, second_execution_id = [
        uuid.UUID(value) for value in run["case_execution_ids"]
    ]
    with SessionLocal() as session:
        first = session.get(CaseExecution, first_execution_id)
        second = session.get(CaseExecution, second_execution_id)
        evaluation_run = session.get(EvaluationRun, uuid.UUID(run["id"]))
        attempts = list(
            session.scalars(
                select(ExecutionAttempt).where(
                    ExecutionAttempt.case_execution_id.in_(
                        [first_execution_id, second_execution_id]
                    )
                )
            )
        )
        checker_jobs = list(
            session.scalars(
                select(Job).where(
                    Job.run_id == uuid.UUID(run["id"]),
                    Job.kind == "run_checkers",
                )
            )
        )
        assert first is not None and second is not None and evaluation_run is not None
        assert first.processing_state == "CAPTURED"
        assert first.usage["cost_units"] == 5
        assert second.processing_state == "TERMINAL"
        assert second.outcome == CaseOutcome.SKIPPED.value
        assert second.error_code == "RUN_BUDGET_EXHAUSTED"
        assert second.delivery_status == DeliveryStatus.NOT_SENT.value
        assert evaluation_run.state == "CHECKING"
        assert evaluation_run.summary["budget"] == {
            "metric": "cost_units",
            "status": "MEASURED",
            "limit_units": 5,
            "consumed_units": 5,
            "known_consumed_units": 5,
            "remaining_units": 0,
            "unknown_observations": 0,
            "exhausted": True,
        }
        assert len(attempts) == 1
        assert attempts[0].case_execution_id == first_execution_id
        assert len(checker_jobs) == 1
        assert checker_jobs[0].state == "READY"
        assert checker_jobs[0].payload_json["case_execution_id"] == str(
            first_execution_id
        )
    assert invocations == 1


def test_total_token_budget_atomically_exhausts_without_cost_telemetry(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seeded = _approved_seed()
    target_version_id = _ready_http_target(
        project_id=seeded.project_id,
        supports_idempotency=False,
    )
    run = _create_live_run(
        client,
        seeded=seeded,
        target_version_id=target_version_id,
        max_cases=2,
        budget_units=2,
        budget_metric="total_tokens",
    )
    job_ids = [uuid.UUID(value) for value in run["job_ids"]]
    with SessionLocal.begin() as session:
        for priority, job_id in enumerate(job_ids, start=1):
            job = session.get(Job, job_id)
            assert job is not None
            job.priority = priority

    invocations = 0

    async def token_only_usage(
        _bundle: runner_processor.InvocationBundle,
        _settings: Settings,
    ) -> runner_processor.AdapterOutcome:
        nonlocal invocations
        invocations += 1
        return _success_outcome(cost_units=None)

    monkeypatch.setattr(runner_processor, "_invoke_adapter", token_only_usage)
    settings = _runner_settings(tmp_path)
    _process_one(settings, owner="runner-token-budget-first")
    _process_one(settings, owner="runner-token-budget-second")

    first_id, second_id = [uuid.UUID(value) for value in run["case_execution_ids"]]
    run_id = uuid.UUID(run["id"])
    with SessionLocal() as session:
        first = session.get(CaseExecution, first_id)
        second = session.get(CaseExecution, second_id)
        evaluation_run = session.get(EvaluationRun, run_id)
        audit = session.scalar(
            select(AuditLog)
            .where(
                AuditLog.entity_id == run_id,
                AuditLog.action == "run.budget_reconciled",
            )
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        )
        assert first is not None and second is not None and evaluation_run is not None
        assert first.usage == {"input_tokens": 1, "output_tokens": 1}
        assert second.outcome == CaseOutcome.SKIPPED.value
        assert second.error_code == "RUN_BUDGET_EXHAUSTED"
        assert evaluation_run.limits["budget_metric"] == "total_tokens"
        assert evaluation_run.summary["budget"] == {
            "metric": "total_tokens",
            "status": "MEASURED",
            "limit_units": 2,
            "consumed_units": 2,
            "known_consumed_units": 2,
            "remaining_units": 0,
            "unknown_observations": 0,
            "exhausted": True,
        }
        assert audit is not None
        assert audit.details["metric"] == "total_tokens"
        assert audit.details["case_budget_units"] == 2
    assert invocations == 1


def test_active_run_cancellation_stops_before_target_and_acks_ready_jobs(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seeded = _approved_seed()
    target_version_id = _ready_http_target(
        project_id=seeded.project_id,
        supports_idempotency=False,
    )
    run_payload = _create_live_run(
        client,
        seeded=seeded,
        target_version_id=target_version_id,
        max_cases=2,
    )
    run_id = uuid.UUID(run_payload["id"])
    execution_ids = [uuid.UUID(value) for value in run_payload["case_execution_ids"]]
    job_ids = [uuid.UUID(value) for value in run_payload["job_ids"]]

    with SessionLocal.begin() as session:
        run = session.get(EvaluationRun, run_id)
        active = session.get(CaseExecution, execution_ids[0])
        assert run is not None and active is not None
        for target in (EvaluationRunState.PREPARING, EvaluationRunState.RUNNING):
            run.state = transition_run(EvaluationRunState(run.state), target).value
        for target in (CaseExecutionState.DISPATCHING, CaseExecutionState.RUNNING):
            active.processing_state = transition_case_execution(
                CaseExecutionState(active.processing_state), target
            ).value
        for priority, job_id in enumerate(job_ids, start=1):
            job = session.get(Job, job_id)
            assert job is not None
            job.priority = priority

    cancelled = client.post(
        f"/v1/runs/{run_id}/cancel",
        headers={"Idempotency-Key": "day6-active-cancel"},
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["state"] == EvaluationRunState.CANCEL_REQUESTED.value

    invocations = 0

    async def must_not_invoke(
        _bundle: runner_processor.InvocationBundle,
        _settings: Settings,
    ) -> runner_processor.AdapterOutcome:
        nonlocal invocations
        invocations += 1
        return _success_outcome()

    monkeypatch.setattr(runner_processor, "_invoke_adapter", must_not_invoke)
    settings = _runner_settings(tmp_path)
    _process_one(settings, owner="runner-cancel-active")
    _process_one(settings, owner="runner-cancel-pending")

    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        executions = [session.get(CaseExecution, value) for value in execution_ids]
        jobs = [session.get(Job, value) for value in job_ids]
        attempts = list(
            session.scalars(
                select(ExecutionAttempt).where(
                    ExecutionAttempt.case_execution_id.in_(execution_ids)
                )
            )
        )
        assert run is not None and run.state == EvaluationRunState.CANCELLED.value
        assert all(execution is not None for execution in executions)
        assert all(
            execution.processing_state == CaseExecutionState.TERMINAL.value
            and execution.outcome == CaseOutcome.CANCELLED.value
            for execution in executions
            if execution is not None
        )
        assert all(job is not None and job.state == "SUCCEEDED" for job in jobs)
        assert attempts == []
    assert invocations == 0


def test_concurrent_duplicate_run_request_creates_one_job_and_execution() -> None:
    from apps.api.main import app

    seeded = _approved_seed()
    target_version_id = _ready_http_target(
        project_id=seeded.project_id,
        supports_idempotency=False,
    )
    barrier = Barrier(2)
    headers = {"Idempotency-Key": "day6-concurrent-run"}
    payload = {
        "golden_set_version_id": seeded.golden_set_version_id,
        "target_version_id": str(target_version_id),
        "mode": "LIVE_HTTP",
        "limits": {
            "max_cases": 1,
            "max_concurrency": 1,
            "case_timeout_ms": 20_000,
            "budget_units": 200_000,
        },
        "gate_policy": {
            "critical_case_pass_rate": 1.0,
            "overall_pass_rate": 0.9,
            "max_critical_regressions": 0,
            "max_infra_error_rate": 0.02,
        },
    }

    def post_run():
        with TestClient(app) as thread_client:
            barrier.wait(timeout=5)
            return thread_client.post(
                f"/v1/projects/{seeded.project_id}/runs",
                headers=headers,
                json=payload,
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda _index: post_run(), range(2)))

    assert [response.status_code for response in responses] == [202, 202]
    assert responses[0].json() == responses[1].json()
    assert sorted(
        response.headers.get("Idempotency-Replayed", "false") for response in responses
    ) == ["false", "true"]
    run_id = uuid.UUID(responses[0].json()["id"])
    with SessionLocal() as session:
        assert len(
            list(
                session.scalars(
                    select(EvaluationRun).where(
                        EvaluationRun.project_id == uuid.UUID(seeded.project_id)
                    )
                )
            )
        ) == 1
        assert len(list(session.scalars(select(Job).where(Job.run_id == run_id)))) == 1
        assert len(
            list(
                session.scalars(
                    select(CaseExecution).where(CaseExecution.run_id == run_id)
                )
            )
        ) == 1


def test_interrupted_runner_lease_is_recovered_and_case_continues(
    client: TestClient,
    tmp_path: Path,
) -> None:
    seeded = _approved_seed()
    response = client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": "day6-runner-recovery"},
        json={
            "golden_set_version_id": seeded.golden_set_version_id,
            "target_version_id": seeded.target_version_id,
            "mode": "DEMO",
            "limits": {
                "max_cases": 1,
                "max_concurrency": 1,
                "case_timeout_ms": 20_000,
                "budget_units": 200_000,
            },
            "gate_policy": {
                "critical_case_pass_rate": 1.0,
                "overall_pass_rate": 0.9,
                "max_critical_regressions": 0,
                "max_infra_error_rate": 0.02,
            },
        },
    )
    assert response.status_code == 202, response.text
    payload = response.json()
    job_id = uuid.UUID(payload["job_ids"][0])
    execution_id = uuid.UUID(payload["case_execution_ids"][0])
    recovered_at = datetime.now(UTC)
    stale_lease_at = recovered_at - timedelta(minutes=2)

    with SessionLocal.begin() as session:
        job = session.get(Job, job_id)
        assert job is not None
        job.run_after = stale_lease_at

    with SessionLocal.begin() as session:
        leased = lease_one(
            session,
            owner="runner-interrupted",
            allowed_kinds=("execute_case",),
            lease_seconds=1,
            now=stale_lease_at,
        )
        assert leased is not None and leased.id == job_id

    with SessionLocal.begin() as session:
        assert recover_expired_leases(
            session,
            scheduler_id="scheduler-recovery-test",
            now=recovered_at,
        ) == 1
        assert release_due_retries(
            session,
            scheduler_id="scheduler-recovery-test",
            now=recovered_at,
        ) == 1

    _process_one(_runner_settings(tmp_path), owner="runner-recovered")

    with SessionLocal() as session:
        job = session.get(Job, job_id)
        execution = session.get(CaseExecution, execution_id)
        attempts = list(
            session.scalars(
                select(ExecutionAttempt).where(
                    ExecutionAttempt.case_execution_id == execution_id
                )
            )
        )
        assert job is not None and job.state == "SUCCEEDED"
        assert job.attempt_count == 2
        assert execution is not None
        assert execution.processing_state == CaseExecutionState.CAPTURED.value
        assert len(attempts) == 1
