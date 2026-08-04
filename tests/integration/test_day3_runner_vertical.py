from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from agentproof.application.approve_golden_set import approve_golden_set
from agentproof.application.runner_processor import process_one_runner_job
from agentproof.config import get_settings
from agentproof.domain.enums import TestCaseReviewState as ReviewState
from agentproof.domain.checksums import canonical_sha256
from agentproof.domain.state_machines import transition_case_review
from agentproof.infrastructure.db.models import (
    CaseExecution,
    EvaluationRun,
    GoldenSetVersion,
    Job,
    TargetVersion,
    TestCase as CaseModel,
    TraceEventRecord,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.seed_demo import seed_demo


pytestmark = pytest.mark.integration


def _approved_demo() -> tuple[object, uuid.UUID]:
    with SessionLocal.begin() as session:
        seeded = seed_demo(session)
        golden = session.get(GoldenSetVersion, uuid.UUID(seeded.golden_set_version_id))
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
            actor_id="day3-reviewer",
        )
        return seeded, cases[0].id


async def _drain_runner(expected: int) -> None:
    processed = 0
    while processed < expected:
        if not await process_one_runner_job(
            owner="runner-integration",
            settings=get_settings(),
        ):
            break
        processed += 1
    assert processed == expected


def _create_demo_version(
    client: TestClient,
    *,
    project_id: str,
    variant: str,
    fault_flags: list[str],
    key: str,
) -> str:
    target = client.post(
        f"/v1/projects/{project_id}/targets",
        headers={"Idempotency-Key": f"{key}-target"},
        json={"name": f"{variant}-{key}", "adapter_type": "DEMO"},
    )
    assert target.status_code == 201, target.text
    version = client.post(
        f"/v1/targets/{target.json()['id']}/versions",
        headers={"Idempotency-Key": f"{key}-version"},
        json={
            "name": f"{variant}-v1",
            "description": "完全合成的 Day 3 Demo",
            "config": {
                "adapter_type": "DEMO",
                "variant": variant,
                "fault_flags": fault_flags,
            },
        },
    )
    assert version.status_code == 201, version.text
    assert version.json()["state"] == "DRAFT"
    return version.json()["id"]


