"""Transport byte boundaries with synthetic chunks; never calls an AI provider."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from agentproof.api.routes import source_audits
from agentproof.security.source_archive import MAX_ARCHIVE_BYTES


def _request(size: int, *, declared: str | None = None):
    remaining = size
    reads = []
    headers = [(b"content-type", b"application/zip")]
    if declared is not None:
        headers.append((b"content-length", declared.encode("ascii")))

    async def receive():
        nonlocal remaining
        count = min(1024 * 1024, remaining)
        remaining -= count
        reads.append(count)
        return {"type": "http.request", "body": b"\x00" * count, "more_body": remaining > 0}

    return Request({"type": "http", "method": "POST", "path": "/v1/source-audits", "headers": headers}, receive), reads


@pytest.fixture
def command_boundary(monkeypatch):
    settings = SimpleNamespace(source_audit_enabled=True, app_env="development")
    monkeypatch.setattr(source_audits, "get_settings", lambda: settings)
    monkeypatch.setattr(source_audits, "ensure_default_workspace", lambda session: SimpleNamespace(id="synthetic-workspace"))
    audit = MagicMock()
    monkeypatch.setattr(source_audits, "append_audit", audit)
    accepted_sizes = []

    def accept(session, *, data, **kwargs):
        # Archive validity is covered by real ZIP parser and browser tests.
        accepted_sizes.append(len(data))
        return SimpleNamespace(body={"accepted_bytes": len(data)}, status_code=202, replayed=False)

    monkeypatch.setattr(source_audits, "create_source_audit", accept)
    return MagicMock(), audit, accepted_sizes


def test_transport_limit_matches_archive_contract():
    assert MAX_ARCHIVE_BYTES == 52_428_800
    assert source_audits.MAX_ZIP_BYTES == MAX_ARCHIVE_BYTES


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [2_097_153, 52_428_800])
async def test_chunked_body_above_old_limit_and_at_exact_new_limit_reaches_validation(command_boundary, size):
    session, audit, accepted = command_boundary
    request, reads = _request(size)
    result = await source_audits.upload_source_audit(request, session, "synthetic-capacity", "screened-source-ai-v1", "synthetic-uploader")
    assert result.status_code == 202
    assert accepted == [size]
    assert sum(reads) == size
    audit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [None, "1"])
async def test_streamed_bytes_enforce_limit_even_with_missing_or_false_length(command_boundary, declared):
    session, audit, accepted = command_boundary
    request, reads = _request(MAX_ARCHIVE_BYTES + 1, declared=declared)
    with pytest.raises(HTTPException) as rejected:
        await source_audits.upload_source_audit(request, session, "synthetic-capacity", "screened-source-ai-v1", "synthetic-uploader")
    assert rejected.value.status_code == 413
    assert rejected.value.detail == "SOURCE_ZIP_TOO_LARGE"
    assert accepted == []
    assert sum(reads) == MAX_ARCHIVE_BYTES + 1
    assert audit.call_args.kwargs["details"] == {"reason": "SOURCE_ZIP_TOO_LARGE"}


@pytest.mark.asyncio
@pytest.mark.parametrize("declared,status,reason", [
    ("52428801", 413, "SOURCE_ZIP_TOO_LARGE"),
    ("-1", 400, "SOURCE_LENGTH_INVALID"),
    ("invalid", 400, "SOURCE_LENGTH_INVALID"),
])
async def test_declared_rejection_is_audited_before_body_is_read(command_boundary, declared, status, reason):
    session, audit, accepted = command_boundary
    request, reads = _request(16, declared=declared)
    with pytest.raises(HTTPException) as rejected:
        await source_audits.upload_source_audit(request, session, "synthetic-capacity", "screened-source-ai-v1", "synthetic-uploader")
    assert rejected.value.status_code == status
    assert rejected.value.detail == reason
    assert reads == [] and accepted == []
    assert audit.call_args.kwargs["details"] == {"reason": reason}
