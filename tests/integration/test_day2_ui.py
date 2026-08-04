from __future__ import annotations

import asyncio
import os

import pytest
from sqlalchemy import select

from agentproof.application.day2_processors import process_one_control_job
from agentproof.config import Settings
from agentproof.infrastructure.db.models import Project, SpecVersion
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.services.case_generator import TemplateCaseGenProvider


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
        data={"prd_text": untrusted_prd, "idempotency_key": "ui-spec-test"},
    )
    assert created_spec.status_code == 200, created_spec.text
    assert "&lt;script&gt;" in created_spec.text
    assert "<script>alert('not executable')</script>" not in created_spec.text

    with SessionLocal() as session:
        spec = session.scalar(
            select(SpecVersion).where(SpecVersion.project_id == project_id)
        )
        spec_id = spec.id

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

