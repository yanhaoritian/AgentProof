from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from starlette.requests import Request

from agentproof.api.routes import ui_day3
from agentproof.application.report_access import ReportNotFoundError
from agentproof.domain.enums import EvaluationRunState


def _request(path: str) -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 80),
            "root_path": "",
        }
    )


def _render(name: str, context: dict[str, object]) -> str:
    response = ui_day3._render_day3(_request(f"/test/{name}"), name, context)
    return response.body.decode("utf-8")


def test_run_list_only_offers_completed_checksum_valid_v02_reports_as_baselines(
    monkeypatch,
) -> None:
    project_id = uuid.uuid4()
    project = SimpleNamespace(id=project_id, name="Synthetic project")
    valid = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=project_id,
        state="COMPLETED",
        mode="DEMO",
        baseline_run_id=None,
        retry_of_run_id=None,
        created_at=SimpleNamespace(isoformat=lambda: "2026-08-05T00:00:00+00:00"),
    )
    running = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=project_id,
        state="RUNNING",
        mode="DEMO",
        baseline_run_id=None,
        retry_of_run_id=None,
        created_at=SimpleNamespace(isoformat=lambda: "2026-08-05T00:01:00+00:00"),
    )
    missing_report = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=project_id,
        state="COMPLETED",
        mode="DEMO",
        baseline_run_id=None,
        retry_of_run_id=None,
        created_at=SimpleNamespace(isoformat=lambda: "2026-08-05T00:02:00+00:00"),
    )
    report_by_run = {
        valid.id: (
            SimpleNamespace(id=uuid.uuid4()),
            SimpleNamespace(
                decision="GO",
                confidence="HIGH",
                report_version="0.2",
            ),
        ),
        running.id: (
            SimpleNamespace(id=uuid.uuid4()),
            SimpleNamespace(
                decision="NEEDS_REVIEW",
                confidence="LOW",
                report_version="0.2",
            ),
        ),
    }

    def load_report(_session, run_id):
        if run_id not in report_by_run:
            raise ReportNotFoundError("missing")
        return report_by_run[run_id]

    session = MagicMock()
    session.get.return_value = project
    session.scalars.side_effect = [[valid, running, missing_report], []]
    session.execute.return_value = []
    monkeypatch.setattr(ui_day3, "load_report_document_by_run", load_report)

    context = ui_day3._run_list_context(session, project_id)

    assert [item["id"] for item in context["baseline_runs"]] == [str(valid.id)]
    assert context["runs"][0]["report"]["detail_url"].startswith("/ui/reports/")
    assert context["runs"][2]["report"] is None


