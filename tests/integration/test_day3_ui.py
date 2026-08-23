from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from agentproof.application.approve_golden_set import approve_golden_set
from agentproof.application.artifacts import register_artifact
from agentproof.application.runner_processor import process_one_runner_job
from agentproof.config import Settings
from agentproof.domain.checksums import canonical_sha256
from agentproof.domain.enums import TestCaseReviewState as CaseReviewState
from agentproof.domain.state_machines import transition_case_review
from agentproof.infrastructure.artifacts import LocalArtifactStore
from agentproof.infrastructure.db.models import (
    ApiIdempotencyKey,
    Artifact,
    AuditLog,
    CaseExecution,
    EvaluationRun,
    GoldenSetVersion,
    Project,
    Target,
    TargetVersion,
    TestCase as CaseModel,
    TraceEventRecord,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.seed_demo import seed_demo


pytestmark = pytest.mark.integration


@pytest.fixture
def day3_client() -> TestClient:
    from apps.api.main import create_app
    from agentproof.api.routes import ui_day3

    app = create_app()
    if not any(route.path == "/ui/projects/{project_id}/targets" for route in app.routes):
        app.include_router(ui_day3.router)
    with TestClient(app) as client:
        yield client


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
                CaseReviewState(case.review_status),
                CaseReviewState.REVIEWED,
            ).value
        approve_golden_set(
            session,
            golden_set_version_id=golden.id,
            submitted_checksum=golden.checksum,
            actor_id="day3-ui-reviewer",
        )
        return seeded, cases[0].id


def _settings(tmp_path) -> Settings:
    import os

    return Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=tmp_path / "day3-ui-artifacts",
        casegen_provider="template",
    )


def test_target_forms_use_workflows_and_store_synthetic_jsonl_as_artifact(
    day3_client: TestClient, tmp_path, monkeypatch
) -> None:
    settings = _settings(tmp_path)
    monkeypatch.setattr("agentproof.api.routes.ui_day3.get_settings", lambda: settings)

    with SessionLocal.begin() as session:
        seeded = seed_demo(session)

    target_name = "<script>window.targetNameExecuted=true</script>"
    created_good = day3_client.post(
        f"/ui/projects/{seeded.project_id}/targets/demo",
        data={
            "target_name": target_name,
            "version_name": "ui-good-v1",
            "variant": "good",
            "description": "完全合成",
        },
    )
    assert created_good.status_code == 200, created_good.text
    assert "&lt;script&gt;window.targetNameExecuted=true&lt;/script&gt;" in created_good.text
    assert target_name not in created_good.text
    assert "DRAFT" in created_good.text

    created_faulty = day3_client.post(
        f"/ui/projects/{seeded.project_id}/targets/demo",
        data={
            "target_name": "ui-faulty",
            "version_name": "ui-faulty-v1",
            "variant": "faulty",
            "fault_flags": ["FAULT_BAD_CITATION", "FAULT_WRONG_TOOL"],
            "description": "固定故障",
        },
    )
    assert created_faulty.status_code == 200, created_faulty.text

    jsonl_content = '{"synthetic":true,"case_key":"not-yet-validated"}\n'
    rejected_jsonl = day3_client.post(
        f"/ui/projects/{seeded.project_id}/targets/jsonl",
        data={
            "target_name": "ui-jsonl-unconfirmed",
            "version_name": "ui-jsonl-unconfirmed-v1",
            "description": "未确认的输入",
            "jsonl_content": jsonl_content,
        },
    )
    assert rejected_jsonl.status_code == 409
    assert "必须确认 JSONL 内容完全为合成数据" in rejected_jsonl.text

    created_jsonl = day3_client.post(
        f"/ui/projects/{seeded.project_id}/targets/jsonl",
        data={
            "target_name": "ui-jsonl",
            "version_name": "ui-jsonl-v1",
            "description": "合成回放",
            "jsonl_content": jsonl_content,
            "synthetic_acknowledged": "true",
        },
    )
    assert created_jsonl.status_code == 200, created_jsonl.text
    assert "JSONL_REPLAY" in created_jsonl.text

    target_list = day3_client.get(f"/ui/projects/{seeded.project_id}/targets")
    assert target_list.status_code == 200
    assert "Demo Good" in target_list.text
    assert "白名单 HTTP Target" in target_list.text

    with SessionLocal() as session:
        jsonl_target = session.scalar(select(Target).where(Target.name == "ui-jsonl"))
        jsonl_version = session.scalar(
            select(TargetVersion).where(TargetVersion.target_id == jsonl_target.id)
        )
        assert jsonl_version.config["adapter_type"] == "JSONL_REPLAY"
        assert jsonl_version.config["artifact_id"]
        assert jsonl_version.config["artifact_sha256"]
        assert "jsonl_content" not in jsonl_version.config
        assert session.scalar(
            select(ApiIdempotencyKey).where(
                ApiIdempotencyKey.idempotency_key.like("ui-day3-target-%")
            )
        )
        assert session.scalar(
            select(AuditLog).where(AuditLog.actor_id == "ui-day3-user")
        )


