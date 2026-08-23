from __future__ import annotations

import asyncio
import os

import pytest
from sqlalchemy import select

from agentproof.application.day2_processors import process_one_control_job
from agentproof.config import Settings
from agentproof.domain.checksums import spec_content_checksum
from agentproof.infrastructure.db.models import Artifact, AuditLog, Project, SpecVersion
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.services.case_generator import TemplateCaseGenProvider


@pytest.mark.integration
def test_http_onboarding_defaults_and_persists_the_http_target_source(
    client, tmp_path, monkeypatch
) -> None:
    settings = Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=tmp_path / "http-onboarding-artifacts",
        casegen_provider="template",
    )
    monkeypatch.setattr("agentproof.api.routes.ui.get_settings", lambda: settings)

    created_project = client.post(
        "/ui/projects",
        data={
            "name": "HTTP onboarding synthetic project",
            "description": "只使用完全合成数据",
            "application_purpose": "验收白名单 HTTP 文本 Agent",
            "target_users": "虚构维护者",
            "core_tasks": "回答冻结测试问题",
            "flow": "http",
            "return_to": "quick-connect",
            "idempotency_key": "http-onboarding-project-v1",
        },
    )

    assert created_project.status_code == 200, created_project.text
    assert 'value="http_allowlisted" checked' in created_project.text
    assert 'value="demo" checked' not in created_project.text
    assert 'name="flow" value="http"' in created_project.text
    assert 'name="return_to" value="quick-connect"' in created_project.text

    with SessionLocal() as session:
        project = session.scalar(
            select(Project).where(Project.name == "HTTP onboarding synthetic project")
        )
        assert project is not None
        project_id = project.id

    created_spec = client.post(
        f"/ui/projects/{project_id}/spec-versions",
        data={
            "prd_text": "仅允许白名单测试环境；证据不足时拒答；不得读取真实用户数据。",
            "quality_dimensions": ["task_understanding"],
            "target_source": "http_allowlisted",
            "flow": "http",
            "return_to": "quick-connect",
            "idempotency_key": "http-onboarding-spec-v1",
        },
    )

    assert created_spec.status_code == 200, created_spec.text
    assert 'value="http_allowlisted" checked disabled' in created_spec.text
    assert 'name="flow" value="http"' in created_spec.text
    assert 'name="return_to" value="quick-connect"' in created_spec.text

    with SessionLocal() as session:
        spec = session.scalar(
            select(SpecVersion).where(SpecVersion.project_id == project_id)
        )
        assert spec is not None
        assert spec.input_metadata["target_source"] == "http_allowlisted"


