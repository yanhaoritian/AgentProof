from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from agentproof.api.routes.ui import _project_progress


NOW = datetime(2026, 8, 9, tzinfo=UTC)


def _row(**values):
    return SimpleNamespace(updated_at=NOW, **values)


@pytest.mark.parametrize(
    ("overrides", "expected_stage", "expected_label", "expected_url"),
    [
        ({}, "定义验收标准", "录入 Spec", "spec-versions/new"),
        (
            {"spec": _row(id=uuid.uuid4(), version_no=1, status="REVIEW_REQUIRED")},
            "定义验收标准",
            "确认能力与风险",
            "/ui/spec-versions/",
        ),
        (
            {"spec": _row(id=uuid.uuid4(), version_no=1, status="CONFIRMED")},
            "形成 Golden Set",
            "生成 Golden Set",
            "/ui/spec-versions/",
        ),
        (
            {
                "spec": _row(id=uuid.uuid4(), version_no=1, status="CONFIRMED"),
                "golden_set": _row(
                    id=uuid.uuid4(), version_no=1, state="REVIEW_REQUIRED"
                ),
            },
            "形成 Golden Set",
            "审核 Golden Set",
            "/ui/golden-set-versions/",
        ),
        (
            {
                "spec": _row(id=uuid.uuid4(), version_no=1, status="CONFIRMED"),
                "golden_set": _row(id=uuid.uuid4(), version_no=1, state="APPROVED"),
            },
            "准备待测应用",
            "配置待测应用",
            "/targets",
        ),
        (
            {
                "spec": _row(
                    id=uuid.uuid4(),
                    version_no=1,
                    status="CONFIRMED",
                    input_metadata={"target_source": "http_allowlisted"},
                ),
                "golden_set": _row(id=uuid.uuid4(), version_no=1, state="APPROVED"),
            },
            "准备待测应用",
            "快速接入 Agent",
            "/quick-connect",
        ),
        (
            {
                "spec": _row(id=uuid.uuid4(), version_no=1, status="CONFIRMED"),
                "golden_set": _row(id=uuid.uuid4(), version_no=1, state="APPROVED"),
                "targets": [_row(id=uuid.uuid4())],
                "target_versions": [_row(id=uuid.uuid4(), state="READY")],
            },
            "运行评测",
            "创建评测 Run",
            "/runs",
        ),
        (
            {
                "spec": _row(id=uuid.uuid4(), version_no=1, status="CONFIRMED"),
                "golden_set": _row(id=uuid.uuid4(), version_no=1, state="APPROVED"),
                "targets": [_row(id=uuid.uuid4())],
                "target_versions": [_row(id=uuid.uuid4(), state="READY")],
                "run": _row(id=uuid.uuid4(), state="RUNNING"),
            },
            "运行评测",
            "查看运行进度",
            "/ui/runs/",
        ),
        (
            {
                "spec": _row(id=uuid.uuid4(), version_no=1, status="CONFIRMED"),
                "golden_set": _row(id=uuid.uuid4(), version_no=1, state="APPROVED"),
                "targets": [_row(id=uuid.uuid4())],
                "target_versions": [_row(id=uuid.uuid4(), state="READY")],
                "run": _row(id=uuid.uuid4(), state="COMPLETED"),
                "report": _row(id=uuid.uuid4(), decision="GO"),
            },
            "查看评测报告",
            "查看最新报告",
            "/ui/reports/",
        ),
    ],
)
def test_project_progress_returns_one_deterministic_resume_action(
    overrides,
    expected_stage,
    expected_label,
    expected_url,
) -> None:
    project = _row(
        id=uuid.uuid4(),
        name="Synthetic project",
        description="fully synthetic",
        created_at=NOW,
    )
    inputs = {
        "spec": None,
        "golden_set": None,
        "targets": [],
        "target_versions": [],
        "run": None,
        "report": None,
    }
    inputs.update(overrides)

    progress = _project_progress(project, **inputs)

    assert progress["stage"] == expected_stage
    assert progress["continue_label"] == expected_label
    assert expected_url in progress["continue_url"]
    assert progress["last_activity_at"] == NOW.isoformat()