def test_run_templates_expose_optional_baseline_report_comparison_and_retry_api() -> None:
    run_id = str(uuid.uuid4())
    report_id = str(uuid.uuid4())
    baseline_id = str(uuid.uuid4())
    base_context = {
        "project_name": "Synthetic project",
        "project_id": str(uuid.uuid4()),
        "targets_url": "/ui/projects/project/targets",
        "create_run_url": "/ui/projects/project/runs",
        "runs": [],
        "golden_sets": [
            {"id": str(uuid.uuid4()), "name": "Golden", "version_no": 1, "checksum": "a" * 64}
        ],
        "target_versions": [
            {"id": str(uuid.uuid4()), "name": "Demo v1", "mode": "DEMO"}
        ],
        "baseline_runs": [
            {
                "id": baseline_id,
                "decision": "GO",
                "confidence": "HIGH",
                "created_at": "2026-08-05T00:00:00+00:00",
            }
        ],
    }
    index_html = _render("runs/index.html", base_context)
    assert 'name="baseline_run_id"' in index_html
    assert f'<option value="{baseline_id}">' in index_html
    assert "不进行版本比较" in index_html

    detail_html = _render(
        "runs/detail.html",
        {
            "project_name": "Synthetic project",
            "runs_url": "/ui/projects/project/runs",
            "run": {
                "id": run_id,
                "state": "COMPLETED",
                "mode": "DEMO",
                "created_at": "2026-08-05T00:00:00+00:00",
                "updated_at": "2026-08-05T00:01:00+00:00",
                "baseline_run_id": baseline_id,
                "retry_of_run_id": None,
            },
            "target_name": "Demo",
            "target_version_name": "v1",
            "golden_set_name": "Golden",
            "cases": [],
            "events": [],
            "captured_case_count": 1,
            "total_case_count": 1,
            "run_progress": ui_day3._run_progress_view("COMPLETED"),
            "run_progress_state_map_json": ui_day3._run_progress_state_map_json(),
            "cancel_allowed": False,
            "report": {
                "id": report_id,
                "decision": "NO_GO",
                "confidence": "HIGH",
                "report_version": "0.2",
                "detail_url": f"/ui/reports/{report_id}",
            },
            "comparison": {
                "id": str(uuid.uuid4()),
                "strictly_comparable": True,
                "paired_case_count": 1,
                "detail_url": f"/ui/reports/{report_id}#comparison",
            },
            "retry_allowed": True,
            "retryable_cases": [{"stable_key": "CASE-001", "outcome": "FAIL"}],
            "retry_url": f"/v1/runs/{run_id}/retry",
            "retry_idempotency_key": "ui-day3-run-retry-test",
            "baseline_run_url": f"/ui/runs/{baseline_id}",
            "events_url": f"/v1/runs/{run_id}/events",
            "limits_json": "{}",
            "gate_policy_json": "{}",
            "snapshot_json": "{}",
            "summary_json": "{}",
        },
    )
    assert f'href="/ui/reports/{report_id}"' in detail_html
    assert "data-validated-report-link" in detail_html
    assert f'href="/ui/reports/{report_id}#comparison"' in detail_html
    assert f'action="/v1/runs/{run_id}/retry"' in detail_html
    assert 'data-idempotency-key="ui-day3-run-retry-test"' in detail_html


def test_run_detail_keeps_streaming_after_capture_and_refreshes_for_validated_report() -> None:
    run_id = str(uuid.uuid4())
    detail_html = _render(
        "runs/detail.html",
        {
            "project_name": "Synthetic project",
            "runs_url": "/ui/projects/project/runs",
            "run": {
                "id": run_id,
                "state": "CHECKING",
                "mode": "DEMO",
                "created_at": "2026-08-05T00:00:00+00:00",
                "updated_at": "2026-08-05T00:01:00+00:00",
                "baseline_run_id": None,
                "retry_of_run_id": None,
            },
            "target_name": "Demo",
            "target_version_name": "v1",
            "golden_set_name": "Golden",
            "cases": [],
            "events": [],
            "captured_case_count": 1,
            "total_case_count": 1,
            "run_progress": ui_day3._run_progress_view("CHECKING"),
            "run_progress_state_map_json": ui_day3._run_progress_state_map_json(),
            "cancel_allowed": False,
            "report": None,
            "report_problem": None,
            "comparison": None,
            "comparison_problem": None,
            "comparison_pending": False,
            "retry_allowed": False,
            "retryable_cases": [],
            "retry_unavailable_reason": "Run 尚未完成。",
            "events_url": f"/v1/runs/{run_id}/events",
            "limits_json": "{}",
            "gate_policy_json": "{}",
            "snapshot_json": "{}",
            "summary_json": "{}",
        },
    )

    assert 'data-watch-run="true"' in detail_html
    assert "当前阶段：<span id=\"run-stage-label\">规则</span>" in detail_html
    assert "正在执行冻结的确定性 Checker" in detail_html
    assert detail_html.count("data-run-stage=") == 6
    assert '<progress id="run-progress"' not in detail_html
    assert "次级执行信息：Runner 已捕获 1 / 1 条" in detail_html
    assert "不按耗时、Case 条数或预测值生成百分比" in detail_html
    assert "updateRunProgress(data.state)" in detail_html
    assert 'id="auto-open-report"' in detail_html
    assert "报告通过完整性校验后自动打开" in detail_html
    assert (
        'const terminalEvents = new Set(["run.completed", "run.cancelled", "run.failed"]);'
        in detail_html
    )
    assert '"run.capture_completed", "run.checkers_dispatched"' in detail_html
    assert '"run.completed", "run.cancelled", "run.failed"' in detail_html
    assert "window.location.reload()" in detail_html
    assert 'data-guided-run="false"' in detail_html
    assert "window.location.replace(validatedReportLink.href)" in detail_html


