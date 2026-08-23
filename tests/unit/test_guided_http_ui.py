from __future__ import annotations

import asyncio
import html as html_lib
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from starlette.requests import Request

from agentproof.adapters.judges.factory import JudgeConfigurationError
from agentproof.api.routes import ui_guided_http
from agentproof.application.guided_http_run import (
    GuidedHttpBaseline,
    GuidedHttpRunError,
    GuidedHttpRunProgress,
    GuidedRunLimits,
)
from agentproof.domain.enums import GuidedHttpRunStatus, JobState
from agentproof.domain.gate_policy import GatePolicy
from agentproof.infrastructure.db.models import (
    GoldenSetVersion,
    Project,
    SpecVersion,
    Target,
    TargetVersion,
)


def _request(path: str, *, method: str = "GET", hx: bool = False) -> Request:
    headers = [(b"x-request-id", b"guided-http-ui-unit-test")]
    if hx:
        headers.append((b"hx-request", b"true"))
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 80),
            "root_path": "",
        }
    )


def _settings(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        allowed_target_host_set=frozenset({"allowlisted.example"}),
        allowed_target_port_set=frozenset({443}),
        allow_http_targets=False,
        allowed_http_target_host_set=frozenset(),
        allowed_private_target_host_set=frozenset(),
        artifact_root=tmp_path / "artifacts",
        run_budget_units=200_000,
        control_evaluator_mode="template",
        control_evaluator_model="gpt-5.6",
        control_evaluator_base_url="https://api.openai.com",
    )


def _suite() -> dict[str, object]:
    return {
        "id": str(uuid.uuid4()),
        "project_id": str(uuid.uuid4()),
        "project_name": "Synthetic project",
        "name": "golden-v1",
        "version_no": 1,
        "checksum": "a" * 64,
        "case_count": 30,
        "evaluable_case_count": 18,
        "rule_evaluable_case_count": 20,
        "non_evaluable_case_count": 12,
        "evidence_reason_case_counts": {"RULE_EVIDENCE_LEVEL_TOO_LOW": 12},
        "dry_run_case_id": str(uuid.uuid4()),
        "dry_run_case_key": "case-001",
        "dry_run_case_severity": "HIGH",
    }


def _evaluable_case(
    case_id: uuid.UUID,
    stable_key: str = "case-001",
    severity: str = "HIGH",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=case_id,
        stable_key=stable_key,
        severity=severity,
        checker_plan=[
            {
                "checker_key": "required_answer",
                "checker_type": "required_facts",
                "version": "builtin-v1",
                "severity": "HIGH",
                "parameters": {
                    "target": "final_text",
                    "required_values": ["synthetic fact"],
                },
            }
        ],
        rubric=[
            {
                "criterion_id": "answer_contract",
                "type": "hard_rule",
                "checker_keys": ["required_answer"],
                "evidence_min_level": 2,
            }
        ],
    )


def _page_context(
    suite: dict[str, object],
    *,
    operation_id: str,
    errors: list[str] | None = None,
    values: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "suites": [suite],
        "selected_suite": suite,
        "values": values or {"golden_set_version_id": suite["id"]},
        "form_errors": errors or [],
        "operation_id": operation_id,
        "http_policy": {
            "allowed_hosts": ["allowlisted.example"],
            "allowed_ports": [443],
            "allow_http": False,
            "http_hosts": [],
            "private_hosts": [],
        },
        "default_budget_units": 200_000,
        "max_budget_units": 200_000,
        "control_evaluator_mode": "template",
        "control_evaluator_label": "template / offline-exact-evidence-v1",
        "create_url": "/ui/test-my-agent",
        "projects_url": "/ui/projects",
        "new_project_url": "/ui/projects/new",
        "nav_items": [],
    }


