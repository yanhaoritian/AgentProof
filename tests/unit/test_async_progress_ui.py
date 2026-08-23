from __future__ import annotations

import uuid
from pathlib import Path

from starlette.requests import Request

from agentproof.api.routes import ui


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/ui/golden-set-versions/test",
            "raw_path": b"/ui/golden-set-versions/test",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 80),
            "root_path": "",
        }
    )


def _render_golden_state(state: str) -> str:
    golden_id = str(uuid.uuid4())
    response = ui._render(
        _request(),
        "golden_sets/editor.html",
        {
            "golden_set": {
                "id": golden_id,
                "name": "synthetic-golden-v1",
                "state": state,
                "checksum": "a" * 64,
            },
            "golden_set_version_id": golden_id,
            "golden_set_state": state,
            "golden_set_checksum": "a" * 64,
            "project_name": "Synthetic project",
            "project_url": "/ui/spec-versions/spec",
            "cases": [],
            "capabilities": [],
            "coverage_gaps": [],
            "approval_checks": [],
        },
    )
    return response.body.decode("utf-8")


def test_golden_generation_polling_is_bound_only_while_generation_is_active() -> None:
    generating = _render_golden_state("GENERATING")
    review_required = _render_golden_state("REVIEW_REQUIRED")
    failed = _render_golden_state("GENERATION_FAILED")

    assert "data-golden-generation-poll" in generating
    assert "data-poll-url=\"/ui/golden-set-versions/" in generating
    assert "本页会自动检查" in generating
    assert "data-golden-generation-poll" not in review_required
    assert "data-golden-generation-poll" not in failed
    assert "自动检查已停止" in failed

    script = (
        Path(__file__).resolve().parents[2] / "web" / "static" / "app.js"
    ).read_text(encoding="utf-8")
    assert "bindGoldenGenerationPolling" in script
    assert 'querySelector?.("[data-golden-generation-poll]")' in script
    assert 'pollUrl?.startsWith("/ui/golden-set-versions/")' in script
    assert "window.location.assign(pollUrl)" in script
