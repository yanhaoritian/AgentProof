from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from starlette.requests import Request

from agentproof.api.routes import ui_day3


def _request(path: str) -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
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


def test_http_target_form_exposes_allowlist_mapping_and_secret_ref_only() -> None:
    response = ui_day3._render_day3(
        _request("/ui/projects/project/targets"),
        "targets/index.html",
        {
            "project_name": "Synthetic project",
            "targets": [],
            "runs_url": "/ui/projects/project/runs",
            "create_demo_url": "/ui/projects/project/targets/demo",
            "create_jsonl_url": "/ui/projects/project/targets/jsonl",
            "create_http_url": "/ui/projects/project/targets/http",
            "http_target_api_url": "/v1/projects/project/targets",
            "http_policy": {
                "allowed_hosts": ["allowlisted.example"],
                "allowed_ports": [443],
                "allow_http": False,
                "http_hosts": [],
                "private_hosts": [],
            },
        },
    )
    html = response.body.decode("utf-8")

    assert 'action="/ui/projects/project/targets/http"' in html
    assert 'name="endpoint_url"' in html
    assert 'name="method"' in html
    assert 'name="preset"' in html
    assert 'name="headers_json"' in html
    assert 'name="request_mapping_json"' in html
    assert 'name="response_mapping_json"' in html
    assert 'name="secret_ref"' in html
    assert 'name="secret_header"' in html
    assert 'name="declared_read_only"' in html
    assert 'name="test_environment"' in html
    assert "allowlisted.example" in html
    assert 'name="secret_value"' not in html
    assert 'name="api_key"' not in html
    assert "无；默认仅 HTTPS" in html


def test_http_target_form_truthfully_displays_global_http_policy() -> None:
    response = ui_day3._render_day3(
        _request("/ui/projects/project/targets"),
        "targets/index.html",
        {
            "project_name": "Synthetic project",
            "targets": [],
            "runs_url": "/ui/projects/project/runs",
            "create_demo_url": "/ui/projects/project/targets/demo",
            "create_jsonl_url": "/ui/projects/project/targets/jsonl",
            "create_http_url": "/ui/projects/project/targets/http",
            "http_target_api_url": "/v1/projects/project/targets",
            "http_policy": {
                "allowed_hosts": ["allowlisted.example"],
                "allowed_ports": [80, 443],
                "allow_http": True,
                "http_hosts": [],
                "private_hosts": [],
            },
        },
    )

    assert "全局开发开关已启用；全部白名单 Host 可使用 HTTP" in response.body.decode(
        "utf-8"
    )


def test_http_target_version_renders_measured_e0_and_e1_missing_evidence() -> None:
    base_context = {
        "project_name": "Synthetic project",
        "targets_url": "/ui/projects/project/targets",
        "runs_url": "/ui/projects/project/runs",
        "target": {"name": "HTTP target", "adapter_type": "GENERIC_HTTP"},
        "version": {
            "name": "http-v1",
            "state": "VALIDATION_FAILED",
            "version_no": 1,
            "build_sha": None,
            "model_name": "",
            "prompt_version": "",
            "data_version": "",
            "endpoint_fingerprint": "a" * 64,
            "secret_configured": False,
            "validated_at": None,
            "description": "",
            "release_notes": "",
        },
        "http_config": {
            "url": "https://allowlisted.example/invoke",
            "method": "POST",
            "preset": "agentproof_canonical",
            "validated_host": "allowlisted.example",
            "validated_port": 443,
            "declared_read_only": True,
            "test_environment": True,
            "supports_idempotency": False,
            "secret_header": None,
            "header_names": [],
            "resolved_addresses_at_save": ["203.0.113.10"],
            "request_mapping_json": "使用 preset",
            "response_mapping_json": "使用 preset",
        },
        "dry_run_cases": [],
        "sample_tool_calls": [],
        "sample_retrieved_documents": [],
        "sample_final_text": "",
        "validate_url": "/ui/target-versions/version/validate",
        "refresh_url": "/ui/target-versions/version",
    }

    for level, missing in (
        ("E0", ["connectivity", "trace"]),
        ("E1", ["retrieved_documents"]),
    ):
        validation = {
            "status": "FAILED" if level == "E0" else "SUCCEEDED",
            "evidence_level": level,
            "missing_evidence": missing,
        }
        response = ui_day3._render_day3(
            _request("/ui/target-versions/version"),
            "targets/version.html",
            {
                **base_context,
                "validation": validation,
                "validation_json": "{}",
            },
        )
        html = response.body.decode("utf-8")
        assert f"当前证据等级：{level}" in html
        assert "证据降级，缺失" in html
        for field in missing:
            assert field in html


