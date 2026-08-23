from __future__ import annotations

import asyncio
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from agentproof.adapters.judges import build_judge_runtime
from agentproof.api.schemas.evaluations import HumanReviewCreate
from agentproof.application.approve_golden_set import approve_golden_set
from agentproof.application.day4_processors import process_one_evaluation_job
from agentproof.application.day5_processors import process_one_day5_job
from agentproof.application.human_review_workflow import create_human_review
from agentproof.application.runner_processor import process_one_runner_job
from agentproof.config import Settings, get_settings
from agentproof.domain.enums import CaseExecutionState, CaseOutcome
from agentproof.domain.enums import TestCaseReviewState as ReviewState
from agentproof.domain.state_machines import (
    transition_case_execution,
    transition_case_review,
)
from agentproof.infrastructure.db.models import (
    ApiIdempotencyKey,
    AuditLog,
    CaseExecution,
    CheckerResult,
    EvaluationRun,
    GoldenSetVersion,
    HumanReview,
    Job,
    JudgeResult,
    RunEvent,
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
            actor_id="day4-human-review-fixture",
        )
        return seeded


def _terminal_failed_evaluation(client: TestClient) -> tuple[uuid.UUID, uuid.UUID, str, str]:
    seeded = _approved_seed()
    response = client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": "day4-human-review-run"},
        json={
            "golden_set_version_id": seeded.golden_set_version_id,
            "target_version_id": seeded.target_version_id,
            "mode": "DEMO",
            "limits": {
                "max_cases": 1,
                "max_concurrency": 1,
                "case_timeout_ms": 20_000,
                "budget_units": 10_000,
            },
        },
    )
    assert response.status_code == 202, response.text
    run_id = uuid.UUID(response.json()["id"])
    execution_id = uuid.UUID(response.json()["case_execution_ids"][0])
    trace_event_id = uuid.uuid4()
    evaluator_claimed_but_missing_event_id = uuid.uuid4()
    evidence_source_id = "DOC-DAY4#CHUNK-REVIEW"

    with SessionLocal.begin() as session:
        execution = session.scalar(
            select(CaseExecution)
            .where(CaseExecution.id == execution_id)
            .with_for_update()
        )
        assert execution is not None
        for target in (
            CaseExecutionState.DISPATCHING,
            CaseExecutionState.RUNNING,
            CaseExecutionState.CAPTURED,
            CaseExecutionState.EVALUATING,
        ):
            execution.processing_state = transition_case_execution(
                CaseExecutionState(execution.processing_state), target
            ).value
        execution.processing_state = transition_case_execution(
            CaseExecutionState(execution.processing_state),
            CaseExecutionState.TERMINAL,
            outcome=CaseOutcome.FAIL,
        ).value
        execution.outcome = CaseOutcome.FAIL.value

        trace_id = uuid.uuid4()
        session.add(
            TraceEventRecord(
                case_execution_id=execution.id,
                event_id=trace_event_id,
                trace_id=trace_id,
                span_id="1" * 16,
                parent_span_id=None,
                seq=1,
                timestamp=datetime.now(UTC),
                event_type="checker.result",
                operation="run_checkers",
                name="critical_citation",
                status="failure",
                payload={"reason_code": "CITATION_MISSING"},
                payload_sha256="a" * 64,
                evidence_refs=[evidence_source_id],
                redaction_applied=True,
            )
        )
        session.add(
            CheckerResult(
                case_execution_id=execution.id,
                checker_key="critical_citation",
                checker_type="citation_exists",
                checker_version="builtin-v1",
                status="FAIL",
                severity="CRITICAL",
                score=0.0,
                reason_code="CITATION_MISSING",
                metrics={"checked": 1},
                evidence_event_ids=[
                    str(trace_event_id),
                    str(evaluator_claimed_but_missing_event_id),
                ],
                evidence_source_ids=[evidence_source_id],
            )
        )
        session.add(
            JudgeResult(
                case_execution_id=execution.id,
                criterion_id="semantic_faithfulness",
                status="SUCCEEDED",
                verdict="pass",
                score=4,
                confidence=0.95,
                reason_summary="候选回答在语义上完整。",
                evidence_event_ids=[str(trace_event_id)],
                evidence_source_ids=[evidence_source_id],
                provider="template",
                model="offline-v1",
                model_parameters={"temperature": 0.0},
                prompt_sha256="b" * 64,
                raw_result={"verdict": "pass", "score": 4},
                structured_result={
                    "criterion_id": "semantic_faithfulness",
                    "verdict": "pass",
                    "score": 4,
                },
                usage={"input_tokens": 0, "output_tokens": 0},
                attempts=1,
                evaluator_fingerprint="c" * 64,
                cache_key="d" * 64,
                cache_hit=False,
                requires_human_review=False,
                hard_rule_override=False,
            )
        )

    return (
        run_id,
        execution_id,
        str(trace_event_id),
        str(evaluator_claimed_but_missing_event_id),
    )


