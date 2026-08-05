from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from agentproof.application.approve_golden_set import approve_golden_set
from agentproof.application.runner_processor import process_one_runner_job
from agentproof.config import get_settings
from agentproof.domain.enums import TestCaseReviewState as ReviewState
from agentproof.domain.state_machines import transition_case_review
from agentproof.infrastructure.db.models import (
    CaseExecution,
    GoldenSetVersion,
    TestCase as CaseModel,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.seed_demo import seed_demo


pytestmark = pytest.mark.integration


def _approved_demo() -> tuple[object, uuid.UUID]:
    with SessionLocal.begin() as session:
        seeded = seed_demo(session, actor_id="synthetic-http-seed")
        golden = session.get(
            GoldenSetVersion,
            uuid.UUID(seeded.golden_set_version_id),
        )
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
                ReviewState(case.review_status),
                ReviewState.REVIEWED,
            ).value
        approve_golden_set(
            session,
            golden_set_version_id=golden.id,
            submitted_checksum=golden.checksum,
            actor_id="synthetic-http-human-reviewer",
        )
        return seeded, cases[0].id


async def _run_one_runner_job(owner: str) -> None:
    processed = await process_one_runner_job(
        owner=owner,
        settings=get_settings(),
    )
    assert processed is True


def test_allowlisted_synthetic_http_target_dry_run_and_formal_capture(
    client: TestClient,
) -> None:
    target_url = os.environ.get("AGENTPROOF_DEMO_HTTP_TARGET_URL")
    if not target_url:
        pytest.skip("bundled HTTP Target is available inside the Compose network")
    seeded, first_case_id = _approved_demo()

    target = client.post(
        f"/v1/projects/{seeded.project_id}/targets",
        headers={"Idempotency-Key": "synthetic-http-target-create-v1"},
        json={
            "name": "demo_http_target_read_only",
            "adapter_type": "GENERIC_HTTP",
        },
    )
    assert target.status_code == 201, target.text
    version = client.post(
        f"/v1/targets/{target.json()['id']}/versions",
        headers={"Idempotency-Key": "synthetic-http-version-create-v1"},
        json={
            "name": "demo-http-target-v1",
            "description": "完全合成、只读、无密钥的内置 HTTP Target",
            "model_name": "agentproof-synthetic-http-target-v1",
            "data_version": "fully-synthetic-v1",
            "config": {
                "adapter_type": "GENERIC_HTTP",
                "url": target_url,
                "method": "POST",
                "preset": "agentproof_canonical",
                "headers": {
                    "X-AgentProof-Data-Classification": "fully_synthetic"
                },
                "supports_idempotency": True,
                "declared_read_only": True,
                "test_environment": True,
            },
        },
    )
    assert version.status_code == 201, version.text
    version_body = version.json()
    assert version_body["state"] == "DRAFT"
    assert version_body["secret_configured"] is False
    assert version_body["config"]["validated_host"] == "demo-http-target"
    assert version_body["config"]["validated_port"] == 8081
    assert version_body["config"]["resolved_addresses_at_save"]

    validation = client.post(
        f"/v1/target-versions/{version_body['id']}/validate",
        headers={"Idempotency-Key": "synthetic-http-dry-run-v1"},
        json={"test_case_id": str(first_case_id)},
    )
    assert validation.status_code == 202, validation.text
    asyncio.run(_run_one_runner_job("synthetic-http-dry-run-worker"))

    ready = client.get(f"/v1/target-versions/{version_body['id']}")
    assert ready.status_code == 200
    ready_body = ready.json()
    assert ready_body["state"] == "READY"
    assert ready_body["last_validation"]["connectivity"] == "SUCCEEDED"
    assert ready_body["last_validation"]["response_contract"] is True
    assert ready_body["last_validation"]["read_only_or_mock"] is True
    assert ready_body["last_validation"]["http_status"] == 200
    assert (
        ready_body["last_validation"]["sample"]["final_text"]
        == "内置合成 HTTP Target 已完成只读验收请求；未访问外部系统或生产数据。"
    )

    run = client.post(
        f"/v1/projects/{seeded.project_id}/runs",
        headers={"Idempotency-Key": "synthetic-http-formal-run-v1"},
        json={
            "golden_set_version_id": seeded.golden_set_version_id,
            "target_version_id": version_body["id"],
            "mode": "LIVE_HTTP",
            "enable_judge": False,
            "limits": {
                "max_cases": 1,
                "max_concurrency": 1,
                "case_timeout_ms": 20_000,
                "budget_units": 10_000,
            },
        },
    )
    assert run.status_code == 202, run.text
    asyncio.run(_run_one_runner_job("synthetic-http-formal-worker"))

    with SessionLocal() as session:
        execution = session.get(
            CaseExecution,
            uuid.UUID(run.json()["case_execution_ids"][0]),
        )
        assert execution is not None
        assert execution.processing_state == "CAPTURED"
        assert execution.delivery_status == "DELIVERED"
        assert execution.http_status == 200
        assert execution.final_text == (
            "内置合成 HTTP Target 已完成只读验收请求；"
            "未访问外部系统或生产数据。"
        )
        assert execution.structured_output == {
            "terminal_state": "synthetic_read_only_complete",
            "data_classification": "fully_synthetic",
            "message_count": 1,
            "fixture_ref_count": 3,
        }