def test_target_version_page_enqueues_and_displays_dry_run(
    day3_client: TestClient, tmp_path, monkeypatch
) -> None:
    settings = _settings(tmp_path)
    monkeypatch.setattr("agentproof.api.routes.ui_day3.get_settings", lambda: settings)
    seeded, first_case_id = _approved_demo()

    created = day3_client.post(
        f"/ui/projects/{seeded.project_id}/targets/demo",
        data={
            "target_name": "ui-dry-run-good",
            "version_name": "ui-dry-run-v1",
            "variant": "good",
            "description": "Dry Run synthetic",
        },
    )
    assert created.status_code == 200
    with SessionLocal() as session:
        target = session.scalar(select(Target).where(Target.name == "ui-dry-run-good"))
        version = session.scalar(
            select(TargetVersion).where(TargetVersion.target_id == target.id)
        )
        version_id = version.id

    queued = day3_client.post(
        f"/ui/target-versions/{version_id}/validate",
        data={"test_case_id": str(first_case_id)},
    )
    assert queued.status_code == 200, queued.text
    assert "VALIDATING" in queued.text
    assert "PostgreSQL" in queued.text

    assert asyncio.run(
        process_one_runner_job(owner="day3-ui-runner", settings=settings)
    )
    result = day3_client.get(f"/ui/target-versions/{version_id}")
    assert result.status_code == 200
    assert "READY" in result.text
    assert "Dry Run 结果" in result.text
    assert "Raw response Artifact ID" in result.text
    assert "Tool Calls" in result.text
    assert "Retrieved Documents" in result.text


