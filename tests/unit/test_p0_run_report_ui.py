from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from starlette.requests import Request

from agentproof.api.routes import ui_day3
from agentproof.application.report_access import ReportNotFoundError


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
    assert f'href="/ui/reports/{report_id}#comparison"' in detail_html
    assert f'action="/v1/runs/{run_id}/retry"' in detail_html
    assert 'data-idempotency-key="ui-day3-run-retry-test"' in detail_html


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


def test_internal_report_template_has_five_sections_and_no_store_headers() -> None:
    report_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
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
    assert malicious not in html
    assert "&lt;script&gt;window.reportEvidenceExecuted=true&lt;/script&gt;" in html


def test_ui_api_forms_send_idempotency_headers() -> None:
    script = (Path(__file__).parents[2] / "web" / "static" / "app.js").read_text(
        encoding="utf-8"
    )

    assert '"Idempotency-Key": form.dataset.idempotencyKey' in script
    assert 'form[data-run-retry]' in script
    assert 'form[data-report-share]' in script
    assert 'form[data-share-revoke]' in script
    assert 'root.querySelectorAll("[data-report-tabs]")' in script
