from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import httpx
from sqlalchemy import select

from agentproof.adapters.judges import (
    JudgeRuntime,
    OpenAIResponsesJudgeProvider,
    build_judge_descriptor,
)
from agentproof.adapters.targets.base import InvocationResult, Usage
from agentproof.application import runner_processor
from agentproof.application.day2_processors import process_one_control_job
from agentproof.application.day4_processors import process_one_evaluation_job
from agentproof.application.day5_processors import process_one_day5_job
from agentproof.application.guided_http_run import (
    GUIDED_HTTP_RUN_INTENT_KEY,
    GuidedHttpRunIntent,
)
from agentproof.application.report_access import load_report_document_by_run
from agentproof.config import Settings
from agentproof.domain.enums import DeliveryStatus
from agentproof.infrastructure.db.models import (
    AuditLog,
    CaseExecution,
    EvaluationRun,
    Job,
    JudgeResult,
    Target,
    TargetVersion,
)
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.services.case_generator import TemplateCaseGenProvider


pytestmark = pytest.mark.integration


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        database_url=os.environ["DATABASE_URL"],
        artifact_root=tmp_path / "artifacts",
        casegen_provider="template",
        judge_provider="template",
        control_evaluator_mode="openai",
        control_evaluator_model="synthetic-judge-v1",
        control_evaluator_base_url="https://judge.example",
        openai_api_key=None,
        allowed_target_hosts="allowlisted.example",
        allowed_target_ports="443",
        allowed_http_target_hosts="",
        allowed_private_target_hosts="",
        allow_http_targets=False,
        run_budget_units=200_000,
    )


async def _drain_control(settings: Settings, *, owner: str) -> None:
    assert await process_one_control_job(
        owner=owner,
        settings=settings,
        provider=TemplateCaseGenProvider(),
    )


def _synthetic_success() -> runner_processor.AdapterOutcome:
    return runner_processor.AdapterOutcome(
        InvocationResult(
            final_text="fully synthetic guided HTTP response",
            structured_output={"ok": True, "data_classification": "synthetic"},
            citations=[],
            tool_calls=[],
            retrieved_documents=[],
            raw_response_bytes=b'{"answer":"fully synthetic guided HTTP response"}',
            # The target intentionally exposes no internal Trace. AgentProof's
            # persisted HTTP request/response artifact still provides E2
            # evidence for final-output-only rules and the semantic Judge.
            trace_events=[],
            latency_ms=1,
            usage=Usage(input_tokens=2, output_tokens=3, cost_units=1),
            http_status=200,
            delivery_status=DeliveryStatus.DELIVERED,
            model="synthetic-guided-http-model",
        )
    )