def test_completed_guided_run_auto_opens_validated_report_once_without_history_loop() -> None:
    run_id = str(uuid.uuid4())
    report_id = str(uuid.uuid4())
    detail_html = _render(
        "runs/detail.html",
        {
            "project_name": "Synthetic guided project",
            "runs_url": "/ui/projects/project/runs",
            "run": {
                "id": run_id,
                "state": "COMPLETED",
                "mode": "LIVE_HTTP",
                "created_at": "2026-08-23T00:00:00+00:00",
                "updated_at": "2026-08-23T00:01:00+00:00",
                "baseline_run_id": None,
                "retry_of_run_id": None,
            },
            "target_name": "Synthetic HTTP Target",
            "target_version_name": "v1",
            "golden_set_name": "Synthetic Golden",
            "cases": [],
            "events": [],
            "captured_case_count": 1,
            "total_case_count": 1,
            "run_progress": ui_day3._run_progress_view("COMPLETED"),
            "run_progress_state_map_json": ui_day3._run_progress_state_map_json(),
            "guided_scope": {
                "code": "SMOKE",
                "label": "快速冒烟",
                "selected_case_count": 1,
                "golden_case_count": 30,
            },
            "cancel_allowed": False,
            "report": {
                "id": report_id,
                "decision": "NEEDS_REVIEW",
                "confidence": "LOW",
                "report_version": "0.2",
                "detail_url": f"/ui/reports/{report_id}",
            },
            "comparison": None,
            "comparison_pending": False,
            "retry_allowed": False,
            "retryable_cases": [],
            "retry_unavailable_reason": "没有可安全重试的失败项。",
            "events_url": f"/v1/runs/{run_id}/events",
            "limits_json": "{}",
            "gate_policy_json": "{}",
            "snapshot_json": "{}",
            "summary_json": "{}",
        },
    )

    assert 'data-guided-run="true"' in detail_html
    assert f'href="/ui/reports/{report_id}" data-validated-report-link' in detail_html
    assert "const autoOpenEnabled = savedPreference !== \"0\";" in detail_html
    assert 'root.dataset.guidedRun === "true"' in detail_html
    assert "!alreadyAutoOpened" in detail_html
    assert "window.sessionStorage.setItem(openedKey, validatedReportLink.href);" in (
        detail_html
    )
    assert "window.location.replace(validatedReportLink.href);" in detail_html
    assert "window.sessionStorage.removeItem(redirectKey);" in detail_html


def test_run_progress_projection_covers_every_persisted_state_without_percentages() -> None:
    state_map = json.loads(ui_day3._run_progress_state_map_json())
    assert set(state_map) == {state.value for state in EvaluationRunState}

    expected_phase_indexes = {
        "CREATED": 0,
        "QUEUED": 0,
        "PREPARING": 0,
        "RUNNING": 1,
        "CHECKING": 2,
        "JUDGING": 3,
        "DIAGNOSING": 4,
        "COMPARING": 4,
        "REPORTING": 5,
        "COMPLETED": 6,
        "CANCEL_REQUESTED": None,
        "CANCELLED": None,
        "FAILED": None,
    }
    for state, phase_index in expected_phase_indexes.items():
        view = ui_day3._run_progress_view(state)
        assert view["phase_index"] == phase_index
        assert [stage["label"] for stage in view["stages"]] == [
            "准备",
            "调用",
            "规则",
            "Judge",
            "归因 / 比较",
            "报告",
        ]
        assert "percent" not in view
        assert "percentage" not in view

    assert all(
        stage["status"] == "complete"
        for stage in ui_day3._run_progress_view("COMPLETED")["stages"]
    )
    assert all(
        stage["status"] == "pending"
        for stage in ui_day3._run_progress_view("FAILED")["stages"]
    )


