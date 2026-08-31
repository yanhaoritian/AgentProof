from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from agentproof.api.dependencies import get_db
from agentproof.api.routes import source_audits
from agentproof.api.security import SECURE_ERROR_HEADERS


def _request(origin: str | None) -> Request:
    headers = [] if origin is None else [(b"origin", origin.encode("latin-1"))]
    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/source-audits",
            "query_string": b"",
            "headers": headers,
            "server": ("localhost", 8000),
        }
    )


def _settings(public_base_url: str) -> SimpleNamespace:
    return SimpleNamespace(
        public_base_url=public_base_url, source_audit_enabled=True, app_env="development"
    )


@pytest.mark.parametrize(
    ("configured", "origin"),
    [
        ("http://localhost:8000", "http://127.0.0.1:8000"),
        ("http://127.0.0.1:8000", "http://localhost:8000"),
        ("http://localhost:8000", "http://[::1]:8000"),
        ("http://[::1]:8000", "http://localhost:8000"),
        ("http://[::1]:8000", "http://127.0.0.1:8000"),
        ("http://127.0.0.1:8000", "http://[::1]:8000"),
        ("http://localhost", "http://127.0.0.1:80"),
        ("http://127.0.0.1:80", "http://localhost"),
        ("https://localhost", "https://[::1]:443"),
        ("http://localhost:8000/", "http://localhost:8000"),
        ("https://audit.example", "https://audit.example:443"),
        ("https://audit.example:8443", "https://audit.example:8443"),
    ],
)
def test_write_origin_accepts_only_same_scheme_port_local_aliases_or_exact_origin(
    monkeypatch, configured, origin
):
    monkeypatch.setattr(source_audits, "get_settings", lambda: _settings(configured))
    source_audits._check_write_origin(_request(origin))


@pytest.mark.parametrize(
    ("configured", "origin"),
    [
        ("http://localhost:8000", "http://127.0.0.1:8001"),
        ("http://localhost:8000", "https://localhost:8000"),
        ("http://localhost:8000", "http://localhost"),
        ("http://localhost:8000", "http://localhost.attacker.example:8000"),
        ("http://localhost:8000", "http://127.0.0.1.attacker.example:8000"),
        ("http://localhost:8000", "http://127.1:8000"),
        ("http://localhost:8000", "http://127.0.0.2:8000"),
        ("http://localhost:8000", "http://localhost.:8000"),
        ("http://localhost:8000", "http://[::ffff:127.0.0.1]:8000"),
        ("http://localhost:8000", "http://192.168.1.10:8000"),
        ("http://localhost:8000", "http://loopback-resolving.example:8000"),
        ("https://audit.example", "https://localhost"),
        ("http://audit.example:8000", "http://127.0.0.1:8000"),
        ("https://audit.example", "https://sub.audit.example"),
        ("https://audit.example", "https://other.example"),
        ("https://audit.example", "https://audit.example:8443"),
    ],
)
def test_write_origin_rejects_cross_port_domain_scheme_and_nonlocal_aliases(
    monkeypatch, configured, origin
):
    monkeypatch.setattr(source_audits, "get_settings", lambda: _settings(configured))
    with pytest.raises(HTTPException) as rejected:
        source_audits._check_write_origin(_request(origin))
    assert rejected.value.status_code == 403
    assert rejected.value.detail == "SOURCE_ORIGIN_REJECTED"
    assert rejected.value.headers == SECURE_ERROR_HEADERS


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "null",
        "localhost:8000",
        "//localhost:8000",
        "http://localhost:invalid",
        "http://localhost:65536",
        "http://localhost:-1",
        "http://localhost:0",
        "http://localhost:",
        "http://[::1",
        "http://[invalid]:8000",
        "http://user@localhost:8000",
        "http://user:synthetic@localhost:8000",
        "http://@localhost:8000",
        "http://localhost:8000/",
        "http://localhost:8000/path",
        "http://localhost:8000?",
        "http://localhost:8000#",
        "http://localhost:8000?query=synthetic",
        "http://localhost:8000#fragment",
        "http://localhost%2e:8000",
        "http://[::1%25zone]:8000",
        "http://localhost:8000\\path",
        " http://localhost:8000",
        "http://localhost:8000 ",
        "http://local\thost:8000",
        "http://localhost:8000\r\n",
        "http://localhost:8000 http://attacker.example",
        "http://localhost:8000,http://attacker.example",
    ],
)
def test_write_origin_malformed_values_are_safe_403_not_parser_errors(monkeypatch, origin):
    monkeypatch.setattr(
        source_audits, "get_settings", lambda: _settings("http://localhost:8000")
    )
    with pytest.raises(HTTPException) as rejected:
        source_audits._check_write_origin(_request(origin))
    assert rejected.value.status_code == 403
    assert rejected.value.detail == "SOURCE_ORIGIN_REJECTED"
    if origin:
        assert origin not in str(rejected.value)