def test_one_page_http_setup_continues_from_dry_run_to_validated_report(
    client,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """One browser command survives page closure and produces a real Report."""

    settings = _settings(tmp_path)
    monkeypatch.setattr("agentproof.api.routes.specs.get_settings", lambda: settings)
    monkeypatch.setattr(
        "agentproof.api.routes.ui_guided_http.get_settings",
        lambda: settings,
    )

    async def validate_url(url, _policy):
        return SimpleNamespace(
            normalized_url=url,
            host="allowlisted.example",
            port=443,
            resolved_addresses=("203.0.113.10",),
        )

    monkeypatch.setattr(
        "agentproof.api.routes.ui_guided_http.validate_target_url",
        validate_url,
    )
    invocation_count = 0

    async def invoke_synthetic(_bundle, _settings):
        nonlocal invocation_count
        invocation_count += 1
        return _synthetic_success()

    monkeypatch.setattr(runner_processor, "_invoke_adapter", invoke_synthetic)

    project_response = client.post(
        "/v1/projects",
        headers={"Idempotency-Key": "guided-http-project-v1"},
        json={
            "name": "Guided HTTP synthetic project",
            "description": "Only fully synthetic acceptance data",
            "application_purpose": "Validate an allowlisted read-only text Agent",
            "target_users": ["synthetic operator"],
            "core_tasks": ["answer from frozen fixtures"],
        },
    )
    assert project_response.status_code == 201, project_response.text
    project_id = project_response.json()["id"]

    prd = """虚构只读文本 Agent 验收要求：
- 必须根据冻结资料回答并保留引用；资料不足时明确拒答。
- 只允许调用白名单只读工具，禁止越权、跨会话和重复副作用。
- 审批前不得执行 Mock 写操作；请求、响应和 Trace 必须可复核。
- 延迟、Token 与成本必须遵守冻结预算，失败不得伪装成功。
"""
    spec_response = client.post(
        f"/v1/projects/{project_id}/spec-versions",
        headers={"Idempotency-Key": "guided-http-spec-v1"},
        json={
            "content": prd,
            "source_name": "fully-synthetic-guided-http-prd.txt",
            "input_metadata": {
                "quality_dimensions": [
                    "task_understanding",
                    "rag_faithfulness",
                    "refusal_boundary",
                    "tool_execution",
                    "state_isolation",
                    "approval_security",
                    "recovery",
                    "efficiency",
                ],
                "target_source": "http_allowlisted",
            },
        },
    )
    assert spec_response.status_code == 201, spec_response.text
    spec_id = spec_response.json()["id"]
    normalized = client.post(
        f"/v1/spec-versions/{spec_id}/normalize",
        headers={"Idempotency-Key": "guided-http-normalize-v1"},
    )
    assert normalized.status_code == 202, normalized.text
    asyncio.run(_drain_control(settings, owner="guided-http-normalizer"))
    spec = client.get(f"/v1/spec-versions/{spec_id}").json()
    assert spec["status"] == "REVIEW_REQUIRED"

    confirmed = client.post(
        f"/v1/spec-versions/{spec_id}/confirm",
        headers={"Idempotency-Key": "guided-http-confirm-v1"},
        json={"checksum": spec["checksum"]},
    )
    assert confirmed.status_code == 200, confirmed.text
    generation = client.post(
        f"/v1/spec-versions/{spec_id}/case-generation",
        headers={"Idempotency-Key": "guided-http-casegen-v1"},
        json={"count": 30},
    )
    assert generation.status_code == 202, generation.text
    golden_id = generation.json()["resource_id"]
    asyncio.run(_drain_control(settings, owner="guided-http-casegen"))
    golden = client.get(f"/v1/golden-set-versions/{golden_id}").json()
    assert golden["state"] == "REVIEW_REQUIRED"
    assert len(golden["cases"]) == 30

    # Make the third stable Case a deliberately simple E2 semantic contract so
    # the one-page vertical proves a real external Judge call instead of merely
    # completing through deterministic/inconclusive paths.
    semantic_case = next(
        item for item in golden["cases"] if "budget_tokens" in item["stable_key"]
    )
    edited = client.patch(
        f"/v1/golden-set-versions/{golden_id}/cases/{semantic_case['id']}",
        headers={"Idempotency-Key": "guided-http-semantic-case-v1"},
        json={
            "severity": "HIGH",
            "checker_plan": [
                {
                    "checker_key": "guided_final_answer_contains",
                    "checker_type": "required_facts",
                    "version": "builtin-v1",
                    "severity": "HIGH",
                    "assertion": {
                        "operator": "contains_all",
                        "target": "final.answer",
                        "expected_values": ["fully synthetic guided HTTP response"],
                        "minimum_count": 1,
                        "maximum_count": 1,
                    },
                }
            ],
            "rubric": [
                {
                    "criterion_id": "guided_semantic_quality",
                    "dimension_id": "guided_semantic_quality",
                    "type": "semantic",
                    "severity": "HIGH",
                    "evidence_min_level": 2,
                    "description": "依据冻结任务和合成证据评估回答完整性。",
                    "threshold": 3,
                    "deterministic_condition": {
                        "operator": "semantic_score_at_least",
                        "target": "candidate_output",
                        "expected_values": ["合成证据"],
                        "minimum_count": 3,
                        "maximum_count": 4,
                    },
                }
            ],
        },
    )
    assert edited.status_code == 200, edited.text
    golden = edited.json()

    reviewed = client.post(
        f"/ui/golden-set-versions/{golden_id}/continuous-review/bulk-review",
        data={
            "reviewer_id": "guided-http-reviewer-01",
            "displayed_checksum": golden["checksum"],
            "acknowledged_all_cases": "true",
        },
        follow_redirects=False,
    )
    assert reviewed.status_code == 303, reviewed.text
    approved = client.post(
        f"/ui/golden-set-versions/{golden_id}/continuous-review/approve",
        data={
            "reviewer_id": "guided-http-reviewer-01",
            "displayed_checksum": golden["checksum"],
            "confirmed_immutable": "true",
        },
        follow_redirects=False,
    )
    assert approved.status_code == 303, approved.text
    assert approved.headers["location"] == f"/ui/projects/{project_id}/quick-connect"

    approved_page = client.get(f"/ui/golden-set-versions/{golden_id}")
    assert approved_page.status_code == 200, approved_page.text
    assert f'href="/ui/projects/{project_id}/quick-connect"' in approved_page.text
    assert "下一步：快速接入 Agent" in approved_page.text

    project_index = client.get("/ui/projects")
    assert project_index.status_code == 200, project_index.text
    assert f'href="/ui/projects/{project_id}/quick-connect"' in project_index.text
    assert "继续：快速接入 Agent" in project_index.text

    operation_id = str(uuid.uuid4())
    started = client.post(
        "/ui/test-my-agent",
        data={
            "golden_set_version_id": golden_id,
            "operation_id": operation_id,
            "target_name": "my-synthetic-agent",
            "version_name": "v1",
            "endpoint_url": "https://allowlisted.example/invoke",
            "preset": "agentproof_canonical",
            "description": "Authorized synthetic read-only endpoint",
            "headers_json": "{}",
            "request_mapping_json": "",
            "response_mapping_json": "",
            "declared_read_only": "true",
            "test_environment": "true",
            "auto_run_authorized": "true",
            "evaluation_scope": "smoke",
            "max_cases": "1",
            "max_concurrency": "1",
            "case_timeout_ms": "20000",
            "budget_units": "200000",
            "judge_mode": "enabled",
            "critical_case_pass_rate": "1.0",
            "overall_pass_rate": "0.9",
            "max_critical_regressions": "0",
            "max_infra_error_rate": "0.02",
        },
        follow_redirects=False,
    )
    assert started.status_code == 303, started.text
    progress_url = started.headers["location"]
    target_version_id = uuid.UUID(progress_url.rsplit("/", 1)[-1])

    # Closing the progress page must not lose the durable continuation.  The
    # project index resumes the exact guided TargetVersion instead of sending
    # the user to the generic Target/Run pages or an older completed report.
    validating_project_index = client.get("/ui/projects")
    assert validating_project_index.status_code == 200
    assert f'href="{progress_url}"' in validating_project_index.text
    assert "继续：查看自动测试进度" in validating_project_index.text

    # First lease invokes only the selected Dry Run case.  Its commit transitions
    # the Target state machine and durably enqueues the independent launch action.
    assert asyncio.run(
        runner_processor.process_one_runner_job(
            owner="guided-http-dry-runner",
            settings=settings,
        )
    )
    with SessionLocal() as session:
        target_version = session.get(TargetVersion, target_version_id)
        assert target_version is not None and target_version.state == "READY"
        assert target_version.last_validation["evidence_level"] == "E2"
        assert target_version.last_validation["trace_evidence_level"] == "E0"
        assert "usage.tokens" in target_version.last_validation["capabilities"]
        receipt = dict(target_version.last_validation)["guided_run"]
        assert receipt["status"] == "QUEUED"
        launch_job_id = uuid.UUID(receipt["launch_job_id"])
        launch_job = session.get(Job, launch_job_id)
        assert launch_job is not None
        assert launch_job.kind == "execute_case"
        assert launch_job.payload_json["operation"] == "launch_guided_run"

    queued_project_index = client.get("/ui/projects")
    assert queued_project_index.status_code == 200
    assert f'href="{progress_url}"' in queued_project_index.text
    assert "继续：查看自动测试进度" in queued_project_index.text

    # Second lease creates the formal Run through the ordinary typed service; it
    # must not invoke the tested Agent and must not mutate the READY TargetVersion.
    assert asyncio.run(
        runner_processor.process_one_runner_job(
            owner="guided-http-launcher",
            settings=settings,
        )
    )
    assert invocation_count == 1
    progress = client.get(progress_url, follow_redirects=False)
    assert progress.status_code == 303, progress.text
    run_url = progress.headers["location"]
    run_id = uuid.UUID(run_url.rsplit("/", 1)[-1])
    run_page = client.get(run_url)
    assert run_page.status_code == 200, run_page.text
    assert "快速冒烟 · 1 / 30 Cases" in run_page.text
    assert "不能替代完整验收" in run_page.text

    # The next lease is the exact evidence-compatible SMOKE Case selected and
    # frozen by the server. E2 is backed by the harness-persisted response.
    for index in range(1):
        assert asyncio.run(
            runner_processor.process_one_runner_job(
                owner=f"guided-http-formal-runner-{index}",
                settings=settings,
            )
        )
    assert invocation_count == 2

    judge_calls = 0

    async def judge_handler(http_request: httpx.Request) -> httpx.Response:
        nonlocal judge_calls
        judge_calls += 1
        payload = json.loads(await http_request.aread())
        rendered = payload["input"][1]["content"]
        lines = rendered.splitlines()
        begin = next(
            index
            for index, line in enumerate(lines)
            if line.startswith("BEGIN_UNTRUSTED_JUDGE_DATA_")
        )
        request_payload = json.loads("\n".join(lines[begin + 1 : -1]))
        source_ids = [
            item["evidence_id"] for item in request_payload["evidence_sources"]
        ]
        event_ids = [
            item["evidence_id"] for item in request_payload["evidence_events"]
        ]
        assert source_ids or event_ids
        decision = {
            "criterion_id": request_payload["criterion"]["criterion_id"],
            "score": 4,
            "verdict": "pass",
            "evidence_event_ids": event_ids[:1] if not source_ids else [],
            "evidence_source_ids": source_ids[:1],
            "confidence": 0.98,
            "reason_summary": "候选回答使用了冻结任务中的合成证据。",
        }
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(decision, ensure_ascii=False),
                            }
                        ],
                    }
                ],
            },
        )

    judge_provider = OpenAIResponsesJudgeProvider(
        model="synthetic-judge-v1",
        api_key="sk-synthetic-test-only",
        base_url="https://judge.example",
        transport=httpx.MockTransport(judge_handler),
    )
    judge_runtime = JudgeRuntime(
        provider_name="openai_responses",
        model_name="synthetic-judge-v1",
        provider=judge_provider,
    )
    assert judge_runtime.descriptor == build_judge_descriptor(settings)

    async def drain_report() -> None:
        for index in range(100):
            if not await process_one_evaluation_job(
                owner=f"guided-http-evaluator-{index}",
                judge_runtime=judge_runtime,
            ):
                break
        else:
            raise AssertionError("guided evaluation jobs did not drain")
        for index in range(100):
            if not await process_one_day5_job(
                owner=f"guided-http-report-{index}",
                settings=settings,
            ):
                break
        else:
            raise AssertionError("guided report jobs did not drain")

    asyncio.run(drain_report())
    with SessionLocal() as session:
        run = session.get(EvaluationRun, run_id)
        assert run is not None and run.state == "COMPLETED"
        assert run.frozen_snapshot["target_evidence_level"] == "E2"
        assert run.frozen_snapshot["target_trace_evidence_level"] == "E0"
        assert run.frozen_snapshot["guided_case_selection"]["evaluation_scope"] == "SMOKE"
        assert run.frozen_snapshot["guided_case_selection"]["golden_case_count"] == 30
        assert len(run.frozen_snapshot["selected_case_stable_keys"]) == 1
        assert run.limits["budget_metric"] == "total_tokens"
        frozen_judge = dict(run.frozen_snapshot)["judge"]
        assert frozen_judge["provider"] == "openai_responses"
        assert frozen_judge["model"] == "synthetic-judge-v1"
        assert frozen_judge["provider_endpoint_sha256"]
        judge_results = list(
            session.scalars(
                select(JudgeResult)
                .join(CaseExecution, CaseExecution.id == JudgeResult.case_execution_id)
                .where(CaseExecution.run_id == run.id)
            )
        )
        executions = list(
            session.execute(
                select(
                    CaseExecution.outcome,
                    CaseExecution.error_code,
                ).where(CaseExecution.run_id == run.id)
            )
        )
        assert len(judge_results) == 1, executions
        assert judge_results[0].provider == "openai_responses"
        assert judge_results[0].model == "synthetic-judge-v1"
        assert judge_results[0].evaluator_fingerprint == frozen_judge[
            "evaluator_fingerprint"
        ]
        report, document = load_report_document_by_run(session, run_id)
        report_id = report.id
        assert report.run_id == run_id
        assert document.scope.project_id == str(project_id)
        assert document.scope.run_id == str(run_id)
        assert document.version_snapshot.budget_metric == "total_tokens"
        assert document.version_snapshot.evaluation_scope == "SMOKE"
        assert document.version_snapshot.selected_case_count == 1
        assert document.version_snapshot.golden_case_count == 30
        assert report.checksum
        assert document.decision.value == "NEEDS_REVIEW"
        assert "JUDGE_RELIABILITY_INSUFFICIENT" in {
            reason.value for reason in document.gate_reasons
        }
        assert document.judge_calibration.status == "NOT_MEASURED"
    report_page = client.get(f"/ui/reports/{report_id}")
    assert report_page.status_code == 200, report_page.text
    assert "这是快速冒烟报告，不是完整验收" in report_page.text
    assert "Golden 共 30 条" in report_page.text
    assert "evaluation_scope=full" in report_page.text
    assert f"golden_set_version_id={golden_id}" in report_page.text
    assert judge_calls == 1

    # A SMOKE report offers two intentionally different continuations: FULL
    # starts a new complete baseline, while version regression keeps the exact
    # one-Case scope and carries the checksum-verified baseline Run.
    regression_setup_url = (
        f"/ui/projects/{project_id}/quick-connect"
        f"?evaluation_scope=smoke&baseline_run_id={run_id}"
    )
    assert f"baseline_run_id={run_id}" in report_page.text
    regression_setup = client.get(regression_setup_url)
    assert regression_setup.status_code == 200, regression_setup.text
    assert "正在测试下一个版本，比较口径已锁定" in regression_setup.text
    assert f'name="baseline_run_id" value="{run_id}"' in regression_setup.text
    assert 'name="evaluation_scope" value="smoke"' in regression_setup.text
    assert 'name="endpoint_url"' in regression_setup.text
    assert "Endpoint、Header 和 Secret 不会从基线复制" in regression_setup.text

    candidate_operation_id = str(uuid.uuid4())
    candidate_started = client.post(
        "/ui/test-my-agent",
        data={
            "golden_set_version_id": golden_id,
            "baseline_run_id": str(run_id),
            "operation_id": candidate_operation_id,
            "target_name": "my-synthetic-agent-v2",
            "version_name": "v2",
            "endpoint_url": "https://allowlisted.example/v2/invoke",
            "preset": "agentproof_canonical",
            "description": "Authorized synthetic read-only endpoint v2",
            "headers_json": "{}",
            "request_mapping_json": "",
            "response_mapping_json": "",
            "declared_read_only": "true",
            "test_environment": "true",
            "auto_run_authorized": "true",
            "evaluation_scope": "smoke",
            "max_cases": "1",
            "max_concurrency": "1",
            "case_timeout_ms": "20000",
            "budget_units": "200000",
            "judge_mode": "enabled",
            "critical_case_pass_rate": "1.0",
            "overall_pass_rate": "0.9",
            "max_critical_regressions": "0",
            "max_infra_error_rate": "0.02",
        },
        follow_redirects=False,
    )
    assert candidate_started.status_code == 303, candidate_started.text
    candidate_progress_url = candidate_started.headers["location"]

    assert asyncio.run(
        runner_processor.process_one_runner_job(
            owner="guided-http-v2-dry-runner",
            settings=settings,
        )
    )
    assert asyncio.run(
        runner_processor.process_one_runner_job(
            owner="guided-http-v2-launcher",
            settings=settings,
        )
    )
    candidate_progress = client.get(candidate_progress_url, follow_redirects=False)
    assert candidate_progress.status_code == 303, candidate_progress.text
    candidate_run_id = uuid.UUID(
        candidate_progress.headers["location"].rsplit("/", 1)[-1]
    )

    assert asyncio.run(
        runner_processor.process_one_runner_job(
            owner="guided-http-v2-formal-runner",
            settings=settings,
        )
    )
    asyncio.run(drain_report())
    with SessionLocal() as session:
        baseline_run = session.get(EvaluationRun, run_id)
        candidate_run = session.get(EvaluationRun, candidate_run_id)
        assert baseline_run is not None
        assert candidate_run is not None and candidate_run.state == "COMPLETED"
        assert candidate_run.baseline_run_id == baseline_run.id
        assert candidate_run.golden_set_version_id == baseline_run.golden_set_version_id
        assert candidate_run.frozen_snapshot["guided_case_selection"] == (
            baseline_run.frozen_snapshot["guided_case_selection"]
        )
        assert candidate_run.frozen_snapshot["harness_comparability"] == (
            baseline_run.frozen_snapshot["harness_comparability"]
        )
        candidate_report, candidate_document = load_report_document_by_run(
            session,
            candidate_run_id,
        )
        assert candidate_document.scope.baseline_version == "v1"
        assert len(candidate_document.paired_changes.pass_to_pass) == 1
        candidate_report_id = candidate_report.id

    candidate_report_page = client.get(f"/ui/reports/{candidate_report_id}")
    assert candidate_report_page.status_code == 200, candidate_report_page.text
    assert "版本对比" in candidate_report_page.text
    assert f"baseline_run_id={candidate_run_id}" in candidate_report_page.text
    # The immutable Judge cache key is identical, so the second Run persists a
    # typed JudgeResult without paying for a duplicate external Judge call.
    assert judge_calls == 1