def test_run_form_passes_selected_baseline_to_create_run(monkeypatch) -> None:
    project_id = uuid.uuid4()
    golden_id = uuid.uuid4()
    target_version_id = uuid.uuid4()
    target_id = uuid.uuid4()
    baseline_id = uuid.uuid4()
    created_run_id = uuid.uuid4()
    session = MagicMock()
    session.get.side_effect = [
        SimpleNamespace(id=target_version_id, target_id=target_id),
        SimpleNamespace(id=target_id, adapter_type="DEMO"),
    ]
    observed = {}

    def create_run(_session, **kwargs):
        observed.update(kwargs)
        return SimpleNamespace(response={"id": str(created_run_id)})

    monkeypatch.setattr(ui_day3, "create_run", create_run)
    response = ui_day3.create_run_from_form(
        project_id=project_id,
        request=_request(f"/ui/projects/{project_id}/runs"),
        golden_set_version_id=golden_id,
        target_version_id=target_version_id,
        baseline_run_id=str(baseline_id),
        max_cases=10,
        max_concurrency=2,
        case_timeout_ms=20_000,
        budget_units=20_000,
        judge_mode="enabled",
        critical_case_pass_rate=1.0,
        overall_pass_rate=0.9,
        max_critical_regressions=0,
        max_infra_error_rate=0.02,
        session=session,
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/ui/runs/{created_run_id}"
    assert observed["command"].baseline_run_id == baseline_id


def test_retry_ui_uses_frozen_effective_verdict_keys_not_automatic_outcomes(
    monkeypatch,
) -> None:
    source = SimpleNamespace(state="COMPLETED")
    cases = [
        {
            "stable_key": "AUTO-PASS-HUMAN-FAIL",
            "processing_state": "TERMINAL",
            "outcome": "PASS",
        },
        {
            "stable_key": "AUTO-FAIL-HUMAN-PASS",
            "processing_state": "TERMINAL",
            "outcome": "FAIL",
        },
    ]
    monkeypatch.setattr(
        ui_day3,
        "load_retryable_case_stable_keys",
        lambda _session, _source: frozenset({"AUTO-PASS-HUMAN-FAIL"}),
    )

    retryable, problem = ui_day3._retryable_ui_cases(
        MagicMock(),
        source,
        cases,
        {"report_version": "0.2"},
    )

    assert retryable == [{"stable_key": "AUTO-PASS-HUMAN-FAIL"}]
    assert problem is None


def test_report_action_projection_translates_frozen_facts_and_caps_failures() -> None:
    execution_ids = [str(uuid.uuid4()) for _ in range(4)]
    cases = [
        {
            "id": execution_ids[index],
            "stable_key": f"CASE-{index + 1:03d}",
            "outcome": "FAIL",
            "detail_url": f"/ui/case-executions/{execution_ids[index]}",
        }
        for index in range(4)
    ]
    payload = {
        "decision": "NO_GO",
        "confidence": "HIGH",
        "gate_reasons": [
            "CONFIRMED_CRITICAL_FAILURE",
            "JUDGE_RELIABILITY_INSUFFICIENT",
        ],
        "scope": {
            "target_version": "candidate-v2",
            "golden_set_version": "golden-v1",
            "valid_cases": 4,
            "invalid_cases": 0,
            "inconclusive_cases": 0,
        },
        "metrics": {
            "total_cases": 4,
            "passed_cases": 0,
            "failed_cases": 4,
        },
        "risk_summary": {
            "representative_failures": [
                {
                    "stable_key": f"CASE-{index + 1:03d}",
                    "outcome": "FAIL",
                    "severity": "CRITICAL" if index == 0 else "HIGH",
                    "reason": "WRONG_TOOL: 冻结证据显示调用了错误工具",
                    "owner": "TARGET_AGENT",
                    "recommendations": ["限制工具 allowlist"],
                }
                for index in range(4)
            ]
        },
        "judge_calibration": {
            "status": "NOT_MEASURED",
            "labelled_cases": 0,
        },
    }

    projected = ui_day3._report_action_context(
        payload,
        cases=cases,
        human_reviews=[{"case_execution_id": execution_ids[0]}],
    )

    assert projected["decision_view"]["label"] == "暂不通过"
    assert projected["confidence_view"]["label"] == "可信度：高"
    assert projected["gate_reason_items"][0]["label"].startswith(
        "存在已确认的 Critical 失败"
    )
    assert len(projected["representative_failures"]) == 3
    assert projected["representative_failures"][0] == {
        "stable_key": "CASE-001",
        "outcome": "FAIL",
        "severity": "CRITICAL",
        "problem": "工具选择错误",
        "evidence": "冻结证据显示调用了错误工具",
        "owner": "待测 Agent",
        "recommendations": ["限制工具 allowlist"],
        "detail_url": f"/ui/case-executions/{execution_ids[0]}",
    }
    assert projected["next_review_case"]["stable_key"] == "CASE-002"
    assert projected["next_review_case"]["already_reviewed"] is False


def test_report_action_projection_discloses_one_case_smoke_scope() -> None:
    payload = {
        "decision": "GO",
        "confidence": "MEDIUM",
        "gate_reasons": [],
        "scope": {
            "target_version": "candidate-v2",
            "golden_set_version": "golden-v1",
            "valid_cases": 1,
            "invalid_cases": 0,
            "inconclusive_cases": 0,
        },
        "metrics": {"total_cases": 1, "passed_cases": 1, "failed_cases": 0},
        "risk_summary": {"representative_failures": []},
        "judge_calibration": {"status": "NOT_MEASURED", "labelled_cases": 0},
        "version_snapshot": {
            "evaluation_scope": "SMOKE",
            "selected_case_count": 1,
            "golden_case_count": 30,
        },
    }

    projected = ui_day3._report_action_context(
        payload,
        cases=[],
        human_reviews=[],
    )

    assert projected["is_guided_smoke"] is True
    assert projected["decision_view"]["label"] == "冒烟通过"
    assert "下一步运行整套 Golden" in projected["decision_view"]["action"]
    assert projected["actual_scope"]["evaluation_scope_label"] == "快速冒烟"
    assert projected["actual_scope"]["golden_case_count"] == 30
    assert any(
        "不能替代整套 Golden 验收" in item
        for item in projected["limitation_items"]
    )


def test_internal_report_template_has_five_sections_and_no_store_headers() -> None:
    report_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    golden_id = str(uuid.uuid4())
    malicious = '<script>window.reportEvidenceExecuted=true</script>'
    context = {
        "project_name": "Synthetic project",
        "runs_url": "/ui/projects/project/runs",
        "run_url": f"/ui/runs/{run_id}",
        "report": {
            "id": report_id,
            "run_id": run_id,
            "decision": "NO_GO",
            "confidence": "HIGH",
            "report_version": "0.2",
            "checksum": "b" * 64,
            "gate_reasons": [malicious],
            "limitations": [],
            "baseline_version_snapshot": None,
        },
        "decision_view": {
            "code": "NO_GO",
            "label": "暂不通过",
            "summary": "冻结报告判定当前版本不通过。",
            "action": "先复核代表问题，再运行新的评测。",
        },
        "confidence_view": {
            "label": "可信度：高",
            "detail": "只适用于本次冻结范围。",
            "judge_status_label": "Judge 可靠性尚未测量",
            "labelled_cases": 0,
        },
        "actual_scope": {
            "target_version": "candidate-v2",
            "golden_set_version": "golden-v1",
            "total_cases": 1,
            "valid_cases": 1,
            "invalid_cases": 0,
            "inconclusive_cases": 0,
            "passed_cases": 0,
            "failed_cases": 1,
            "evaluation_scope": "SMOKE",
            "evaluation_scope_label": "快速冒烟",
            "golden_case_count": 30,
        },
        "is_guided_smoke": True,
        "full_evaluation_url": (
            "/ui/projects/project/quick-connect?evaluation_scope=full"
            f"&golden_set_version_id={golden_id}"
        ),
        "regression_evaluation_url": (
            f"/ui/projects/project/quick-connect?evaluation_scope=smoke"
            f"&baseline_run_id={run_id}"
        ),
        "gate_reason_items": [
            {
                "code": "CONFIRMED_CRITICAL_FAILURE",
                "label": "存在已确认的 Critical 失败。",
            }
        ],
        "representative_failures": [
            {
                "stable_key": "CASE-001",
                "outcome": "FAIL",
                "severity": "CRITICAL",
                "problem": "工具选择错误",
                "evidence": malicious,
                "owner": "待测 Agent",
                "recommendations": ["修正工具选择"],
                "detail_url": "/ui/case-executions/case-1",
            }
        ],
        "next_review_case": {
            "stable_key": "CASE-001",
            "detail_url": "/ui/case-executions/case-1",
            "already_reviewed": False,
        },
        "failed_cases": [],
        "human_reviews": [],
        "comparison": None,
        "comparison_problem": None,
        "baseline_run_id": None,
        "shares": [],
        "share_problem": False,
        "share_create_url": f"/v1/reports/{report_id}/shares",
        "share_idempotency_key": "ui-day3-report-share-test",
        "share_ttl_hours": 24,
        "share_ttl_valid": True,
        "downloads": [
            {"format": "json", "url": f"/v1/reports/{report_id}/download?format=json"},
            {"format": "html", "url": f"/v1/reports/{report_id}/download?format=html"},
        ],
        "metrics_json": "{}",
        "risk_summary_json": "{}",
        "scope_json": "{}",
        "paired_changes_json": "{}",
        "judge_calibration_json": "{}",
        "version_snapshot_json": "{}",
        "baseline_version_snapshot_json": "null",
        "resource_statistics_json": "{}",
        "methodology_json": "{}",
        "comparison_raw_pairs_json": "",
        "comparison_categories_json": "",
        "comparison_statistics_json": "",
        "report_payload_json": '{"decision":"NO_GO"}',
    }

    response = ui_day3._render_internal_report(_request(f"/ui/reports/{report_id}"), context)
    html = response.body.decode("utf-8")

    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert 'role="tablist"' in html
    assert html.count('role="tab"') == 5
    assert html.count('role="tabpanel"') == 5
    for anchor in ("overview", "failures", "reviews", "comparison", "sharing"):
        assert f'href="#{anchor}"' in html
        assert f'id="{anchor}"' in html
    assert f'action="/v1/reports/{report_id}/shares"' in html
    assert f'href="/v1/reports/{report_id}/download?format=json"' in html
    assert "行动概览" in html
    assert "本次实际范围" in html
    assert "这是快速冒烟报告，不是完整验收" in html
    assert "Golden 共 30 条" in html
    assert "evaluation_scope=full" in html
    assert f"golden_set_version_id={golden_id}" in html
    assert "用相同冒烟范围测试下一版本" in html
    assert f"baseline_run_id={run_id}" in html
    assert (
        f"evaluation_scope=full&amp;baseline_run_id={run_id}" not in html
    )
    assert "可信度与限制" in html
    assert "为什么得到这个结论" in html
    assert "存在已确认的 Critical 失败。" in html
    assert html.count("data-representative-failure") == 1
    for label in ("问题", "证据", "责任方", "建议"):
        assert f"<dt>{label}</dt>" in html
    assert 'href="/ui/case-executions/case-1">复核下一个 Case</a>' in html
    assert "<details data-advanced-evidence>" in html
    assert "高级证据：查看 checksum 校验后的原始结构化 JSON" in html
    assert "报告完成后追加的人工复核用于 Judge 校准和后续 Run" in html
    assert malicious not in html
    assert "&lt;script&gt;window.reportEvidenceExecuted=true&lt;/script&gt;" in html

    context["is_guided_smoke"] = False
    context["actual_scope"]["evaluation_scope"] = "FULL"
    context["actual_scope"]["evaluation_scope_label"] = "完整验收"
    context["full_evaluation_url"] = None
    context["regression_evaluation_url"] = (
        f"/ui/projects/project/quick-connect?evaluation_scope=full"
        f"&baseline_run_id={run_id}"
    )
    full_response = ui_day3._render_internal_report(
        _request(f"/ui/reports/{report_id}"),
        context,
    )
    full_html = full_response.body.decode("utf-8")
    assert "用相同完整范围测试下一版本" in full_html
    assert f"baseline_run_id={run_id}" in full_html


def test_ui_api_forms_send_idempotency_headers() -> None:
    script = (Path(__file__).parents[2] / "web" / "static" / "app.js").read_text(
        encoding="utf-8"
    )

    assert '"Idempotency-Key": form.dataset.idempotencyKey' in script
    assert 'form[data-run-retry]' in script
    assert 'form[data-report-share]' in script
    assert 'form[data-share-revoke]' in script
    assert 'root.querySelectorAll("[data-report-tabs]")' in script
