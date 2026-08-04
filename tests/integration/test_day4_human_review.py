from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from agentproof.application.approve_golden_set import approve_golden_set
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
    GoldenSetVersion,
    HumanReview,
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