def test_run_and_case_execution_pages_escape_target_output_and_trace_payload(
    day3_client: TestClient, tmp_path, monkeypatch
) -> None:
    settings = _settings(tmp_path)
    monkeypatch.setattr("agentproof.api.routes.ui_day3.get_settings", lambda: settings)
    seeded, _ = _approved_demo()

    created = day3_client.post(
        f"/ui/projects/{seeded.project_id}/runs",
        data={
            "golden_set_version_id": seeded.golden_set_version_id,
            "target_version_id": seeded.target_version_id,
            "max_cases": 1,
            "max_concurrency": 1,
            "case_timeout_ms": 20_000,
            "budget_units": 10_000,
            "critical_case_pass_rate": 1,
            "overall_pass_rate": 0.9,
            "max_critical_regressions": 0,
            "max_infra_error_rate": 0.02,
        },
    )
    assert created.status_code == 200, created.text
    assert "Run 详情" in created.text
    assert "/v1/runs/" in created.text
    assert "EventSource" in created.text
    assert "当前阶段：" in created.text
    assert "准备：等待 Worker" in created.text
    assert "次级执行信息：Runner 已捕获" in created.text
    assert '<progress id="run-progress"' not in created.text

    assert asyncio.run(
        process_one_runner_job(owner="day3-ui-runner", settings=settings)
    )
    malicious = "<script>window.untrustedOutputExecuted=true</script>"
    raw_marker = '<img src=x onerror="window.rawOutputExecuted=true">'
    fake_secret = "synthetic-secret-must-be-redacted"
    tail_marker = "RAW_OUTPUT_TAIL_MUST_NOT_RENDER"
    raw_content = json.dumps(
        {
            "api_key": fake_secret,
            "body": raw_marker + ("x" * 70_000) + tail_marker,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    store = LocalArtifactStore(settings.artifact_root)
    stored = store.put_bytes(
        kind="target_response",
        content=raw_content,
        mime_type="application/json",
    )
    with SessionLocal.begin() as session:
        run = session.scalar(select(EvaluationRun).order_by(EvaluationRun.created_at.desc()))
        project = session.get(Project, run.project_id)
        execution = session.scalar(
            select(CaseExecution).where(CaseExecution.run_id == run.id)
        )
        raw_artifact = register_artifact(
            session,
            workspace_id=project.workspace_id,
            stored=stored,
            artifact_store=store,
            actor_id="day3-ui-test",
            request_id=None,
        )
        execution.final_text = malicious
        execution.tool_calls = [
            {
                "name": malicious,
                "status": "success",
                "arguments": {"untrusted": malicious},
            }
        ]
        execution.retrieved_documents = [
            {
                "doc_id": malicious,
                "chunk_id": "synthetic-chunk",
                "text": malicious,
            }
        ]
        canonical = dict(execution.canonical_result)
        canonical["final_text"] = malicious
        canonical["raw_response_artifact_id"] = str(raw_artifact.id)
        execution.canonical_result = canonical
        execution.raw_response_artifact_id = raw_artifact.id
        trace_event = session.scalar(
            select(TraceEventRecord)
            .where(TraceEventRecord.case_execution_id == execution.id)
            .order_by(TraceEventRecord.seq)
        )
        trace_event.payload = {"untrusted": malicious}
        trace_event.payload_sha256 = canonical_sha256(trace_event.payload)
        run_id = run.id
        execution_id = execution.id
        raw_artifact_id = raw_artifact.id

    run_page = day3_client.get(f"/ui/runs/{run_id}")
    assert run_page.status_code == 200
    assert str(execution_id) in run_page.text
    assert "Case Executions" in run_page.text

    detail = day3_client.get(f"/ui/case-executions/{execution_id}")
    assert detail.status_code == 200, detail.text
    assert malicious not in detail.text
    assert "&lt;script&gt;window.untrustedOutputExecuted=true&lt;/script&gt;" in detail.text
    assert str(raw_artifact_id) in detail.text
    assert "Canonical Result Artifact ID" in detail.text
    assert "Raw Response Artifact ID" in detail.text
    assert "Tool Calls" in detail.text
    assert "Retrieved Documents" in detail.text
    assert "Trace Events" in detail.text
    assert "seq" in detail.text
    assert "Payload（不可信内容，已转义）" in detail.text
    assert "已脱敏 Raw Output" in detail.text
    assert "SHA-256 已校验" in detail.text
    assert "预览已截断" in detail.text
    assert "&lt;img src=x onerror=" in detail.text
    assert "window.rawOutputExecuted=true" in detail.text
    assert raw_marker not in detail.text
    assert fake_secret not in detail.text
    assert "[REDACTED]" in detail.text
    assert tail_marker not in detail.text

    with SessionLocal.begin() as session:
        run = session.get(EvaluationRun, run_id)
        project = session.get(Project, run.project_id)
        execution = session.get(CaseExecution, execution_id)
        corrupt = Artifact(
            workspace_id=project.workspace_id,
            kind="target_response_corrupt_test",
            storage_uri=stored.storage_uri,
            sha256="0" * 64,
            size_bytes=stored.size_bytes,
            mime_type=stored.mime_type,
        )
        session.add(corrupt)
        session.flush()
        execution.raw_response_artifact_id = corrupt.id

    corrupt_detail = day3_client.get(f"/ui/case-executions/{execution_id}")
    assert corrupt_detail.status_code == 200
    assert "无法安全读取 Raw Output" in corrupt_detail.text
    assert "Artifact 缺失、损坏或不属于当前项目" in corrupt_detail.text
    assert stored.storage_uri not in corrupt_detail.text
    assert str(settings.artifact_root) not in corrupt_detail.text