def _prepare_aggregate_ready_run(
    client: TestClient,
    *,
    artifact_root: Path,
    idempotency_key: str,
) -> tuple[uuid.UUID, uuid.UUID, str, Settings]:
    seeded = _approved_seed()
    response = client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": idempotency_key},
        json={
            "golden_set_version_id": seeded.golden_set_version_id,
            "target_version_id": seeded.target_version_id,
            "mode": "DEMO",
            "limits": {
                "max_cases": 1,
                "max_concurrency": 1,
                "case_timeout_ms": 20_000,
                "budget_units": 20_000,
            },
        },
    )
    assert response.status_code == 202, response.text
    run_id = uuid.UUID(response.json()["id"])
    execution_id = uuid.UUID(response.json()["case_execution_ids"][0])
    settings = Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=artifact_root,
    )
    runtime = build_judge_runtime(get_settings())

    async def prepare() -> None:
        for index in range(20):
            if not await process_one_runner_job(
                owner=f"review-freeze-runner-{idempotency_key}-{index}",
                settings=settings,
            ):
                break
        else:
            raise AssertionError("runner did not drain before the review freeze test")

        for index in range(30):
            if not await process_one_evaluation_job(
                owner=f"review-freeze-evaluator-{idempotency_key}-{index}",
                judge_runtime=runtime,
            ):
                break
        else:
            raise AssertionError("evaluation did not drain before the review freeze test")

        for index in range(20):
            with SessionLocal() as session:
                aggregate_job = session.scalar(
                    select(Job).where(
                        Job.run_id == run_id,
                        Job.kind == "aggregate_run",
                        Job.state == "READY",
                    )
                )
            if aggregate_job is not None:
                return
            assert await process_one_day5_job(
                owner=f"review-freeze-day5-{idempotency_key}-{index}",
                settings=settings,
            )
        raise AssertionError("aggregate_run Job was not scheduled")

    asyncio.run(prepare())
    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        execution = session.get(CaseExecution, execution_id)
        assert run is not None and run.state == "REPORTING"
        assert "day5_aggregation" not in dict(run.summary)
        assert execution is not None and execution.processing_state == "TERMINAL"
        assert execution.outcome in {"PASS", "FAIL"}
        outcome = execution.outcome
    return run_id, execution_id, outcome, settings


