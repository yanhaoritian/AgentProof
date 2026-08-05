from __future__ import annotations

import json
import os
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from agentproof.api.routes import ui_day3
from agentproof.config import Settings
from agentproof.infrastructure.db.models import AuditLog, Target, TargetVersion
from agentproof.infrastructure.db.session import SessionLocal
from agentproof.security.ssrf import ValidatedTargetUrl
from agentproof.seed_demo import seed_demo


pytestmark = pytest.mark.integration


def test_allowlisted_http_target_ui_persists_only_validated_config_and_secret_ref(
    client: TestClient,
    tmp_path,
    monkeypatch,
) -> None:
    settings = Settings(
        database_url=os.environ["DATABASE_URL"],
        artifact_root=tmp_path / "http-target-ui-artifacts",
        allowed_target_hosts="allowlisted.example",
        allowed_target_ports="443",
    )
    observed: dict[str, object] = {}

    async def validate_url(url, policy):
        observed["url"] = url
        observed["allowed_hosts"] = policy.allowed_hosts
        return ValidatedTargetUrl(
            normalized_url="https://allowlisted.example/invoke",
            host="allowlisted.example",
            port=443,
            resolved_addresses=("203.0.113.10",),
        )

    monkeypatch.setattr(ui_day3, "get_settings", lambda: settings)
    monkeypatch.setattr(ui_day3, "validate_target_url", validate_url)
    with SessionLocal.begin() as session:
        seeded = seed_demo(session)

    form_page = client.get(f"/ui/projects/{seeded.project_id}/targets")
    assert form_page.status_code == 200
    assert "allowlisted.example" in form_page.text
    assert 'name="secret_ref"' in form_page.text
    assert 'name="secret_value"' not in form_page.text

    created = client.post(
        f"/ui/projects/{seeded.project_id}/targets/http",
        data={
            "target_name": "ui-allowlisted-http",
            "version_name": "ui-http-v1",
            "endpoint_url": "https://allowlisted.example/invoke",
            "method": "POST",
            "preset": "agentproof_canonical",
            "description": "Synthetic read-only HTTP target",
            "model_name": "synthetic-model",
            "prompt_version": "prompt-v1",
            "build_sha": "abcdef1",
            "data_version": "synthetic-data-v1",
            "release_notes": "Synthetic test release",
            "secret_ref": "env:AGENTPROOF_TARGET_SECRET_UI_TEST",
            "secret_header": "X-Test-Credential",
            "headers_json": '{"X-Client-Version":"synthetic-v1"}',
            "request_mapping_json": '{"/messages":"case.messages"}',
            "response_mapping_json": '{"answer":"/answer","trace":"/trace"}',
            "supports_idempotency": "true",
            "declared_read_only": "true",
            "test_environment": "true",
        },
    )

    assert created.status_code == 200, created.text
    assert "GENERIC_HTTP" in created.text
    assert "HTTP 安全与 Mapping 快照" in created.text
    assert "https://allowlisted.example/invoke" in created.text
    assert "证据尚未测量" in created.text
    assert "原值不可见" in created.text
    assert "synthetic-v1" not in created.text
    assert observed == {
        "url": "https://allowlisted.example/invoke",
        "allowed_hosts": frozenset({"allowlisted.example"}),
    }

    with SessionLocal() as session:
        target = session.scalar(select(Target).where(Target.name == "ui-allowlisted-http"))
        assert target is not None
        version = session.scalar(
            select(TargetVersion).where(TargetVersion.target_id == target.id)
        )
        assert version is not None
        assert version.secret_ref == "env:AGENTPROOF_TARGET_SECRET_UI_TEST"
        assert version.config["url"] == "https://allowlisted.example/invoke"
        assert version.config["validated_host"] == "allowlisted.example"
        assert version.config["resolved_addresses_at_save"] == ["203.0.113.10"]
        assert version.config["headers"] == {"X-Client-Version": "synthetic-v1"}
        assert version.config["request_mapping"] == {"/messages": "case.messages"}
        assert version.config["response_mapping"] == {
            "answer": "/answer",
            "trace": "/trace",
        }
        assert session.scalar(
            select(AuditLog).where(
                AuditLog.entity_type == "target_version",
                AuditLog.entity_id == version.id,
                AuditLog.action == "target_version.created",
            )
        )

    synthetic_secret = "synthetic-secret-must-not-echo-or-persist"
    rejected = client.post(
        f"/ui/projects/{seeded.project_id}/targets/http",
        data={
            "target_name": "ui-http-rejected-secret",
            "version_name": "ui-http-rejected-v1",
            "endpoint_url": "https://allowlisted.example/invoke",
            "method": "POST",
            "preset": "agentproof_canonical",
            "headers_json": json.dumps(
                {"Authorization": f"Bearer {synthetic_secret}"}
            ),
            "request_mapping_json": "",
            "response_mapping_json": "",
            "declared_read_only": "true",
            "test_environment": "true",
        },
    )
    assert rejected.status_code == 409
    assert synthetic_secret not in rejected.text
    assert "HTTP Target" in rejected.text
    with SessionLocal() as session:
        assert session.scalar(
            select(Target).where(Target.name == "ui-http-rejected-secret")
        ) is None

    conflicting_header = client.post(
        f"/ui/projects/{seeded.project_id}/targets/http",
        data={
            "target_name": "ui-http-conflicting-header",
            "version_name": "ui-http-conflicting-v1",
            "endpoint_url": "https://allowlisted.example/invoke",
            "method": "POST",
            "preset": "agentproof_canonical",
            "secret_ref": "env:AGENTPROOF_TARGET_SECRET_UI_TEST",
            "secret_header": "X-Client-Version",
            "headers_json": '{"x-client-version":"synthetic-v1"}',
            "declared_read_only": "true",
            "test_environment": "true",
        },
    )
    assert conflicting_header.status_code == 409
    assert "conflicts with a configured non-secret header" in conflicting_header.text
    with SessionLocal() as session:
        assert session.scalar(
            select(Target).where(Target.name == "ui-http-conflicting-header")
        ) is None
