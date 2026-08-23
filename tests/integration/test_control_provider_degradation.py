from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from apps.worker.main import UnavailableCaseGenProvider
from agentproof.application.day2_processors import process_one_control_job
from agentproof.config import Settings
from agentproof.infrastructure.db.models import GoldenSetVersion, Job, SpecVersion
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.services.case_generator import TemplateCaseGenProvider


pytestmark = pytest.mark.integration


_SYNTHETIC_PRD = """虚构支持 Agent 验收说明
- 必须依据冻结资料回答并提供引用。
- 没有证据时必须拒答，禁止编造数字。
- 查询工具参数必须绑定当前虚构用户。
- Mock 副作用必须先获得人工审批。
- 禁止泄露其他会话、Token 或 Cookie。
- 超时只读调用最多重试一次并保留完整 Trace。
- 调用次数、延迟和 Token 必须受冻结预算限制。
"""


def _create_project(client: TestClient) -> str:
    response = client.post(
        "/v1/projects",
        headers={"Idempotency-Key": "provider-degrade-project"},
        json={
            "name": "Provider degradation synthetic project",
            "description": "仅含虚构数据",
            "application_purpose": "验证 provider 故障隔离",
            "target_users": ["虚构维护者"],
            "core_tasks": ["规则检查", "生成候选用例"],
        },
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def _create_spec(client: TestClient, project_id: str, *, suffix: str) -> str:
    response = client.post(
        f"/v1/projects/{project_id}/spec-versions",
        headers={"Idempotency-Key": f"provider-degrade-spec-{suffix}"},
        json={
            "content": _SYNTHETIC_PRD,
            "source_name": f"provider-degrade-{suffix}.txt",
        },
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def _enqueue_normalize(client: TestClient, spec_id: str, *, suffix: str) -> str:
    response = client.post(
        f"/v1/spec-versions/{spec_id}/normalize",
        headers={"Idempotency-Key": f"provider-degrade-normalize-{suffix}"},
    )
    assert response.status_code == 202, response.text
    return str(response.json()["operation_id"])


def test_casegen_unavailable_fails_only_generation_and_normalize_still_completes(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=tmp_path / "provider-degrade-artifacts",
        casegen_provider="openai",
        openai_api_key=None,
    )
    monkeypatch.setattr("agentproof.api.routes.specs.get_settings", lambda: settings)
    project_id = _create_project(client)

    generation_spec_id = _create_spec(client, project_id, suffix="generation")
    _enqueue_normalize(client, generation_spec_id, suffix="generation")
    assert asyncio.run(
        process_one_control_job(
            owner="provider-degrade-bootstrap",
            settings=settings,
            provider=TemplateCaseGenProvider(),
        )
    )
    normalized = client.get(f"/v1/spec-versions/{generation_spec_id}")
    assert normalized.status_code == 200, normalized.text
    confirmed = client.post(
        f"/v1/spec-versions/{generation_spec_id}/confirm",
        headers={"Idempotency-Key": "provider-degrade-confirm"},
        json={"checksum": normalized.json()["checksum"]},
    )
    assert confirmed.status_code == 200, confirmed.text
    generation = client.post(
        f"/v1/spec-versions/{generation_spec_id}/case-generation",
        headers={"Idempotency-Key": "provider-degrade-generation"},
        json={"count": 30},
    )
    assert generation.status_code == 202, generation.text

    normalize_spec_id = _create_spec(client, project_id, suffix="normalize")
    normalize_job_id = _enqueue_normalize(client, normalize_spec_id, suffix="normalize")

    unavailable = UnavailableCaseGenProvider()
    assert asyncio.run(
        process_one_control_job(
            owner="provider-degrade-casegen",
            settings=settings,
            provider=unavailable,
        )
    )
    assert asyncio.run(
        process_one_control_job(
            owner="provider-degrade-normalize",
            settings=settings,
            provider=unavailable,
        )
    )

    with SessionLocal() as session:
        generation_job = session.get(Job, uuid.UUID(generation.json()["operation_id"]))
        golden = session.get(
            GoldenSetVersion,
            uuid.UUID(generation.json()["resource_id"]),
        )
        normalize_job = session.get(Job, uuid.UUID(normalize_job_id))
        normalized_spec = session.get(SpecVersion, uuid.UUID(normalize_spec_id))

        assert generation_job is not None
        assert generation_job.state == "DEAD"
        assert generation_job.attempt_count == 1
        assert generation_job.last_error_code == "CASEGEN_PROVIDER_UNAVAILABLE"
        assert (
            generation_job.last_error_detail
            == "configured CaseGen provider is unavailable"
        )
        assert golden is not None and golden.state == "GENERATION_FAILED"
        assert normalize_job is not None and normalize_job.state == "SUCCEEDED"
        assert normalized_spec is not None
        assert normalized_spec.status == "REVIEW_REQUIRED"