def _review_write_counts(run_id: uuid.UUID, execution_id: uuid.UUID) -> dict[str, int]:
    route_key = f"POST /v1/case-executions/{execution_id}/reviews"
    with SessionLocal() as session:
        return {
            "reviews": int(
                session.scalar(
                    select(func.count(HumanReview.id)).where(
                        HumanReview.case_execution_id == execution_id
                    )
                )
                or 0
            ),
            "audits": int(
                session.scalar(
                    select(func.count(AuditLog.id)).where(
                        AuditLog.action == "human_review.created"
                    )
                )
                or 0
            ),
            "events": int(
                session.scalar(
                    select(func.count(RunEvent.id)).where(
                        RunEvent.run_id == run_id,
                        RunEvent.event_type == "human_review.created",
                    )
                )
                or 0
            ),
            "idempotency_keys": int(
                session.scalar(
                    select(func.count(ApiIdempotencyKey.id)).where(
                        ApiIdempotencyKey.route_key == route_key
                    )
                )
                or 0
            ),
        }


def _finish_report(run_id: uuid.UUID, settings: Settings, *, owner: str) -> None:
    async def finish() -> None:
        for index in range(5):
            with SessionLocal() as session:
                run = session.get(EvaluationRun, run_id)
                if run is not None and run.state == "COMPLETED":
                    return
            assert await process_one_day5_job(
                owner=f"{owner}-{index}",
                settings=settings,
            )
        raise AssertionError("render_report did not complete the Run")

    asyncio.run(finish())


