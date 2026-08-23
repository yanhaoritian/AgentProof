from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from agentproof.application.approve_golden_set import approve_golden_set
from agentproof.domain.enums import TestCaseReviewState as CaseReviewState
from agentproof.domain.state_machines import transition_case_review
from agentproof.infrastructure.db.models import (
    GoldenSetVersion,
    Project,
    TestCase as CaseModel,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.seed_demo import seed_demo


pytestmark = pytest.mark.integration


def test_projects_index_lists_existing_project_and_resumes_missing_spec(client) -> None:
    created = client.post(
        "/ui/projects",
        data={
            "name": "Recoverable Synthetic Project",
            "description": "<script>window.projectRecoveryExecuted=true</script>",
            "application_purpose": "验证项目续接导航",
            "target_users": "虚构审核员",
            "core_tasks": "恢复未完成验收项目",
            "idempotency_key": "project-recovery-create",
        },
    )
    assert created.status_code == 200, created.text

    with SessionLocal() as session:
        project = session.scalar(
            select(Project).where(Project.name == "Recoverable Synthetic Project")
        )
        assert project is not None
        project_id = project.id

    index = client.get("/ui/projects")
    assert index.status_code == 200, index.text
    assert "最近项目" in index.text
    assert "Recoverable Synthetic Project" in index.text
    assert "<script>window.projectRecoveryExecuted=true</script>" not in index.text
    assert "&lt;script&gt;window.projectRecoveryExecuted=true&lt;/script&gt;" in index.text
    assert "当前阶段：</strong>定义验收标准" in index.text
    continue_url = f"/ui/projects/{project_id}/spec-versions/new"
    assert index.text.count(f'href="{continue_url}"') == 1
    assert "继续：录入 Spec" in index.text

    resumed = client.get(continue_url)
    assert resumed.status_code == 200, resumed.text
    assert "录入产品 Spec" in resumed.text
    assert f'action="/ui/projects/{project_id}/spec-versions"' in resumed.text


def test_approved_golden_set_links_directly_to_target_configuration(client) -> None:
    with SessionLocal.begin() as session:
        seeded = seed_demo(
            session,
            project_name=f"Approved recovery {uuid.uuid4().hex}",
        )
        golden_id = uuid.UUID(seeded.golden_set_version_id)
        golden = session.get(GoldenSetVersion, golden_id)
        assert golden is not None
        cases = list(
            session.scalars(
                select(CaseModel).where(CaseModel.golden_set_version_id == golden.id)
            )
        )
        for case in cases:
            case.review_status = transition_case_review(
                CaseReviewState(case.review_status),
                CaseReviewState.REVIEWED,
            ).value
        approve_golden_set(
            session,
            golden_set_version_id=golden.id,
            submitted_checksum=golden.checksum,
            actor_id="project-recovery-reviewer",
        )
        project_id = uuid.UUID(seeded.project_id)

    golden_page = client.get(f"/ui/golden-set-versions/{golden_id}")
    assert golden_page.status_code == 200, golden_page.text
    targets_url = f"/ui/projects/{project_id}/targets"
    assert f'href="{targets_url}"' in golden_page.text
    assert "下一步：配置待测应用" in golden_page.text

    index = client.get("/ui/projects")
    assert index.status_code == 200, index.text
    assert "当前阶段：</strong>运行评测" in index.text
    assert f'href="/ui/projects/{project_id}/runs"' in index.text
    assert "继续：创建评测 Run" in index.text