def test_write_origin_rejects_duplicate_origin_headers(monkeypatch):
    monkeypatch.setattr(
        source_audits, "get_settings", lambda: _settings("http://localhost:8000")
    )
    request = _request("http://localhost:8000")
    request.scope["headers"].append((b"origin", b"http://attacker.example"))
    with pytest.raises(HTTPException) as rejected:
        source_audits._check_write_origin(request)
    assert rejected.value.status_code == 403
    assert rejected.value.detail == "SOURCE_ORIGIN_REJECTED"


def test_write_origin_allows_cli_omission_but_not_malformed_configuration(monkeypatch):
    monkeypatch.setattr(source_audits, "get_settings", lambda: _settings("http://[broken"))
    source_audits._check_write_origin(_request(None))
    with pytest.raises(HTTPException) as rejected:
        source_audits._check_write_origin(_request("http://localhost:8000"))
    assert rejected.value.status_code == 403


@pytest.mark.parametrize("content_type", ["text/plain", "application/zip"])
@pytest.mark.parametrize("actor", ["synthetic reviewer", "invalid@example.test"])
def test_invalid_upload_actor_is_safe_422_before_any_rejection_audit(
    monkeypatch, content_type, actor
):
    monkeypatch.setattr(
        source_audits, "get_settings", lambda: _settings("http://localhost:8000")
    )
    session = MagicMock()
    app = FastAPI()
    app.include_router(source_audits.router)
    app.dependency_overrides[get_db] = lambda: session
    with TestClient(app) as client:
        response = client.post(
            "/v1/source-audits",
            content=b"synthetic-not-a-zip",
            headers={
                "Content-Type": content_type,
                "Origin": "http://127.0.0.1:8000",
                "Idempotency-Key": "synthetic-source-key",
                "X-Actor-Id": actor,
            },
        )
    assert response.status_code == 422
    assert response.json() == {"detail": "SOURCE_IDENTIFIER_INVALID"}
    assert actor not in response.text
    assert "opaque identifier" not in response.text
    assert response.headers["cache-control"] == "no-store"
    session.begin.assert_not_called()


def test_valid_actor_rejection_keeps_audit_after_local_alias_check(monkeypatch):
    monkeypatch.setattr(
        source_audits, "get_settings", lambda: _settings("http://localhost:8000")
    )
    session = MagicMock()
    monkeypatch.setattr(
        source_audits, "ensure_default_workspace", lambda _session: SimpleNamespace(id=uuid.uuid4())
    )
    append_audit = MagicMock()
    monkeypatch.setattr(source_audits, "append_audit", append_audit)
    app = FastAPI()
    app.include_router(source_audits.router)
    app.dependency_overrides[get_db] = lambda: session
    with TestClient(app) as client:
        response = client.post(
            "/v1/source-audits",
            content=b"synthetic-not-a-zip",
            headers={
                "Content-Type": "text/plain",
                "Origin": "http://[::1]:8000",
                "Idempotency-Key": "synthetic-source-key",
                "X-Actor-Id": "synthetic-reviewer",
            },
        )
    assert response.status_code == 415
    assert response.json() == {"detail": "SOURCE_ZIP_REQUIRED"}
    append_audit.assert_called_once()
    assert append_audit.call_args.kwargs["details"] == {"reason": "SOURCE_ZIP_REQUIRED"}