def test_guided_http_form_is_one_page_safe_and_uses_uuid_command(
    monkeypatch,
    tmp_path: Path,
) -> None:
    suite = _suite()
    monkeypatch.setattr(ui_guided_http, "get_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr(ui_guided_http, "_eligible_suites", lambda _session: [suite])

    response = ui_guided_http.guided_http_page(
        _request("/ui/test-my-agent"),
        session=MagicMock(),
    )
    html = html_lib.unescape(response.body.decode("utf-8"))

    assert response.status_code == 200
    assert 'action="/ui/test-my-agent"' in html
    assert re.search(r'/static/app\.css\?v=[0-9a-f]{12}', html)
    assert re.search(r'/static/app\.js\?v=[0-9a-f]{12}', html)
    assert 'class="stepper stepper--four"' in html
    assert '<details class="card guided-policy-details"' in html
    assert not re.search(
        r'<details class="card guided-policy-details"[^>]*\sopen(?:\s|=|>)',
        html,
    )
    match = re.search(r'name="operation_id" value="([^"]+)"', html)
    assert match is not None
    uuid.UUID(match.group(1))
    assert 'name="max_concurrency" value="1"' in html
    assert 'name="evaluation_scope" value="smoke"' in html
    assert 'name="evaluation_scope" value="full"' in html
    assert "不代表整套验收" in html
    assert "18 条可支持规则与当前 Judge 形成二元结论" in html
    assert 'name="endpoint_url"' in html
    assert "Endpoint 是你的 Agent 后端" in html
    assert "不是 Judge 模型地址" in html
    assert "同一 Docker Compose 网络" in html
    assert "宿主机上的本地服务" in html
    assert "远程测试环境" in html
    assert "http://my-agent:8080/agentproof/invoke" in html
    assert "http://host.docker.internal:8080/invoke" in html
    assert "https://agent-test.example/invoke" in html
    for preview in (
        "canonical-request-preview",
        "canonical-response-preview",
        "generic-request-preview",
        "generic-response-preview",
        "openai-request-preview",
        "openai-response-preview",
    ):
        assert re.search(rf'id="{preview}"[^>]*readonly', html)
    assert '"fixture_refs": ["synthetic-fixture-v1"]' in html
    assert '"input": "请回答测试问题"' in html
    assert '"choices": [{"message":' in html
    assert "Idempotency-Key" in html
    assert "X-AgentProof-Run-Id" in html
    assert "X-AgentProof-Case-Id" in html
    assert 'name="secret_ref"' in html
    assert 'name="secret_value"' not in html
    assert 'name="api_key"' not in html
    for field in ("declared_read_only", "test_environment", "auto_run_authorized"):
        assert re.search(rf'name="{field}"[^>]*required', html)
        assert not re.search(rf'name="{field}"[^>]*checked', html)


def test_project_quick_connect_locks_report_backed_baseline_without_copying_endpoint(
    monkeypatch,
    tmp_path: Path,
) -> None:
    suite = _suite()
    project_id = uuid.UUID(str(suite["project_id"]))
    golden_id = uuid.UUID(str(suite["id"]))
    baseline_id = uuid.uuid4()
    case_id = uuid.uuid4()
    baseline = GuidedHttpBaseline(
        run=SimpleNamespace(id=baseline_id, golden_set_version_id=golden_id),
        report_checksum="c" * 64,
        evaluation_scope="SMOKE",
        selected_case_ids=(case_id,),
        selected_case_stable_keys=("case-001",),
        golden_case_count=30,
        limits=GuidedRunLimits(max_cases=1, budget_units=1_234),
        gate_policy=GatePolicy(),
        enable_judge=True,
    )
    monkeypatch.setattr(ui_guided_http, "get_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr(ui_guided_http, "_eligible_suites", lambda _session: [suite])
    monkeypatch.setattr(
        ui_guided_http,
        "load_guided_http_baseline",
        lambda _session, **kwargs: baseline,
    )

    response = ui_guided_http.project_guided_http_page(
        project_id,
        _request(f"/ui/projects/{project_id}/quick-connect"),
        evaluation_scope="full",
        baseline_run_id=baseline_id,
        session=MagicMock(),
    )
    html = html_lib.unescape(response.body.decode("utf-8"))

    assert response.status_code == 200
    assert 'data-guided-baseline' in html
    assert f'name="baseline_run_id" value="{baseline_id}"' in html
    assert f'name="golden_set_version_id" value="{golden_id}"' in html
    assert 'name="evaluation_scope" value="smoke"' in html
    assert 'value="full" checked' not in html
    assert re.search(r'id="guided-golden"[^>]*disabled', html)
    assert 'name="endpoint_url"' in html
    assert 'value="https://' not in re.search(
        r'<input id="guided-endpoint"[^>]+>', html
    ).group(0)
    assert "Endpoint、Header 和 Secret 不会从基线复制" in html


def test_project_quick_connect_rejects_invalid_baseline_without_disclosure(
    monkeypatch,
    tmp_path: Path,
) -> None:
    suite = _suite()
    project_id = uuid.UUID(str(suite["project_id"]))
    monkeypatch.setattr(ui_guided_http, "get_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr(ui_guided_http, "_eligible_suites", lambda _session: [suite])

    def reject(_session, **kwargs):
        raise GuidedHttpRunError(
            "GUIDED_BASELINE_SCOPE_INVALID",
            "回归基线不存在或不属于当前项目。",
        )

    monkeypatch.setattr(ui_guided_http, "load_guided_http_baseline", reject)

    response = ui_guided_http.project_guided_http_page(
        project_id,
        _request(f"/ui/projects/{project_id}/quick-connect"),
        baseline_run_id=uuid.uuid4(),
        session=MagicMock(),
    )

    assert response.status_code == 409
    assert "回归基线不存在或不属于当前项目" in response.body.decode("utf-8")


def test_project_quick_connect_preselects_exact_requested_golden(
    monkeypatch,
    tmp_path: Path,
) -> None:
    first = _suite()
    project_id = uuid.UUID(str(first["project_id"]))
    second = {
        **_suite(),
        "project_id": str(project_id),
        "project_name": first["project_name"],
        "name": "golden-exact-v2",
    }
    monkeypatch.setattr(ui_guided_http, "get_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr(
        ui_guided_http,
        "_eligible_suites",
        lambda _session: [first, second],
    )

    response = ui_guided_http.project_guided_http_page(
        project_id,
        _request(f"/ui/projects/{project_id}/quick-connect"),
        evaluation_scope="full",
        golden_set_version_id=uuid.UUID(str(second["id"])),
        session=MagicMock(),
    )
    html = html_lib.unescape(response.body.decode("utf-8"))

    assert response.status_code == 200
    assert str(first["id"]) not in html
    assert re.search(
        rf'<option value="{second["id"]}" selected>',
        html,
    )
    assert 'name="evaluation_scope" value="full"' in html


@pytest.mark.parametrize("available", [False, True])
def test_project_quick_connect_exact_golden_fails_closed_when_missing_or_cross_project(
    monkeypatch,
    tmp_path: Path,
    available: bool,
) -> None:
    project_id = uuid.uuid4()
    foreign = _suite()
    requested_id = uuid.UUID(str(foreign["id"]))
    suites = [foreign] if available else []
    monkeypatch.setattr(ui_guided_http, "get_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr(ui_guided_http, "_eligible_suites", lambda _session: suites)

    response = ui_guided_http.project_guided_http_page(
        project_id,
        _request(f"/ui/projects/{project_id}/quick-connect"),
        golden_set_version_id=requested_id,
        session=MagicMock(),
    )

    assert response.status_code == 409
    assert "不存在、不属于当前项目" in response.body.decode("utf-8")


def test_empty_guided_http_page_starts_the_http_onboarding_flow(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(ui_guided_http, "get_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr(ui_guided_http, "_eligible_suites", lambda _session: [])

    response = ui_guided_http.guided_http_page(
        _request("/ui/test-my-agent"),
        session=MagicMock(),
    )
    html = response.body.decode("utf-8")

    assert response.status_code == 200
    assert (
        'href="/ui/projects/new?flow=http&amp;return_to=quick-connect"'
        in html
    )
    assert "创建测试标准" in html


def test_guided_http_form_discloses_external_judge_identity_without_connection_details(
    monkeypatch,
    tmp_path: Path,
) -> None:
    suite = _suite()
    settings = _settings(tmp_path)
    settings.control_evaluator_mode = "openai"
    settings.control_evaluator_model = "synthetic-evaluator-v7"
    settings.control_evaluator_base_url = "https://judge-sensitive.example/internal-v1"
    settings.openai_api_key = "ui-only-secret-sentinel"
    monkeypatch.setattr(ui_guided_http, "get_settings", lambda: settings)
    monkeypatch.setattr(ui_guided_http, "_eligible_suites", lambda _session: [suite])

    response = ui_guided_http.guided_http_page(
        _request("/ui/test-my-agent"),
        session=MagicMock(),
    )
    html = response.body.decode("utf-8")

    assert response.status_code == 200
    assert "openai_responses / synthetic-evaluator-v7" in html
    assert "judge-sensitive.example" not in html
    assert "internal-v1" not in html
    assert "ui-only-secret-sentinel" not in html
    assert 'name="api_key"' not in html


def test_guided_http_error_keeps_safe_connection_fields_but_clears_credentials(
    monkeypatch,
) -> None:
    suite = _suite()
    operation_id = str(uuid.uuid4())
    observed: dict[str, object] = {}

    def page_context(_session, *, values=None, errors=None, operation_id=None):
        observed["values"] = values
        observed["operation_id"] = operation_id
        return _page_context(
            suite,
            operation_id=operation_id,
            errors=errors,
            values=values,
        )

    monkeypatch.setattr(ui_guided_http, "_page_context", page_context)
    create_target = Mock()
    monkeypatch.setattr(ui_guided_http, "create_target", create_target)

    response = asyncio.run(
        ui_guided_http.create_guided_http_evaluation(
            request=_request("/ui/test-my-agent", method="POST"),
            golden_set_version_id=uuid.UUID(str(suite["id"])),
            operation_id=operation_id,
            target_name="synthetic-target",
            version_name="v1",
            endpoint_url="https://allowlisted.example/invoke",
            preset="generic_answer",
            headers_json='{"X-Retry-Sentinel":"must-not-return"}',
            request_mapping_json='{"/input":"case.last_user_message"}',
            response_mapping_json='{"answer":"/result/text"}',
            secret_ref="env:AGENTPROOF_TARGET_SECRET_RETRY_SENTINEL",
            secret_header="Authorization",
            declared_read_only=True,
            test_environment=True,
            auto_run_authorized=False,
            session=MagicMock(),
        )
    )
    html = html_lib.unescape(response.body.decode("utf-8"))

    assert response.status_code == 409
    assert observed["operation_id"] == operation_id
    assert observed["values"]["target_name"] == "synthetic-target"
    assert observed["values"]["version_name"] == "v1"
    assert observed["values"]["endpoint_url"] == "https://allowlisted.example/invoke"
    assert observed["values"]["preset"] == "generic_answer"
    assert observed["values"]["request_mapping_json"] == (
        '{"/input":"case.last_user_message"}'
    )
    assert observed["values"]["response_mapping_json"] == (
        '{"answer":"/result/text"}'
    )
    assert observed["values"].get("headers_json") is None
    assert observed["values"].get("secret_ref") is None
    assert observed["values"].get("secret_header") is None
    assert f'name="operation_id" value="{operation_id}"' in html
    assert 'value="https://allowlisted.example/invoke"' in html
    assert '<option value="generic_answer" selected>' in html
    assert '{"/input":"case.last_user_message"}' in html
    assert '{"answer":"/result/text"}' in html
    assert "must-not-return" not in html
    assert "AGENTPROOF_TARGET_SECRET_RETRY_SENTINEL" not in html
    assert 'name="headers_json" rows="3" maxlength="20000">{}</textarea>' in html
    for field in ("declared_read_only", "test_environment", "auto_run_authorized"):
        assert not re.search(rf'name="{field}"[^>]*checked', html)
    assert "必须明确授权" in html
    create_target.assert_not_called()


def test_safe_retry_values_drop_invalid_or_credential_like_connection_data() -> None:
    values = ui_guided_http._safe_values(
        {
            "golden_set_version_id": str(uuid.uuid4()),
            "target_name": "target-sk-proj-abcdefghijklmnopqrstuvwxyz123456",
            "version_name": "v1",
            "preset": "unsupported-preset",
            "endpoint_url": (
                "https://allowlisted.example/invoke/"
                "sk-proj-abcdefghijklmnopqrstuvwxyz123456"
            ),
            "headers_json": '{"Authorization":"Bearer should-never-return"}',
            "secret_ref": "env:AGENTPROOF_TARGET_SECRET_NEVER_RETURN",
            "secret_header": "Authorization",
            "request_mapping_json": '{"/messages":"case.unsupported_source"}',
            "response_mapping_json": '{"trace":"/trace"}',
        }
    )

    assert "target_name" not in values
    assert "preset" not in values
    assert "endpoint_url" not in values
    assert "headers_json" not in values
    assert "secret_ref" not in values
    assert "secret_header" not in values
    assert "request_mapping_json" not in values
    assert "response_mapping_json" not in values
    assert (
        ui_guided_http._safe_retry_operation_id(
            "sk-proj-abcdefghijklmnopqrstuvwxyz123456"
        )
        is None
    )


def test_invalid_enabled_judge_descriptor_rejects_before_target_or_dry_run_writes(
    monkeypatch,
    tmp_path: Path,
) -> None:
    project_id = uuid.uuid4()
    golden_id = uuid.uuid4()
    spec_id = uuid.uuid4()
    case_id = uuid.uuid4()
    operation_id = str(uuid.uuid4())
    suite = _suite()
    project = SimpleNamespace(id=project_id, workspace_id=uuid.uuid4())
    golden = SimpleNamespace(
        id=golden_id,
        project_id=project_id,
        spec_version_id=spec_id,
        state="APPROVED",
        checksum="a" * 64,
    )
    spec = SimpleNamespace(
        id=spec_id,
        project_id=project_id,
        input_metadata={"target_source": "http_allowlisted"},
    )
    case = _evaluable_case(case_id)
    session = MagicMock()

    def get(model, entity_id):
        if model is GoldenSetVersion and entity_id == golden_id:
            return golden
        if model is Project and entity_id == project_id:
            return project
        if model is SpecVersion and entity_id == spec_id:
            return spec
        return None

    session.get.side_effect = get
    session.scalars.return_value = [case]
    validate_url = Mock()
    create_target = Mock()
    create_version = Mock()
    enqueue_validation = Mock()
    append_audit = Mock()

    def invalid_descriptor(_settings):
        raise JudgeConfigurationError("synthetic descriptor mismatch")

    monkeypatch.setattr(ui_guided_http, "get_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr(ui_guided_http, "build_judge_descriptor", invalid_descriptor)
    monkeypatch.setattr(ui_guided_http, "validate_target_url", validate_url)
    monkeypatch.setattr(ui_guided_http, "create_target", create_target)
    monkeypatch.setattr(ui_guided_http, "create_target_version", create_version)
    monkeypatch.setattr(ui_guided_http, "enqueue_target_validation", enqueue_validation)
    monkeypatch.setattr(ui_guided_http, "append_audit", append_audit)
    monkeypatch.setattr(
        ui_guided_http,
        "_page_context",
        lambda _session, **kwargs: _page_context(
            suite,
            operation_id=kwargs["operation_id"],
            errors=kwargs["errors"],
        ),
    )

    response = asyncio.run(
        ui_guided_http.create_guided_http_evaluation(
            request=_request("/ui/test-my-agent", method="POST"),
            golden_set_version_id=golden_id,
            operation_id=operation_id,
            target_name="synthetic-target",
            version_name="v1",
            endpoint_url="https://allowlisted.example/invoke",
            declared_read_only=True,
            test_environment=True,
            auto_run_authorized=True,
            judge_mode="enabled",
            session=session,
        )
    )

    assert response.status_code == 409
    assert "synthetic descriptor mismatch" in response.body.decode("utf-8")
    validate_url.assert_not_called()
    create_target.assert_not_called()
    create_version.assert_not_called()
    enqueue_validation.assert_not_called()
    append_audit.assert_not_called()


def test_no_binary_evaluable_case_rejects_before_target_write(
    monkeypatch,
) -> None:
    project_id = uuid.uuid4()
    golden_id = uuid.uuid4()
    spec_id = uuid.uuid4()
    case = _evaluable_case(uuid.uuid4())
    operation_id = str(uuid.uuid4())
    project = SimpleNamespace(id=project_id, workspace_id=uuid.uuid4())
    golden = SimpleNamespace(
        id=golden_id,
        project_id=project_id,
        spec_version_id=spec_id,
        state="APPROVED",
        checksum="a" * 64,
    )
    spec = SimpleNamespace(
        id=spec_id,
        project_id=project_id,
        input_metadata={"target_source": "http_allowlisted"},
    )
    session = MagicMock()

    def get(model, entity_id):
        return {
            (GoldenSetVersion, golden_id): golden,
            (Project, project_id): project,
            (SpecVersion, spec_id): spec,
        }.get((model, entity_id))

    session.get.side_effect = get
    session.scalars.return_value = [case]
    create_target = Mock()
    monkeypatch.setattr(
        ui_guided_http,
        "_select_smoke_case",
        lambda _cases, *, judge_enabled: (None, None),
    )
    monkeypatch.setattr(ui_guided_http, "create_target", create_target)
    monkeypatch.setattr(
        ui_guided_http,
        "_page_context",
        lambda _session, **kwargs: _page_context(
            _suite(),
            operation_id=kwargs["operation_id"],
            errors=kwargs["errors"],
        ),
    )

    response = asyncio.run(
        ui_guided_http.create_guided_http_evaluation(
            request=_request("/ui/test-my-agent", method="POST"),
            golden_set_version_id=golden_id,
            operation_id=operation_id,
            target_name="synthetic-target",
            version_name="v1",
            endpoint_url="https://allowlisted.example/invoke",
            declared_read_only=True,
            test_environment=True,
            auto_run_authorized=True,
            session=session,
        )
    )

    assert response.status_code == 409
    assert "没有一条 Case" in response.body.decode("utf-8")
    create_target.assert_not_called()


def test_guided_regression_post_rejects_scope_tamper_before_target_write(
    monkeypatch,
) -> None:
    project_id = uuid.uuid4()
    golden_id = uuid.uuid4()
    spec_id = uuid.uuid4()
    case_id = uuid.uuid4()
    baseline_id = uuid.uuid4()
    project = SimpleNamespace(id=project_id, workspace_id=uuid.uuid4())
    golden = SimpleNamespace(
        id=golden_id,
        project_id=project_id,
        spec_version_id=spec_id,
        state="APPROVED",
        checksum="a" * 64,
    )
    spec = SimpleNamespace(
        id=spec_id,
        project_id=project_id,
        input_metadata={"target_source": "http_allowlisted"},
    )
    case = _evaluable_case(case_id)
    baseline = GuidedHttpBaseline(
        run=SimpleNamespace(id=baseline_id, golden_set_version_id=golden_id),
        report_checksum="c" * 64,
        evaluation_scope="SMOKE",
        selected_case_ids=(case_id,),
        selected_case_stable_keys=(case.stable_key,),
        golden_case_count=1,
        limits=GuidedRunLimits(max_cases=1),
        gate_policy=GatePolicy(),
        enable_judge=True,
    )
    session = MagicMock()

    def get(model, entity_id):
        return {
            (GoldenSetVersion, golden_id): golden,
            (Project, project_id): project,
            (SpecVersion, spec_id): spec,
        }.get((model, entity_id))

    session.get.side_effect = get
    session.scalars.return_value = [case]
    create_target = Mock()
    monkeypatch.setattr(
        ui_guided_http,
        "load_guided_http_baseline",
        lambda _session, **kwargs: baseline,
    )
    monkeypatch.setattr(ui_guided_http, "create_target", create_target)
    monkeypatch.setattr(
        ui_guided_http,
        "_page_context",
        lambda _session, **kwargs: {
            **_page_context(
                _suite(),
                operation_id=kwargs["operation_id"],
                errors=kwargs["errors"],
                values=kwargs["values"],
            ),
            "baseline": None,
        },
    )

    response = asyncio.run(
        ui_guided_http.create_guided_http_evaluation(
            request=_request("/ui/test-my-agent", method="POST"),
            golden_set_version_id=golden_id,
            operation_id=str(uuid.uuid4()),
            baseline_run_id=str(baseline_id),
            target_name="synthetic-target-v2",
            version_name="v2",
            endpoint_url="https://allowlisted.example/v2/invoke",
            declared_read_only=True,
            test_environment=True,
            auto_run_authorized=True,
            evaluation_scope="full",
            session=session,
        )
    )

    assert response.status_code == 409
    assert "偏离基线" in response.body.decode("utf-8")
    create_target.assert_not_called()


def test_eligible_suites_excludes_non_http_specs() -> None:
    session = MagicMock()
    case = _evaluable_case(uuid.uuid4())
    good_project = SimpleNamespace(id=uuid.uuid4(), name="HTTP project")
    bad_project = SimpleNamespace(id=uuid.uuid4(), name="Demo project")
    good = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=good_project.id,
        name="http-golden",
        version_no=1,
        checksum="a" * 64,
        created_at=None,
    )
    bad = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=bad_project.id,
        name="demo-golden",
        version_no=1,
        checksum="b" * 64,
        created_at=None,
    )
    session.execute.return_value = [
        (bad, bad_project, SimpleNamespace(input_metadata={"target_source": "demo"})),
        (
            good,
            good_project,
            SimpleNamespace(input_metadata={"target_source": "http_allowlisted"}),
        ),
    ]
    session.scalars.return_value = [case]

    suites = ui_guided_http._eligible_suites(session)

    assert [item["id"] for item in suites] == [str(good.id)]
    assert suites[0]["dry_run_case_id"] == str(case.id)
    assert suites[0]["evaluable_case_count"] == 1
    assert suites[0]["non_evaluable_case_count"] == 0


@pytest.mark.parametrize(
    ("evaluation_scope", "expected_selected_count"),
    [("smoke", 1), ("full", 2)],
)
def test_guided_http_success_freezes_intent_and_uses_shared_validators(
    monkeypatch,
    tmp_path: Path,
    evaluation_scope: str,
    expected_selected_count: int,
) -> None:
    project_id = uuid.uuid4()
    golden_id = uuid.uuid4()
    spec_id = uuid.uuid4()
    case_id = uuid.uuid4()
    second_case_id = uuid.uuid4()
    target_id = uuid.uuid4()
    target_version_id = uuid.uuid4()
    operation_id = str(uuid.uuid4())
    baseline_id = uuid.uuid4()
    project = SimpleNamespace(id=project_id, workspace_id=uuid.uuid4())
    golden = SimpleNamespace(
        id=golden_id,
        project_id=project_id,
        spec_version_id=spec_id,
        state="APPROVED",
        checksum="a" * 64,
    )
    spec = SimpleNamespace(
        id=spec_id,
        project_id=project_id,
        input_metadata={"target_source": "http_allowlisted"},
    )
    case = _evaluable_case(case_id)
    second_case = _evaluable_case(second_case_id, "case-002", "MEDIUM")
    selected_case_ids = (
        (case_id,) if evaluation_scope == "smoke" else (case_id, second_case_id)
    )
    baseline = GuidedHttpBaseline(
        run=SimpleNamespace(id=baseline_id, golden_set_version_id=golden_id),
        report_checksum="c" * 64,
        evaluation_scope=evaluation_scope.upper(),
        selected_case_ids=selected_case_ids,
        selected_case_stable_keys=tuple(
            item.stable_key
            for item in (case, second_case)
            if item.id in set(selected_case_ids)
        ),
        golden_case_count=2,
        limits=GuidedRunLimits(
            max_cases=expected_selected_count,
            max_concurrency=1,
            case_timeout_ms=20_000,
            budget_units=100_000,
        ),
        gate_policy=GatePolicy(),
        enable_judge=True,
    )
    target_version = SimpleNamespace(
        id=target_version_id,
        endpoint_fingerprint="b" * 64,
    )
    session = MagicMock()

    def get(model, entity_id):
        if model is GoldenSetVersion and entity_id == golden_id:
            return golden
        if model is Project and entity_id == project_id:
            return project
        if model is SpecVersion and entity_id == spec_id:
            return spec
        if model is TargetVersion and entity_id == target_version_id:
            return target_version
        return None

    session.get.side_effect = get
    session.scalars.return_value = [case, second_case]
    observed: dict[str, object] = {}

    async def validate_url(url, policy):
        observed["url"] = url
        observed["policy"] = policy
        return SimpleNamespace(
            normalized_url=url,
            host="allowlisted.example",
            port=443,
            resolved_addresses=("203.0.113.10",),
        )

    def validate_headers(headers):
        observed["headers"] = dict(headers)
        return headers

    def create_target(_session, **kwargs):
        observed["target_key"] = kwargs["idempotency_key"]
        return SimpleNamespace(response={"id": str(target_id)}, replayed=False)

    def create_version(_session, **kwargs):
        observed["version_key"] = kwargs["idempotency_key"]
        observed["version_command"] = kwargs["command"]
        return SimpleNamespace(response={"id": str(target_version_id)}, replayed=False)

    def enqueue_validation(_session, **kwargs):
        observed["dry_run_key"] = kwargs["idempotency_key"]
        observed["intent"] = kwargs["guided_run_intent"]
        return SimpleNamespace(response={"operation_id": str(uuid.uuid4())}, replayed=False)

    monkeypatch.setattr(ui_guided_http, "get_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr(ui_guided_http, "validate_target_url", validate_url)
    monkeypatch.setattr(ui_guided_http, "validate_request_headers", validate_headers)
    monkeypatch.setattr(ui_guided_http, "create_target", create_target)
    monkeypatch.setattr(ui_guided_http, "create_target_version", create_version)
    monkeypatch.setattr(ui_guided_http, "enqueue_target_validation", enqueue_validation)
    monkeypatch.setattr(ui_guided_http, "append_audit", Mock())
    monkeypatch.setattr(
        ui_guided_http,
        "load_guided_http_baseline",
        lambda _session, **kwargs: baseline,
    )

    response = asyncio.run(
        ui_guided_http.create_guided_http_evaluation(
            request=_request("/ui/test-my-agent", method="POST"),
            golden_set_version_id=golden_id,
            operation_id=operation_id,
            target_name="synthetic-target",
            version_name="v1",
            endpoint_url="https://allowlisted.example/invoke",
            baseline_run_id=str(baseline_id),
            headers_json='{"X-Synthetic":"v1"}',
            declared_read_only=True,
            test_environment=True,
            auto_run_authorized=True,
            evaluation_scope=evaluation_scope,
            max_cases=30,
            max_concurrency=1,
            budget_units=100_000,
            session=session,
        )
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/ui/guided-http/{target_version_id}"
    assert observed["url"] == "https://allowlisted.example/invoke"
    assert observed["headers"] == {"X-Synthetic": "v1"}
    intent = observed["intent"]
    assert intent.schema_version == "agentproof.guided-http-run-intent.v1"
    assert intent.operation_id == uuid.UUID(operation_id)
    assert intent.project_id == project_id
    assert intent.golden_set_version_id == golden_id
    assert intent.target_version_id == target_version_id
    assert intent.baseline_run_id == baseline_id
    assert intent.evaluation_scope == evaluation_scope.upper()
    assert intent.selected_case_ids == (
        (case_id,) if evaluation_scope == "smoke" else (case_id, second_case_id)
    )
    assert intent.limits.max_cases == expected_selected_count
    assert intent.limits.max_concurrency == 1
    assert intent.limits.budget_units == 100_000
    assert intent.limits.budget_metric == "total_tokens"
    assert len({observed["target_key"], observed["version_key"], observed["dry_run_key"]}) == 3


def test_progress_redirect_requires_exact_typed_progress_scope(monkeypatch) -> None:
    project_id = uuid.uuid4()
    target_id = uuid.uuid4()
    target_version_id = uuid.uuid4()
    golden_id = uuid.uuid4()
    run_id = uuid.uuid4()
    progress = GuidedHttpRunProgress(
        operation_id=uuid.uuid4(),
        project_id=project_id,
        golden_set_version_id=golden_id,
        target_version_id=target_version_id,
        status=GuidedHttpRunStatus.RUN_CREATED,
        launch_job_id=uuid.uuid4(),
        launch_job_state=JobState.SUCCEEDED,
        run_id=run_id,
    )
    version = SimpleNamespace(
        id=target_version_id,
        target_id=target_id,
        name="v1",
        state="READY",
        last_validation={"guided_run": {"status": "QUEUED"}},
    )
    target = SimpleNamespace(id=target_id, project_id=project_id, name="target")
    project = SimpleNamespace(id=project_id, name="project")
    session = MagicMock()

    def get(model, entity_id):
        if model is TargetVersion and entity_id == target_version_id:
            return version
        if model is Target and entity_id == target_id:
            return target
        if model is Project and entity_id == project_id:
            return project
        return None

    session.get.side_effect = get
    monkeypatch.setattr(
        ui_guided_http,
        "load_guided_http_run_progress",
        lambda _session, _version: progress,
    )

    exact = ui_guided_http._guided_progress_context(session, target_version_id)
    assert exact["run_url"] == f"/ui/runs/{run_id}"

    mismatched_progress = progress.model_copy(update={"project_id": uuid.uuid4()})
    monkeypatch.setattr(
        ui_guided_http,
        "load_guided_http_run_progress",
        lambda _session, _version: mismatched_progress,
    )
    mismatched = ui_guided_http._guided_progress_context(session, target_version_id)
    assert mismatched["run_url"] is None
    assert mismatched["guided_run"]["error_code"] == "GUIDED_RUN_PROGRESS_INVALID"