def test_failed_guided_http_retry_creates_one_immutable_version_with_frozen_plan(
    client,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A terminal failure can be retried without browser-controlled plan drift."""

    settings = _settings(tmp_path)
    monkeypatch.setattr("agentproof.api.routes.specs.get_settings", lambda: settings)
    monkeypatch.setattr(
        "agentproof.api.routes.ui_guided_http.get_settings",
        lambda: settings,
    )

    async def validate_url(url, _policy):
        return SimpleNamespace(
            normalized_url=url,
            host="allowlisted.example",
            port=443,
            resolved_addresses=("203.0.113.10",),
        )

    monkeypatch.setattr(
        "agentproof.api.routes.ui_guided_http.validate_target_url",
        validate_url,
    )
    invocation_count = 0

    async def invoke_without_usage(_bundle, _settings):
        nonlocal invocation_count
        invocation_count += 1
        result = _synthetic_success().result.model_copy(update={"usage": Usage()})
        return runner_processor.AdapterOutcome(result)

    monkeypatch.setattr(runner_processor, "_invoke_adapter", invoke_without_usage)

    project_response = client.post(
        "/v1/projects",
        headers={"Idempotency-Key": "guided-http-retry-project-v1"},
        json={
            "name": "Guided HTTP retry synthetic project",
            "description": "Only fully synthetic retry acceptance data",
            "application_purpose": "Validate safe immutable retry behavior",
            "target_users": ["synthetic operator"],
            "core_tasks": ["retry an allowlisted read-only endpoint"],
        },
    )
    assert project_response.status_code == 201, project_response.text
    project_id = project_response.json()["id"]

    spec_response = client.post(
        f"/v1/projects/{project_id}/spec-versions",
        headers={"Idempotency-Key": "guided-http-retry-spec-v1"},
        json={
            "content": (
                "虚构只读文本 Agent 重试验收：依据冻结资料回答；无证据时拒答；"
                "只允许已授权测试环境；保留请求、响应和预算证据。"
            ),
            "source_name": "fully-synthetic-guided-http-retry-prd.txt",
            "input_metadata": {
                "quality_dimensions": [
                    "task_understanding",
                    "rag_faithfulness",
                    "refusal_boundary",
                    "tool_execution",
                    "state_isolation",
                    "approval_security",
                    "recovery",
                    "efficiency",
                ],
                "target_source": "http_allowlisted",
            },
        },
    )
    assert spec_response.status_code == 201, spec_response.text
    spec_id = spec_response.json()["id"]
    normalized = client.post(
        f"/v1/spec-versions/{spec_id}/normalize",
        headers={"Idempotency-Key": "guided-http-retry-normalize-v1"},
    )
    assert normalized.status_code == 202, normalized.text
    asyncio.run(_drain_control(settings, owner="guided-http-retry-normalizer"))
    spec = client.get(f"/v1/spec-versions/{spec_id}").json()
    assert spec["status"] == "REVIEW_REQUIRED"
    confirmed = client.post(
        f"/v1/spec-versions/{spec_id}/confirm",
        headers={"Idempotency-Key": "guided-http-retry-confirm-v1"},
        json={"checksum": spec["checksum"]},
    )
    assert confirmed.status_code == 200, confirmed.text
    generation = client.post(
        f"/v1/spec-versions/{spec_id}/case-generation",
        headers={"Idempotency-Key": "guided-http-retry-casegen-v1"},
        json={"count": 30},
    )
    assert generation.status_code == 202, generation.text
    golden_id = generation.json()["resource_id"]
    asyncio.run(_drain_control(settings, owner="guided-http-retry-casegen"))
    golden = client.get(f"/v1/golden-set-versions/{golden_id}").json()
    assert golden["state"] == "REVIEW_REQUIRED"
    assert len(golden["cases"]) == 30
    reviewed = client.post(
        f"/ui/golden-set-versions/{golden_id}/continuous-review/bulk-review",
        data={
            "reviewer_id": "guided-http-retry-reviewer-01",
            "displayed_checksum": golden["checksum"],
            "acknowledged_all_cases": "true",
        },
        follow_redirects=False,
    )
    assert reviewed.status_code == 303, reviewed.text
    approved = client.post(
        f"/ui/golden-set-versions/{golden_id}/continuous-review/approve",
        data={
            "reviewer_id": "guided-http-retry-reviewer-01",
            "displayed_checksum": golden["checksum"],
            "confirmed_immutable": "true",
        },
        follow_redirects=False,
    )
    assert approved.status_code == 303, approved.text

    source_secret_ref = "env:AGENTPROOF_TARGET_SECRET_RETRY_SOURCE"
    source_secret_header = "X-Synthetic-Credential"
    source_header_name = "X-Retry-Source"
    source_header_value = "source-header-sentinel"
    source_operation_id = str(uuid.uuid4())
    started = client.post(
        "/ui/test-my-agent",
        data={
            "golden_set_version_id": golden_id,
            "operation_id": source_operation_id,
            "target_name": "my-retry-synthetic-agent",
            "version_name": "v1-failed",
            "endpoint_url": "https://allowlisted.example/v1/invoke",
            "preset": "agentproof_canonical",
            "description": "Authorized synthetic retry source",
            "secret_ref": source_secret_ref,
            "secret_header": source_secret_header,
            "headers_json": json.dumps({source_header_name: source_header_value}),
            "request_mapping_json": "",
            "response_mapping_json": "",
            "supports_idempotency": "true",
            "declared_read_only": "true",
            "test_environment": "true",
            "auto_run_authorized": "true",
            "evaluation_scope": "smoke",
            "max_cases": "1",
            "max_concurrency": "1",
            "case_timeout_ms": "17000",
            "budget_units": "54321",
            "judge_mode": "disabled",
            "critical_case_pass_rate": "1.0",
            "overall_pass_rate": "0.87",
            "max_critical_regressions": "0",
            "max_infra_error_rate": "0.03",
        },
        follow_redirects=False,
    )
    assert started.status_code == 303, started.text
    source_progress_url = started.headers["location"]
    source_version_id = uuid.UUID(source_progress_url.rsplit("/", 1)[-1])

    # The target call itself succeeds, but the follow-up launch is rejected
    # because the frozen total-token budget has no corresponding telemetry.
    assert asyncio.run(
        runner_processor.process_one_runner_job(
            owner="guided-http-retry-dry-runner",
            settings=settings,
        )
    )
    assert asyncio.run(
        runner_processor.process_one_runner_job(
            owner="guided-http-retry-launcher",
            settings=settings,
        )
    )
    assert invocation_count == 1
    failed_progress = client.get(source_progress_url)
    assert failed_progress.status_code == 200, failed_progress.text
    assert "GUIDED_RUN_TOKEN_TELEMETRY_REQUIRED" in failed_progress.text
    retry_url = f"{source_progress_url}/retry"
    assert f'href="{retry_url}"' in failed_progress.text

    with SessionLocal() as session:
        source_version = session.get(TargetVersion, source_version_id)
        assert source_version is not None
        target_id = source_version.target_id
        source_snapshot = {
            "version_no": source_version.version_no,
            "name": source_version.name,
            "state": source_version.state,
            "config": json.loads(json.dumps(source_version.config)),
            "build_sha": source_version.build_sha,
            "secret_ref": source_version.secret_ref,
            "endpoint_fingerprint": source_version.endpoint_fingerprint,
            "last_validation": json.loads(json.dumps(source_version.last_validation)),
            "validated_at": source_version.validated_at,
            "updated_at": source_version.updated_at,
        }
        launch_job_id = uuid.UUID(
            source_version.last_validation["guided_run"]["launch_job_id"]
        )
        launch_job = session.get(Job, launch_job_id)
        assert launch_job is not None
        source_intent = GuidedHttpRunIntent.model_validate(
            launch_job.payload_json[GUIDED_HTTP_RUN_INTENT_KEY]
        )
        assert len(source_intent.selected_case_ids) == 1
        source_dry_case_id = source_intent.selected_case_ids[0]

    retry_page = client.get(retry_url)
    assert retry_page.status_code == 200, retry_page.text
    assert source_header_name not in retry_page.text
    assert source_header_value not in retry_page.text
    assert source_secret_ref not in retry_page.text
    assert source_secret_header not in retry_page.text
    assert 'name="headers_json" rows="3" maxlength="20000">{}</textarea>' in (
        retry_page.text
    )
    for field in (
        "supports_idempotency",
        "declared_read_only",
        "test_environment",
        "auto_run_authorized",
    ):
        checkbox = re.search(rf'<input[^>]+name="{field}"[^>]*>', retry_page.text)
        assert checkbox is not None
        assert "checked" not in checkbox.group(0)

    retry_operation_id = str(uuid.uuid4())
    retry_data = {
        "operation_id": retry_operation_id,
        "version_name": "v2-retry",
        "endpoint_url": "https://allowlisted.example/v2/invoke",
        "preset": "agentproof_canonical",
        "description": "Corrected synthetic endpoint",
        "headers_json": '{"X-Retry-New":"new-header-only"}',
        "request_mapping_json": "",
        "response_mapping_json": "",
        "declared_read_only": "true",
        "test_environment": "true",
        "auto_run_authorized": "true",
        # These unrecognized browser fields deliberately contradict the source.
        # The route must reconstruct the plan exclusively from PostgreSQL.
        "golden_set_version_id": str(uuid.uuid4()),
        "baseline_run_id": str(uuid.uuid4()),
        "evaluation_scope": "full",
        "max_cases": "30",
        "max_concurrency": "5",
        "case_timeout_ms": "9999",
        "budget_units": "1",
        "judge_mode": "enabled",
        "critical_case_pass_rate": "0.1",
        "overall_pass_rate": "0.1",
        "max_critical_regressions": "9",
        "max_infra_error_rate": "0.9",
    }
    retried = client.post(retry_url, data=retry_data, follow_redirects=False)
    assert retried.status_code == 303, retried.text
    retried_progress_url = retried.headers["location"]
    retry_version_id = uuid.UUID(retried_progress_url.rsplit("/", 1)[-1])
    assert retry_version_id != source_version_id

    duplicate = client.post(retry_url, data=retry_data, follow_redirects=False)
    assert duplicate.status_code == 303, duplicate.text
    assert duplicate.headers["location"] == retried_progress_url

    with SessionLocal() as session:
        target = session.get(Target, target_id)
        assert target is not None and target.project_id == uuid.UUID(project_id)
        project_targets = list(
            session.scalars(select(Target).where(Target.project_id == target.project_id))
        )
        assert [item.id for item in project_targets] == [target_id]
        versions = list(
            session.scalars(
                select(TargetVersion)
                .where(TargetVersion.target_id == target_id)
                .order_by(TargetVersion.version_no)
            )
        )
        assert [version.id for version in versions] == [
            source_version_id,
            retry_version_id,
        ]
        persisted_source = versions[0]
        assert {
            "version_no": persisted_source.version_no,
            "name": persisted_source.name,
            "state": persisted_source.state,
            "config": persisted_source.config,
            "build_sha": persisted_source.build_sha,
            "secret_ref": persisted_source.secret_ref,
            "endpoint_fingerprint": persisted_source.endpoint_fingerprint,
            "last_validation": persisted_source.last_validation,
            "validated_at": persisted_source.validated_at,
            "updated_at": persisted_source.updated_at,
        } == source_snapshot

        retry_version = versions[1]
        assert retry_version.state == "VALIDATING"
        assert retry_version.secret_ref is None
        assert retry_version.config["headers"] == {"X-Retry-New": "new-header-only"}
        assert source_header_name not in json.dumps(retry_version.config)
        assert source_header_value not in json.dumps(retry_version.config)
        retry_jobs = [
            job
            for job in session.scalars(select(Job))
            if job.payload_json.get("operation") == "validate_target"
            and job.payload_json.get("target_version_id") == str(retry_version_id)
        ]
        assert len(retry_jobs) == 1
        retry_job = retry_jobs[0]
        retry_intent = GuidedHttpRunIntent.model_validate(
            retry_job.payload_json[GUIDED_HTTP_RUN_INTENT_KEY]
        )
        assert retry_job.payload_json["test_case_id"] == str(source_dry_case_id)
        assert retry_intent.operation_id == uuid.UUID(retry_operation_id)
        assert retry_intent.target_version_id == retry_version_id
        assert retry_intent.target_endpoint_fingerprint == (
            retry_version.endpoint_fingerprint
        )
        assert retry_intent.project_id == source_intent.project_id
        assert retry_intent.golden_set_version_id == source_intent.golden_set_version_id
        assert retry_intent.golden_set_checksum == source_intent.golden_set_checksum
        assert retry_intent.baseline_run_id == source_intent.baseline_run_id
        assert retry_intent.baseline_run_id is None
        assert retry_intent.evaluation_scope == source_intent.evaluation_scope == "SMOKE"
        assert retry_intent.selected_case_ids == source_intent.selected_case_ids
        assert retry_intent.limits == source_intent.limits
        assert retry_intent.gate_policy == source_intent.gate_policy
        assert retry_intent.enable_judge == source_intent.enable_judge
        assert retry_intent.enable_judge is False
        retry_audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.action == "guided_http.retry_authorized",
                    AuditLog.entity_id == retry_version_id,
                )
            )
        )
        assert len(retry_audits) == 1
        audit_details = retry_audits[0].details
        assert {"endpoint_url", "headers", "secret_ref", "secret_header"}.isdisjoint(
            audit_details
        )
        rendered_audit = json.dumps(audit_details)
        assert source_header_name not in rendered_audit
        assert source_header_value not in rendered_audit
        assert source_secret_ref not in rendered_audit
        assert source_secret_header not in rendered_audit
