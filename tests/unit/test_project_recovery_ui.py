from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from agentproof.api.routes.ui import _project_progress


NOW = datetime(2026, 8, 9, tzinfo=UTC)


def _row(**values):
    created_at = values.pop("created_at", NOW)
    updated_at = values.pop("updated_at", created_at)
    return SimpleNamespace(created_at=created_at, updated_at=updated_at, **values)


def _guided_version(*, status: str, created_at: datetime = NOW):
    version_id = uuid.uuid4()
    target_state = {
        "VALIDATING": "VALIDATING",
        "QUEUED": "READY",
        "FAILED": "VALIDATION_FAILED",
    }[status]
    return _row(
        id=version_id,
        state=target_state,
        created_at=created_at,
        last_validation={
            "schema_version": "agentproof.target-validation.v1",
            "guided_run": {
                "schema_version": "agentproof.guided-http-run-receipt.v1",
                "target_version_id": str(version_id),
                "status": status,
            },
        },
    )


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


@pytest.mark.parametrize(
    ("guided_status", "expected_stage", "expected_label"),
    [
        ("VALIDATING", "验证待测 Agent", "查看自动测试进度"),
        ("QUEUED", "启动评测", "查看自动测试进度"),
        ("FAILED", "修正接入配置", "查看失败原因并重试"),
    ],
)
def test_project_progress_resumes_latest_guided_http_attempt(
    guided_status: str,
    expected_stage: str,
    expected_label: str,
) -> None:
    project = _row(
        id=uuid.uuid4(),
        name="Synthetic HTTP project",
        description="fully synthetic",
    )
    spec = _row(
        id=uuid.uuid4(),
        version_no=1,
        status="CONFIRMED",
        input_metadata={"target_source": "http_allowlisted"},
    )
    golden = _row(id=uuid.uuid4(), version_no=1, state="APPROVED")
    version = _guided_version(status=guided_status)

    progress = _project_progress(
        project,
        spec=spec,
        golden_set=golden,
        targets=[_row(id=uuid.uuid4())],
        target_versions=[version],
        run=None,
        report=None,
    )

    assert progress["stage"] == expected_stage
    assert progress["continue_label"] == expected_label
    assert progress["continue_url"] == f"/ui/guided-http/{version.id}"


def test_new_guided_attempt_takes_precedence_over_older_completed_report() -> None:
    old_time = datetime(2026, 8, 8, tzinfo=UTC)
    project = _row(
        id=uuid.uuid4(),
        name="Synthetic HTTP project",
        description="fully synthetic",
    )
    spec = _row(
        id=uuid.uuid4(),
        version_no=1,
        status="CONFIRMED",
        input_metadata={"target_source": "http_allowlisted"},
    )
    golden = _row(id=uuid.uuid4(), version_no=1, state="APPROVED")
    version = _guided_version(status="VALIDATING", created_at=NOW)
    old_run = _row(id=uuid.uuid4(), state="COMPLETED", created_at=old_time)

    progress = _project_progress(
        project,
        spec=spec,
        golden_set=golden,
        targets=[_row(id=uuid.uuid4())],
        target_versions=[version],
        run=old_run,
        report=_row(id=uuid.uuid4(), decision="GO", created_at=old_time),
    )

    assert progress["continue_url"] == f"/ui/guided-http/{version.id}"
    assert progress["stage"] == "验证待测 Agent"


def test_new_formal_run_takes_precedence_over_persisted_guided_receipt() -> None:
    old_time = datetime(2026, 8, 8, tzinfo=UTC)
    project = _row(
        id=uuid.uuid4(),
        name="Synthetic HTTP project",
        description="fully synthetic",
    )
    spec = _row(
        id=uuid.uuid4(),
        version_no=1,
        status="CONFIRMED",
        input_metadata={"target_source": "http_allowlisted"},
    )
    golden = _row(id=uuid.uuid4(), version_no=1, state="APPROVED")
    version = _guided_version(status="QUEUED", created_at=old_time)
    new_run = _row(
        id=uuid.uuid4(),
        state="RUNNING",
        target_version_id=version.id,
        created_at=NOW,
    )

    progress = _project_progress(
        project,
        spec=spec,
        golden_set=golden,
        targets=[_row(id=uuid.uuid4())],
        target_versions=[version],
        run=new_run,
        report=None,
    )

    assert progress["continue_url"] == f"/ui/runs/{new_run.id}"
    assert progress["stage"] == "运行评测"