def test_human_reviews_are_idempotent_evidence_bound_and_never_replace_outcome(
    client: TestClient,
) -> None:
    run_id, execution_id, trace_event_id, forged_event_id = _terminal_failed_evaluation(
        client
    )
    source_id = "DOC-DAY4#CHUNK-REVIEW"
    route = f"/v1/case-executions/{execution_id}/reviews"
    actor_headers = {"X-Actor-Id": "reviewer-day4"}

    initial = client.get(f"/v1/case-executions/{execution_id}/evaluation")
    assert initial.status_code == 200, initial.text
    initial_payload = initial.json()
    assert initial_payload["automatic_outcome"] == "FAIL"
    assert initial_payload["automatic_verdict"] == "FAIL"
    assert initial_payload["effective_verdict"] == "FAIL"
    assert initial_payload["review_required"] is True
    assert len(initial_payload["checker_results"]) == 1
    assert len(initial_payload["judge_results"]) == 1
    assert initial_payload["human_reviews"] == []

    # A result row cannot authorize an event ID which is not present in this
    # Case's persisted Trace.
    forged = client.post(
        route,
        headers={**actor_headers, "Idempotency-Key": "day4-forged-evidence"},
        json={
            "decision": "AGREE",
            "reason": "引用一个评测器自报但并不存在的事件。",
            "evidence_event_ids": [forged_event_id],
        },
    )
    assert forged.status_code == 409, forged.text
    assert "unknown evidence IDs" in forged.json()["detail"]

    unknown_source = client.post(
        route,
        headers={**actor_headers, "Idempotency-Key": "day4-unknown-source"},
        json={
            "decision": "AGREE",
            "reason": "引用一个不属于当前执行的来源。",
            "evidence_source_ids": ["DOC-UNKNOWN#CHUNK-UNKNOWN"],
        },
    )
    assert unknown_source.status_code == 409, unknown_source.text

    agree_body = {
        "decision": "AGREE",
        "reason": "确认规则失败，自动 FAIL 原判正确。",
        "evidence_event_ids": [trace_event_id],
        "evidence_source_ids": [source_id],
    }
    agree_headers = {**actor_headers, "Idempotency-Key": "day4-review-agree"}
    agreed = client.post(route, headers=agree_headers, json=agree_body)
    assert agreed.status_code == 201, agreed.text
    agreed_payload = agreed.json()
    assert agreed_payload["original_verdict"] == "FAIL"
    assert agreed_payload["decision"] == "AGREE"
    assert agreed_payload["effective_verdict"] == "FAIL"
    assert agreed_payload["review_round"] == 1

    replay = client.post(route, headers=agree_headers, json=agree_body)
    assert replay.status_code == 201, replay.text
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json() == agreed_payload

    conflict = client.post(
        route,
        headers=agree_headers,
        json={**agree_body, "decision": "OVERRIDE_PASS"},
    )
    assert conflict.status_code == 409, conflict.text
    assert "different body" in conflict.json()["detail"]

    cross_actor_conflict = client.post(
        route,
        headers={
            "X-Actor-Id": "independent-reviewer",
            "Idempotency-Key": "day4-review-agree",
        },
        json=agree_body,
    )
    assert cross_actor_conflict.status_code == 409, cross_actor_conflict.text

    overridden = client.post(
        route,
        headers={**actor_headers, "Idempotency-Key": "day4-review-override"},
        json={
            "decision": "OVERRIDE_PASS",
            "reason": "人工核验后确认该规则为误报，改判通过。",
            "evidence_event_ids": [trace_event_id],
            "evidence_source_ids": [source_id],
        },
    )
    assert overridden.status_code == 201, overridden.text
    assert overridden.json()["original_verdict"] == "FAIL"
    assert overridden.json()["effective_verdict"] == "PASS"
    assert overridden.json()["review_round"] == 2

    duplicate_round = client.post(
        route,
        headers={**actor_headers, "Idempotency-Key": "day4-duplicate-round"},
        json={
            "decision": "AGREE",
            "reason": "不得覆盖已存在的第二轮复核记录。",
            "review_round": 2,
            "evidence_event_ids": [trace_event_id],
        },
    )
    assert duplicate_round.status_code == 409, duplicate_round.text
    assert "review round already exists" in duplicate_round.json()["detail"]

    uncertain = client.post(
        route,
        headers={**actor_headers, "Idempotency-Key": "day4-review-uncertain"},
        json={
            "decision": "UNCERTAIN",
            "reason": "现有证据仍不足以确认最终通过或失败。",
            "evidence_event_ids": [trace_event_id],
        },
    )
    assert uncertain.status_code == 201, uncertain.text
    assert uncertain.json()["original_verdict"] == "FAIL"
    assert uncertain.json()["effective_verdict"] == "INCONCLUSIVE"
    assert uncertain.json()["review_round"] == 3

    evaluation = client.get(f"/v1/case-executions/{execution_id}/evaluation")
    assert evaluation.status_code == 200, evaluation.text
    payload = evaluation.json()
    assert payload["automatic_outcome"] == "FAIL"
    assert payload["automatic_verdict"] == "FAIL"
    assert payload["effective_verdict"] == "INCONCLUSIVE"
    assert [row["decision"] for row in payload["human_reviews"]] == [
        "AGREE",
        "OVERRIDE_PASS",
        "UNCERTAIN",
    ]
    assert all(row["original_verdict"] == "FAIL" for row in payload["human_reviews"])
    assert all(
        row["original_result"]["case_outcome"] == "FAIL"
        for row in payload["human_reviews"]
    )

    with SessionLocal() as session:
        execution = session.get(CaseExecution, execution_id)
        reviews = list(
            session.scalars(
                select(HumanReview)
                .where(HumanReview.case_execution_id == execution_id)
                .order_by(HumanReview.review_round)
            )
        )
        audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.entity_type == "human_review",
                    AuditLog.action == "human_review.created",
                )
            )
        )
        events = list(
            session.scalars(
                select(RunEvent).where(
                    RunEvent.run_id == run_id,
                    RunEvent.event_type == "human_review.created",
                )
            )
        )
        stored_keys = list(
            session.scalars(
                select(ApiIdempotencyKey).where(
                    ApiIdempotencyKey.route_key == f"POST {route}"
                )
            )
        )
        assert execution is not None
        assert execution.processing_state == "TERMINAL"
        assert execution.outcome == "FAIL"
        assert [row.decision for row in reviews] == [
            "AGREE",
            "OVERRIDE_PASS",
            "UNCERTAIN",
        ]
        assert len(audits) == 3
        assert len(events) == 3
        assert len(stored_keys) == 3
        first_review_id = reviews[0].id

    # The append-only database guard protects both the original snapshot and
    # the human decision. A correction must be a new review round.
    with pytest.raises(IntegrityError):
        with SessionLocal.begin() as session:
            session.execute(
                text(
                    "UPDATE human_reviews SET decision = 'OVERRIDE_PASS' "
                    "WHERE id = :review_id"
                ),
                {"review_id": first_review_id},
            )

    with SessionLocal() as session:
        review = session.get(HumanReview, first_review_id)
        execution = session.get(CaseExecution, execution_id)
        assert review is not None and review.decision == "AGREE"
        assert review.original_verdict == "FAIL"
        assert execution is not None and execution.outcome == "FAIL"