def test_http_target_form_uses_shared_validators_and_passes_frozen_command(
    monkeypatch,
    tmp_path: Path,
) -> None:
    project_id = uuid.uuid4()
    target_id = uuid.uuid4()
    version_id = uuid.uuid4()
    session = MagicMock()
    observed: dict[str, object] = {}
    settings = SimpleNamespace(
        allowed_target_host_set=frozenset({"allowlisted.example"}),
        allowed_target_port_set=frozenset({443}),
        allow_http_targets=False,
        allowed_http_target_host_set=frozenset(),
        allowed_private_target_host_set=frozenset(),
        artifact_root=tmp_path / "artifacts",
    )

    async def validate_url(url, policy):
        observed["url"] = url
        observed["policy"] = policy
        return SimpleNamespace(
            normalized_url="https://allowlisted.example/invoke",
            host="allowlisted.example",
            port=443,
            resolved_addresses=("203.0.113.10",),
        )

    def validate_headers(headers):
        observed["headers"] = dict(headers)
        return headers

    def create_target(_session, **kwargs):
        observed["target_command"] = kwargs["command"]
        return SimpleNamespace(response={"id": str(target_id)})

    def create_version(_session, **kwargs):
        observed["version_command"] = kwargs["command"]
        observed["validated_http"] = kwargs["validated_http"]
        return SimpleNamespace(response={"id": str(version_id)})

    monkeypatch.setattr(ui_day3, "get_settings", lambda: settings)
    monkeypatch.setattr(ui_day3, "validate_target_url", validate_url)
    monkeypatch.setattr(ui_day3, "validate_request_headers", validate_headers)
    monkeypatch.setattr(ui_day3, "create_target", create_target)
    monkeypatch.setattr(ui_day3, "create_target_version", create_version)

    response = asyncio.run(
        ui_day3.create_http_target_from_form(
            project_id=project_id,
            request=_request(f"/ui/projects/{project_id}/targets/http"),
            target_name="allowlisted-http",
            version_name="v1",
            endpoint_url="https://allowlisted.example/invoke",
            method="POST",
            preset="agentproof_canonical",
            description="Synthetic read-only target",
            model_name="synthetic-model",
            prompt_version="prompt-v1",
            build_sha="abcdef1",
            data_version="synthetic-v1",
            release_notes="Initial synthetic release",
            secret_ref="env:AGENTPROOF_TARGET_SECRET_UI_TEST",
            secret_header="X-Test-Credential",
            headers_json='{"X-Client-Version":"synthetic-v1"}',
            request_mapping_json='{"/messages":"case.messages"}',
            response_mapping_json='{"answer":"/answer","trace":"/trace"}',
            supports_idempotency=True,
            declared_read_only=True,
            test_environment=True,
            session=session,
        )
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/ui/target-versions/{version_id}"
    assert observed["url"] == "https://allowlisted.example/invoke"
    assert observed["headers"] == {"X-Client-Version": "synthetic-v1"}
    assert observed["target_command"].adapter_type == "GENERIC_HTTP"
    command = observed["version_command"]
    assert command.secret_ref == "env:AGENTPROOF_TARGET_SECRET_UI_TEST"
    assert command.config.secret_header == "X-Test-Credential"
    assert command.config.request_mapping == {"/messages": "case.messages"}
    assert command.config.response_mapping == {
        "answer": "/answer",
        "trace": "/trace",
    }
    assert observed["validated_http"]["resolved_addresses"] == ["203.0.113.10"]


def test_mapping_parser_rejects_duplicate_keys_and_non_string_values() -> None:
    for raw in ('{"/input":"case.task","/input":"case.messages"}', '{"/input": 1}'):
        try:
            ui_day3._parse_string_mapping(
                raw,
                label="Request Mapping",
                empty_value=None,
            )
        except ui_day3._HttpFormInputError:
            pass
        else:
            raise AssertionError("invalid mapping was accepted")