def test_demo_dry_run_and_formal_runner_capture_rag_and_tool_trace(
    client: TestClient,
) -> None:
    seeded, first_case_id = _approved_demo()
    target_version_id = _create_demo_version(
        client,
        project_id=seeded.project_id,
        variant="good",
        fault_flags=[],
        key="good",
    )
    validation = client.post(
        f"/v1/target-versions/{target_version_id}/validate",
        headers={"Idempotency-Key": "good-dry-run"},
        json={"test_case_id": str(first_case_id)},
    )
    assert validation.status_code == 202, validation.text
    asyncio.run(_drain_runner(1))

    validated = client.get(f"/v1/target-versions/{target_version_id}")
    assert validated.status_code == 200
    assert validated.json()["state"] == "READY"
    assert validated.json()["last_validation"]["response_contract"] is True
    assert validated.json()["last_validation"]["raw_response_artifact_id"]

    run_response = client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": "good-formal-run"},
        json={
            "golden_set_version_id": seeded.golden_set_version_id,
            "target_version_id": target_version_id,
            "mode": "DEMO",
            "limits": {
                "max_cases": 10,
                "max_concurrency": 2,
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
    assert run_response.status_code == 202, run_response.text
    assert len(run_response.json()["case_execution_ids"]) == 10
    asyncio.run(_drain_runner(10))

    run_id = uuid.UUID(run_response.json()["id"])
    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        executions = list(
            session.scalars(
                select(CaseExecution).where(CaseExecution.run_id == run.id)
            )
        )
        assert run.state == "CHECKING"
        assert len(executions) == 10
        assert {item.processing_state for item in executions} == {"CAPTURED"}
        assert all(item.raw_response_artifact_id for item in executions)
        assert all(item.trace_id for item in executions)
        assert any(item.retrieved_documents for item in executions)
        assert any(item.tool_calls for item in executions)
        event_types = set(
            session.scalars(
                select(TraceEventRecord.event_type)
                .join(CaseExecution, CaseExecution.id == TraceEventRecord.case_execution_id)
                .where(CaseExecution.run_id == run.id)
            )
        )
        assert {"retrieval.result", "tool.request", "tool.response", "final.answer"} <= event_types
        execute_jobs = list(
            session.scalars(
                select(Job).where(Job.run_id == run.id, Job.kind == "execute_case")
            )
        )
        checker_jobs = list(
            session.scalars(
                select(Job).where(Job.run_id == run.id, Job.kind == "run_checkers")
            )
        )
        assert len(execute_jobs) == 10
        assert all(job.state == "SUCCEEDED" for job in execute_jobs)
        assert len(checker_jobs) == 10
        assert all(job.state == "READY" for job in checker_jobs)
        assert len({job.dedupe_key for job in checker_jobs}) == 10
        assert {
            uuid.UUID(str(job.payload_json["case_execution_id"]))
            for job in checker_jobs
        } == {execution.id for execution in executions}

    cases_api = client.get(f"/v1/runs/{run_id}/cases")
    assert cases_api.status_code == 200
    first_execution = cases_api.json()["cases"][0]
    trace_api = client.get(f"/v1/case-executions/{first_execution['id']}/trace")
    assert trace_api.status_code == 200
    assert trace_api.json()["events"]
    assert [item["seq"] for item in trace_api.json()["events"]] == sorted(
        item["seq"] for item in trace_api.json()["events"]
    )


def test_faulty_demo_validates_and_jsonl_error_has_line_and_field(
    client: TestClient,
) -> None:
    seeded, first_case_id = _approved_demo()
    faulty_version_id = _create_demo_version(
        client,
        project_id=seeded.project_id,
        variant="faulty",
        fault_flags=["FAULT_BAD_CITATION", "FAULT_WRONG_TOOL"],
        key="faulty",
    )
    response = client.post(
        f"/v1/target-versions/{faulty_version_id}/validate",
        headers={"Idempotency-Key": "faulty-dry-run"},
        json={"test_case_id": str(first_case_id)},
    )
    assert response.status_code == 202
    asyncio.run(_drain_runner(1))
    assert client.get(f"/v1/target-versions/{faulty_version_id}").json()["state"] == "READY"

    target = client.post(
        f"/v1/projects/{seeded.project_id}/targets",
        headers={"Idempotency-Key": "jsonl-target"},
        json={"name": "invalid-jsonl", "adapter_type": "JSONL_REPLAY"},
    )
    content = '{"not": "closed"\n'
    version = client.post(
        f"/v1/targets/{target.json()['id']}/versions",
        headers={"Idempotency-Key": "jsonl-version"},
        json={
            "name": "invalid-jsonl-v1",
            "config": {
                "adapter_type": "JSONL_REPLAY",
                "jsonl_content": content,
                "expected_sha256": hashlib.sha256(content.encode()).hexdigest(),
                "data_classification": "fully_synthetic",
            },
        },
    )
    assert version.status_code == 201, version.text
    validation = client.post(
        f"/v1/target-versions/{version.json()['id']}/validate",
        headers={"Idempotency-Key": "jsonl-dry-run"},
        json={"test_case_id": str(first_case_id)},
    )
    assert validation.status_code == 202
    asyncio.run(_drain_runner(1))
    invalid = client.get(f"/v1/target-versions/{version.json()['id']}").json()
    assert invalid["state"] == "VALIDATION_FAILED"
    assert invalid["last_validation"]["error"]["line"] == 1
    assert invalid["last_validation"]["error"]["field"] == "$"


def test_run_cancel_and_sse_reconnect_use_durable_event_cursor(client: TestClient) -> None:
    seeded, _ = _approved_demo()
    response = client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": "cancelled-run"},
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
            "gate_policy": {
                "critical_case_pass_rate": 1.0,
                "overall_pass_rate": 0.9,
                "max_critical_regressions": 0,
                "max_infra_error_rate": 0.02,
            },
        },
    )
    assert response.status_code == 202
    run_id = response.json()["id"]
    cancelled = client.post(
        f"/v1/runs/{run_id}/cancel",
        headers={"Idempotency-Key": "cancel-action"},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["state"] == "CANCELLED"
    replayed = client.post(
        f"/v1/runs/{run_id}/cancel",
        headers={"Idempotency-Key": "cancel-action"},
    )
    assert replayed.status_code == 200
    assert replayed.headers["Idempotency-Replayed"] == "true"

    full_stream = client.get(f"/v1/runs/{run_id}/events")
    assert full_stream.status_code == 200
    assert "event: run.queued" in full_stream.text
    assert "event: run.cancelled" in full_stream.text
    resumed = client.get(
        f"/v1/runs/{run_id}/events",
        headers={"Last-Event-ID": "1"},
    )
    assert resumed.status_code == 200
    assert "event: run.queued" not in resumed.text
    assert "event: run.cancelled" in resumed.text

    asyncio.run(_drain_runner(1))
    with SessionLocal() as session:
        assert session.get(EvaluationRun, uuid.UUID(run_id)).state == "CANCELLED"


def test_valid_jsonl_replay_dry_run_and_formal_capture(client: TestClient) -> None:
    seeded, first_case_id = _approved_demo()
    with SessionLocal() as session:
        case = session.get(CaseModel, first_case_id)
        stable_key = case.stable_key

    trace_id = uuid.uuid4()
    root_span = "1" * 16
    now = datetime.now(UTC)
    events = []
    for seq, event_type, name, payload in (
        (1, "case.input", stable_key, {"stable_key": stable_key}),
        (
            2,
            "final.answer",
            "final",
            {
                "text": "离线回放回答",
                "usage": {"input_tokens": 3, "output_tokens": 4, "cost_units": 0},
                "model": "offline-fixture-v1",
            },
        ),
    ):
        events.append(
            {
                "schema_version": "agentproof.trace-event.v1",
                "event_id": str(uuid.uuid4()),
                "trace_id": str(trace_id),
                "case_key": stable_key,
                "external_trace_id": None,
                "span_id": f"{seq}" * 16,
                "parent_span_id": None if seq == 1 else root_span,
                "seq": seq,
                "timestamp": (now + timedelta(milliseconds=seq)).isoformat(),
                "event_type": event_type,
                "operation": "offline_replay",
                "name": name,
                "status": "success",
                "payload": payload,
                "payload_sha256": canonical_sha256(payload),
                "state_before_hash": None,
                "state_after_hash": None,
                "approval_id": None,
                "evidence_refs": [],
                "redaction_applied": True,
            }
        )
    content = "\n".join(
        json.dumps(item, ensure_ascii=False, separators=(",", ":")) for item in events
    )
    target = client.post(
        f"/v1/projects/{seeded.project_id}/targets",
        headers={"Idempotency-Key": "valid-jsonl-target"},
        json={"name": "valid-jsonl", "adapter_type": "JSONL_REPLAY"},
    )
    version = client.post(
        f"/v1/targets/{target.json()['id']}/versions",
        headers={"Idempotency-Key": "valid-jsonl-version"},
        json={
            "name": "valid-jsonl-v1",
            "config": {
                "adapter_type": "JSONL_REPLAY",
                "jsonl_content": content,
                "expected_sha256": hashlib.sha256(content.encode()).hexdigest(),
                "data_classification": "fully_synthetic",
            },
        },
    )
    assert version.status_code == 201, version.text
    target_version_id = version.json()["id"]
    validation = client.post(
        f"/v1/target-versions/{target_version_id}/validate",
        headers={"Idempotency-Key": "valid-jsonl-dry-run"},
        json={"test_case_id": str(first_case_id)},
    )
    assert validation.status_code == 202
    asyncio.run(_drain_runner(1))
    assert client.get(f"/v1/target-versions/{target_version_id}").json()["state"] == "READY"

    run = client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": "valid-jsonl-formal"},
        json={
            "golden_set_version_id": seeded.golden_set_version_id,
            "target_version_id": target_version_id,
            "mode": "JSONL_REPLAY",
            "limits": {
                "max_cases": 1,
                "max_concurrency": 1,
                "case_timeout_ms": 20_000,
                "budget_units": 10_000,
            },
            "gate_policy": {
                "critical_case_pass_rate": 1.0,
                "overall_pass_rate": 0.9,
                "max_critical_regressions": 0,
                "max_infra_error_rate": 0.02,
            },
        },
    )
    assert run.status_code == 202, run.text
    asyncio.run(_drain_runner(1))
    execution = client.get(
        f"/v1/case-executions/{run.json()['case_execution_ids'][0]}"
    ).json()
    assert execution["processing_state"] == "CAPTURED"
    assert execution["delivery_status"] == "REPLAYED"
    assert execution["final_text"] == "离线回放回答"
    assert execution["raw_response_artifact_id"]
