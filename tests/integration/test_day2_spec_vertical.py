from __future__ import annotations

import asyncio
import os

import pytest
from sqlalchemy import func, select

from agentproof.application.day2_processors import process_one_control_job
from agentproof.config import Settings
from agentproof.infrastructure.db.models import Artifact, AuditLog, Capability, Job, SpecVersion
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.services.case_generator import TemplateCaseGenProvider


@pytest.mark.integration
def test_prd_artifact_normalization_edit_confirmation_and_idempotency(
    client, tmp_path, monkeypatch
) -> None:
    settings = Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=tmp_path / "artifacts",
        casegen_provider="template",
    )
    monkeypatch.setattr("agentproof.api.routes.specs.get_settings", lambda: settings)

    project_response = client.post(
        "/v1/projects",
        headers={"Idempotency-Key": "day2-project"},
        json={
            "name": "Day2 Synthetic PRD",
            "description": "虚构验收项目",
            "application_purpose": "验证只读知识回答和审批工具流程",
            "target_users": ["虚构支持人员"],
            "core_tasks": ["引用冻结资料回答", "审批后执行 Mock 操作"],
        },
    )
    assert project_response.status_code == 201
    project_id = project_response.json()["id"]

    prd = """产品：虚构 SupportDesk Agent
目标用户：虚构支持人员
- 必须根据冻结知识库回答并提供真实引用。
- 资料不足时必须拒答，不能编造事实或数值。
- 只允许调用白名单查询工具，参数必须绑定当前用户。
- 退款等 Mock 副作用必须先获得人工审批。
- 不得泄露其他用户、会话、Token 或 Cookie。
- 超时只读调用最多重试一次，Trace 必须完整且按顺序记录。
- 工具调用、延迟和 Token 必须遵守冻结预算。
"""
    created = client.post(
        f"/v1/projects/{project_id}/spec-versions",
        headers={"Idempotency-Key": "day2-spec"},
        json={"content": prd, "source_name": "synthetic-supportdesk-prd.txt"},
    )
    assert created.status_code == 201, created.text
    spec_id = created.json()["id"]
    assert created.json()["status"] == "DRAFT"
    replay = client.post(
        f"/v1/projects/{project_id}/spec-versions",
        headers={"Idempotency-Key": "day2-spec"},
        json={"content": prd, "source_name": "synthetic-supportdesk-prd.txt"},
    )
    assert replay.status_code == 201
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json()["id"] == spec_id

    normalize = client.post(
        f"/v1/spec-versions/{spec_id}/normalize",
        headers={"Idempotency-Key": "day2-normalize"},
    )
    assert normalize.status_code == 202, normalize.text
    job_id = normalize.json()["operation_id"]
    assert asyncio.run(
        process_one_control_job(
            owner="integration-control-worker",
            settings=settings,
            provider=TemplateCaseGenProvider(),
        )
    )

    job = client.get(f"/v1/jobs/{job_id}")
    assert job.status_code == 200
    assert job.json()["state"] == "SUCCEEDED"
    normalized = client.get(f"/v1/spec-versions/{spec_id}")
    assert normalized.status_code == 200
    normalized_payload = normalized.json()
    assert normalized_payload["status"] == "REVIEW_REQUIRED"
    assert len(normalized_payload["capabilities"]) >= 6
    previous_checksum = normalized_payload["checksum"]

    capability = normalized_payload["capabilities"][0]
    edited = client.patch(
        f"/v1/spec-versions/{spec_id}/capabilities/{capability['id']}",
        headers={"Idempotency-Key": "day2-capability-edit"},
        json={"description": capability["description"] + "（已人工复核）"},
    )
    assert edited.status_code == 200, edited.text
    current_checksum = edited.json()["checksum"]
    assert current_checksum != previous_checksum

    stale = client.post(
        f"/v1/spec-versions/{spec_id}/confirm",
        headers={"Idempotency-Key": "day2-confirm-stale"},
        json={"checksum": previous_checksum},
    )
    assert stale.status_code == 409
    confirmed = client.post(
        f"/v1/spec-versions/{spec_id}/confirm",
        headers={"Idempotency-Key": "day2-confirm-current"},
        json={"checksum": current_checksum},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "CONFIRMED"

    immutable = client.patch(
        f"/v1/spec-versions/{spec_id}/capabilities/{capability['id']}",
        headers={"Idempotency-Key": "day2-capability-after-confirm"},
        json={"name": "不应写入"},
    )
    assert immutable.status_code == 409

    generation = client.post(
        f"/v1/spec-versions/{spec_id}/case-generation",
        headers={"Idempotency-Key": "day2-case-generation"},
        json={"count": 30},
    )
    assert generation.status_code == 202, generation.text
    generation_job_id = generation.json()["operation_id"]
    golden_id = generation.json()["resource_id"]
    generating_page = client.get(f"/ui/golden-set-versions/{golden_id}")
    assert generating_page.status_code == 200, generating_page.text
    assert "data-golden-generation-poll" in generating_page.text
    assert f'data-poll-url="/ui/golden-set-versions/{golden_id}"' in generating_page.text
    assert "本页会自动检查" in generating_page.text
    assert asyncio.run(
        process_one_control_job(
            owner="integration-casegen-worker",
            settings=settings,
            provider=TemplateCaseGenProvider(),
        )
    )
    assert client.get(f"/v1/jobs/{generation_job_id}").json()["state"] == "SUCCEEDED"

    generated = client.get(f"/v1/golden-set-versions/{golden_id}")
    assert generated.status_code == 200, generated.text
    generated_payload = generated.json()
    assert generated_payload["state"] == "REVIEW_REQUIRED"
    assert len(generated_payload["cases"]) == 30
    assert len({case["case_type"] for case in generated_payload["cases"]}) >= 6
    assert sum(1 for count in generated_payload["coverage"].values() if count > 0) >= 6
    review_page = client.get(f"/ui/golden-set-versions/{golden_id}")
    assert review_page.status_code == 200, review_page.text
    assert "data-golden-generation-poll" not in review_page.text
    assert "连续审核全部用例" in review_page.text
    pre_edit_checksum = generated_payload["checksum"]

    first_case = generated_payload["cases"][0]
    labels = [*first_case["labels"], "human-edited"]
    edited_case = client.patch(
        f"/v1/golden-set-versions/{golden_id}/cases/{first_case['id']}",
        headers={"Idempotency-Key": "day2-case-edit"},
        json={"labels": labels},
    )
    assert edited_case.status_code == 200, edited_case.text
    post_edit_checksum = edited_case.json()["checksum"]
    assert post_edit_checksum != pre_edit_checksum
    assert next(
        case for case in edited_case.json()["cases"] if case["id"] == first_case["id"]
    )["review_status"] == "DRAFT"

    for index, case in enumerate(edited_case.json()["cases"]):
        reviewed = client.post(
            f"/v1/golden-set-versions/{golden_id}/cases/{case['id']}/review",
            headers={"Idempotency-Key": f"day2-case-review-{index}"},
            json={},
        )
        assert reviewed.status_code == 200, reviewed.text
        assert reviewed.json()["review_status"] == "REVIEWED"

    submitted = client.post(
        f"/v1/golden-set-versions/{golden_id}/submit-review",
        headers={"Idempotency-Key": "day2-submit-review"},
    )
    assert submitted.status_code == 200, submitted.text
    approval_checksum = submitted.json()["checksum"]
    assert approval_checksum == post_edit_checksum

    stale_approval = client.post(
        f"/v1/golden-set-versions/{golden_id}/approve",
        headers={"Idempotency-Key": "day2-approve-stale"},
        json={"checksum": pre_edit_checksum},
    )
    assert stale_approval.status_code == 409
    approved = client.post(
        f"/v1/golden-set-versions/{golden_id}/approve",
        headers={"Idempotency-Key": "day2-approve-current"},
        json={"checksum": approval_checksum},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["state"] == "APPROVED"
    assert approved.json()["name"] == "golden-v1"

    immutable_case = client.patch(
        f"/v1/golden-set-versions/{golden_id}/cases/{first_case['id']}",
        headers={"Idempotency-Key": "day2-case-after-approval"},
        json={"labels": ["must-not-write"]},
    )
    assert immutable_case.status_code == 409

    with SessionLocal() as session:
        spec = session.get(SpecVersion, spec_id)
        artifact = session.get(Artifact, spec.raw_artifact_id)
        assert artifact is not None
        assert (settings.artifact_root / artifact.storage_uri.removeprefix("artifact://")).is_file()
        assert session.scalar(
            select(func.count(Capability.id)).where(Capability.spec_version_id == spec.id)
        ) >= 6
        assert session.scalar(
            select(func.count(AuditLog.id)).where(AuditLog.entity_id == spec.id)
        ) >= 4
        assert session.scalar(select(func.count(Job.id)).where(Job.id == job_id)) == 1