@pytest.mark.integration
def test_ui_creates_and_restores_spec_with_escaped_untrusted_text(
    client, tmp_path, monkeypatch
) -> None:
    settings = Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=tmp_path / "ui-artifacts",
        casegen_provider="template",
    )
    monkeypatch.setattr("agentproof.api.routes.ui.get_settings", lambda: settings)

    landing = client.get("/")
    assert landing.status_code == 200
    assert "AgentProof" in landing.text
    assert "创建评测项目" in landing.text

    created_project = client.post(
        "/ui/projects",
        data={
            "name": "UI Synthetic Project",
            "description": "只使用虚构数据",
            "application_purpose": "验证 UI Human Gate",
            "target_users": "虚构审核员",
            "core_tasks": "只读回答\nMock 审批工具",
            "idempotency_key": "ui-project-test",
        },
    )
    assert created_project.status_code == 200, created_project.text
    assert "录入产品 Spec" in created_project.text
    assert "请先保存草稿；保存后才能提取能力与风险。" in created_project.text
    assert "保存草稿" in created_project.text
    assert "提取能力与风险</span>" not in created_project.text
    assert "/ui/spec-versions//normalize" not in created_project.text

    with SessionLocal() as session:
        project = session.scalar(select(Project).where(Project.name == "UI Synthetic Project"))
        project_id = project.id

    untrusted_prd = """目标用户：虚构审核员
必须使用冻结资料与引用；无证据时拒答。
工具参数绑定当前用户，副作用前必须审批。
不得泄露 Token、Cookie 或其他会话数据。
超时最多重试一次并保留 Trace。
预算与调用次数必须受限。
<script>alert('not executable')</script>
"""
    created_spec = client.post(
        f"/ui/projects/{project_id}/spec-versions",
        data={
            "prd_text": untrusted_prd,
            "quality_dimensions": ["approval_security", "task_understanding"],
            "target_source": "jsonl",
            "idempotency_key": "ui-spec-test",
        },
    )
    assert created_spec.status_code == 200, created_spec.text
    assert "&lt;script&gt;" in created_spec.text
    assert "<script>alert('not executable')</script>" not in created_spec.text
    assert 'value="task_understanding" checked' in created_spec.text
    assert 'value="approval_security" checked' in created_spec.text
    assert 'value="jsonl" checked' in created_spec.text
    assert 'value="task_understanding" checked disabled' in created_spec.text
    assert 'value="approval_security" checked disabled' in created_spec.text
    assert 'value="jsonl" checked disabled' in created_spec.text
    assert "Spec 输入已版本化冻结" in created_spec.text
    assert "readonly" in created_spec.text
    assert "保存草稿" not in created_spec.text
    assert "提取能力与风险" in created_spec.text

    with SessionLocal() as session:
        spec = session.scalar(
            select(SpecVersion).where(SpecVersion.project_id == project_id)
        )
        artifact = session.get(Artifact, spec.raw_artifact_id)
        audit = session.scalar(
            select(AuditLog).where(
                AuditLog.entity_id == spec.id,
                AuditLog.action == "spec_version.created",
            )
        )
        spec_id = spec.id
        expected_metadata = {
            "quality_dimensions": ["task_understanding", "approval_security"],
            "target_source": "jsonl",
        }
        assert spec.input_metadata == expected_metadata
        assert spec.checksum == spec_content_checksum(
            spec.structured_spec,
            [],
            raw_artifact_sha256=artifact.sha256,
            input_metadata=expected_metadata,
        )
        assert audit.details["input_metadata"] == expected_metadata
        assert audit.details["checksum"] == spec.checksum

    api_payload = client.get(f"/v1/spec-versions/{spec_id}").json()
    assert api_payload["input_metadata"] == expected_metadata

    queued = client.post(
        f"/ui/spec-versions/{spec_id}/normalize",
        data={"idempotency_key": "ui-normalize-test"},
        headers={"HX-Request": "true"},
    )
    assert queued.status_code == 200, queued.text
    assert "正在提取" in queued.text
    assert asyncio.run(
        process_one_control_job(
            owner="ui-integration-worker",
            settings=settings,
            provider=TemplateCaseGenProvider(),
        )
    )

    restored = client.get(f"/ui/spec-versions/{spec_id}")
    assert restored.status_code == 200
    assert "待人工确认" in restored.text
    assert "CAP-" in restored.text
    assert "&lt;script&gt;" in restored.text
    assert 'value="task_understanding" checked' in restored.text
    assert 'value="approval_security" checked' in restored.text
    assert 'value="jsonl" checked' in restored.text
    assert 'value="task_understanding" checked disabled' in restored.text
    assert 'value="approval_security" checked disabled' in restored.text
    assert 'value="jsonl" checked disabled' in restored.text
    assert "Spec 输入已版本化冻结" in restored.text
    assert "保存草稿" not in restored.text

    # The migration deliberately preserves pre-metadata rows as an empty
    # object.  Neither the API nor UI may reinterpret that absence as a Demo
    # selection the user never made.
    with SessionLocal.begin() as session:
        legacy_spec = session.get(SpecVersion, spec_id)
        legacy_spec.input_metadata = {}

    legacy_api_payload = client.get(f"/v1/spec-versions/{spec_id}").json()
    assert legacy_api_payload["input_metadata"] == {
        "quality_dimensions": [],
        "target_source": None,
    }
    legacy_page = client.get(f"/ui/spec-versions/{spec_id}")
    assert legacy_page.status_code == 200
    assert "该历史版本未记录目标来源" in legacy_page.text
    assert 'value="demo" checked' not in legacy_page.text