def test_active_guided_update_is_not_hidden_by_an_unrelated_newer_run() -> None:
    created = datetime(2026, 8, 7, tzinfo=UTC)
    other_run_time = datetime(2026, 8, 8, tzinfo=UTC)
    guided_update = datetime(2026, 8, 9, tzinfo=UTC)
    project = _row(
        id=uuid.uuid4(),
        name="Synthetic HTTP project",
        description="fully synthetic",
    )
    spec = _row(
        id=uuid.uuid4(),
        version_no=1,
        status="CONFIRMED",
        input_metadata={"target_source": "http_allowlisted"},
    )
    golden = _row(id=uuid.uuid4(), version_no=1, state="APPROVED")
    version = _guided_version(status="QUEUED", created_at=created)
    version.updated_at = guided_update
    unrelated_run = _row(
        id=uuid.uuid4(),
        state="COMPLETED",
        target_version_id=uuid.uuid4(),
        created_at=other_run_time,
        updated_at=other_run_time,
    )

    progress = _project_progress(
        project,
        spec=spec,
        golden_set=golden,
        targets=[_row(id=uuid.uuid4())],
        target_versions=[version],
        run=unrelated_run,
        report=_row(id=uuid.uuid4(), decision="GO", created_at=other_run_time),
    )

    assert progress["continue_url"] == f"/ui/guided-http/{version.id}"
    assert progress["stage"] == "启动评测"


def test_active_guided_attempt_takes_priority_over_new_draft_spec() -> None:
    project = _row(
        id=uuid.uuid4(),
        name="Synthetic HTTP project",
        description="fully synthetic",
    )
    draft_spec = _row(
        id=uuid.uuid4(),
        version_no=2,
        status="DRAFT",
        input_metadata={"target_source": "http_allowlisted"},
    )
    draft_golden = _row(id=uuid.uuid4(), version_no=2, state="DRAFT")
    version = _guided_version(status="VALIDATING")

    progress = _project_progress(
        project,
        spec=draft_spec,
        golden_set=draft_golden,
        targets=[_row(id=uuid.uuid4())],
        target_versions=[version],
        run=None,
        report=None,
    )

    assert progress["continue_url"] == f"/ui/guided-http/{version.id}"
    assert progress["stage"] == "验证待测 Agent"


def test_old_guided_receipt_does_not_hide_newer_ordinary_target_version() -> None:
    old_time = datetime(2026, 8, 8, tzinfo=UTC)
    project = _row(
        id=uuid.uuid4(),
        name="Synthetic HTTP project",
        description="fully synthetic",
    )
    spec = _row(id=uuid.uuid4(), version_no=1, status="CONFIRMED")
    golden = _row(id=uuid.uuid4(), version_no=1, state="APPROVED")
    guided = _guided_version(status="FAILED", created_at=old_time)
    ordinary = _row(
        id=uuid.uuid4(),
        state="READY",
        created_at=NOW,
        last_validation={"schema_version": "agentproof.target-validation.v1"},
    )

    progress = _project_progress(
        project,
        spec=spec,
        golden_set=golden,
        targets=[_row(id=uuid.uuid4())],
        target_versions=[guided, ordinary],
        run=None,
        report=None,
    )

    assert progress["continue_url"].endswith("/runs")
    assert progress["continue_label"] == "创建评测 Run"


def test_active_guided_attempt_is_not_hidden_by_newer_ordinary_version() -> None:
    old_time = datetime(2026, 8, 8, tzinfo=UTC)
    project = _row(
        id=uuid.uuid4(),
        name="Synthetic HTTP project",
        description="fully synthetic",
    )
    spec = _row(
        id=uuid.uuid4(),
        version_no=1,
        status="CONFIRMED",
        input_metadata={"target_source": "http_allowlisted"},
    )
    golden = _row(id=uuid.uuid4(), version_no=1, state="APPROVED")
    guided = _guided_version(status="VALIDATING", created_at=old_time)
    ordinary = _row(
        id=uuid.uuid4(),
        state="READY",
        created_at=NOW,
        last_validation={"schema_version": "agentproof.target-validation.v1"},
    )

    progress = _project_progress(
        project,
        spec=spec,
        golden_set=golden,
        targets=[_row(id=uuid.uuid4())],
        target_versions=[guided, ordinary],
        run=None,
        report=None,
    )

    assert progress["continue_url"] == f"/ui/guided-http/{guided.id}"
    assert progress["stage"] == "验证待测 Agent"