def test_review_committed_first_is_frozen_into_aggregation_and_only_replays_afterward(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agentproof.application.day5_processors as day5_module

    run_id, execution_id, outcome, settings = _prepare_aggregate_ready_run(
        client,
        artifact_root=tmp_path,
        idempotency_key="review-first-run",
    )
    decision = "OVERRIDE_FAIL" if outcome == "PASS" else "OVERRIDE_PASS"
    command = HumanReviewCreate(
        decision=decision,
        reason="Commit this review before aggregate_run freezes its input facts.",
    )
    route = f"/v1/case-executions/{execution_id}/reviews"
    headers = {
        "X-Actor-Id": "review-first-operator",
        "Idempotency-Key": "review-first-write",
    }
    aggregate_attempted = Event()
    aggregate_completed = Event()
    original_owned_job = day5_module._owned_job

    def observed_owned_job(session, *, job_id, owner):
        job = original_owned_job(session, job_id=job_id, owner=owner)
        if job.kind == "aggregate_run":
            aggregate_attempted.set()
        return job

    monkeypatch.setattr(day5_module, "_owned_job", observed_owned_job)

    review_session = SessionLocal()
    review_transaction = review_session.begin()
    try:
        created = create_human_review(
            review_session,
            execution_id=execution_id,
            command=command,
            idempotency_key=headers["Idempotency-Key"],
            operator_id=headers["X-Actor-Id"],
            request_id="review-first-request",
        )

        def aggregate() -> bool:
            try:
                return asyncio.run(
                    process_one_day5_job(
                        owner="review-first-aggregate-worker",
                        settings=settings,
                    )
                )
            finally:
                aggregate_completed.set()

        with ThreadPoolExecutor(max_workers=1) as executor:
            aggregate_future = executor.submit(aggregate)
            assert aggregate_attempted.wait(timeout=10)
            assert not aggregate_completed.wait(timeout=0.2)
            review_transaction.commit()
            assert aggregate_future.result(timeout=20) is True
    finally:
        if review_transaction.is_active:
            review_transaction.rollback()
        review_session.close()

    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        assert run is not None and run.state == "REPORTING"
        aggregation = dict(run.summary)["day5_aggregation"]
        counts = aggregation["counts"]
        if outcome == "PASS":
            assert counts["automatic_pass_cases"] == 1
            assert counts["effective_failed_cases"] == 1
            assert counts["effective_passed_cases"] == 0
        else:
            assert counts["automatic_fail_cases"] == 1
            assert counts["effective_passed_cases"] == 1
            assert counts["effective_failed_cases"] == 0

    body = command.model_dump(mode="json", exclude_none=True)
    replay = client.post(route, headers=headers, json=body)
    assert replay.status_code == 201, replay.text
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json()["id"] == created.response["id"]
    assert replay.json()["decision"] == created.response["decision"]
    assert replay.json()["review_round"] == created.response["review_round"]

    before_late_reviews = _review_write_counts(run_id, execution_id)
    assert before_late_reviews == {
        "reviews": 1,
        "audits": 1,
        "events": 1,
        "idempotency_keys": 1,
    }
    after_aggregation = client.post(
        route,
        headers={**headers, "Idempotency-Key": "review-after-aggregation"},
        json=body,
    )
    assert after_aggregation.status_code == 201, after_aggregation.text
    assert after_aggregation.json()["review_round"] == 2
    after_aggregation_counts = _review_write_counts(run_id, execution_id)
    assert after_aggregation_counts == {
        "reviews": 2,
        "audits": 2,
        "events": 2,
        "idempotency_keys": 2,
    }
    changed_old_key = client.post(
        route,
        headers=headers,
        json={**body, "decision": "AGREE"},
    )
    assert changed_old_key.status_code == 409, changed_old_key.text
    assert "different body" in changed_old_key.json()["detail"]
    assert _review_write_counts(run_id, execution_id) == after_aggregation_counts

    _finish_report(run_id, settings, owner="review-first-render")
    completed = client.post(
        route,
        headers={**headers, "Idempotency-Key": "review-after-completion"},
        json=body,
    )
    assert completed.status_code == 201, completed.text
    assert completed.json()["review_round"] == 3
    assert _review_write_counts(run_id, execution_id) == {
        "reviews": 3,
        "audits": 3,
        "events": 3,
        "idempotency_keys": 3,
    }


def test_aggregation_committed_first_keeps_late_review_out_of_frozen_gate(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agentproof.api.routes.evaluations as evaluation_routes
    import agentproof.application.day5_processors as day5_module

    run_id, execution_id, outcome, settings = _prepare_aggregate_ready_run(
        client,
        artifact_root=tmp_path,
        idempotency_key="aggregation-first-run",
    )
    route = f"/v1/case-executions/{execution_id}/reviews"
    body = {
        "decision": "OVERRIDE_FAIL" if outcome == "PASS" else "OVERRIDE_PASS",
        "reason": "This review starts only after aggregation owns the Run lock.",
    }
    headers = {
        "X-Actor-Id": "aggregation-first-operator",
        "Idempotency-Key": "aggregation-first-review",
    }
    aggregation_has_run_lock = Event()
    release_aggregation = Event()
    review_entered = Event()
    review_completed = Event()
    original_gate_case_facts = day5_module._gate_case_facts
    original_create_review = evaluation_routes.create_human_review

    def paused_gate_case_facts(session, run):
        aggregation_has_run_lock.set()
        assert release_aggregation.wait(timeout=10)
        return original_gate_case_facts(session, run)

    def observed_create_review(*args, **kwargs):
        review_entered.set()
        try:
            return original_create_review(*args, **kwargs)
        finally:
            review_completed.set()

    monkeypatch.setattr(day5_module, "_gate_case_facts", paused_gate_case_facts)
    monkeypatch.setattr(
        evaluation_routes,
        "create_human_review",
        observed_create_review,
    )

    def aggregate() -> bool:
        return asyncio.run(
            process_one_day5_job(
                owner="aggregation-first-worker",
                settings=settings,
            )
        )

    def post_review():
        return client.post(route, headers=headers, json=body)

    with ThreadPoolExecutor(max_workers=2) as executor:
        aggregate_future = executor.submit(aggregate)
        assert aggregation_has_run_lock.wait(timeout=10)
        review_future = executor.submit(post_review)
        try:
            assert review_entered.wait(timeout=10)
            assert not review_completed.wait(timeout=0.2)
        finally:
            release_aggregation.set()
        assert aggregate_future.result(timeout=20) is True
        created = review_future.result(timeout=20)

    assert created.status_code == 201, created.text
    assert _review_write_counts(run_id, execution_id) == {
        "reviews": 1,
        "audits": 1,
        "events": 1,
        "idempotency_keys": 1,
    }
    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        assert run is not None
        counts = dict(run.summary)["day5_aggregation"]["counts"]
        if outcome == "PASS":
            assert counts["effective_passed_cases"] == 1
            assert counts["effective_failed_cases"] == 0
        else:
            assert counts["effective_passed_cases"] == 0
            assert counts["effective_failed_cases"] == 1
