from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agentproof.api.routes import reports, ui_day3
from tests.integration.test_day5_report_api import _seed_report, _settings


pytestmark = pytest.mark.integration


def test_internal_report_ui_loads_validated_evidence_and_never_lists_share_tokens(
    client: TestClient,
    tmp_path,
    monkeypatch,
) -> None:
    settings = _settings(tmp_path)
    monkeypatch.setattr(reports, "get_settings", lambda: settings)
    monkeypatch.setattr(ui_day3, "get_settings", lambda: settings)
    seeded = _seed_report(settings)

    created_share = client.post(
        f"/v1/reports/{seeded.report_id}/shares",
        json={"ttl_hours": 24},
        headers={
            "Idempotency-Key": "p0-report-ui-share",
            "X-Actor-Id": "p0-report-ui-test",
        },
    )
    assert created_share.status_code == 201, created_share.text
    share = created_share.json()

    response = client.get(f"/ui/reports/{seeded.report_id}")

    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert 'role="tablist"' in response.text
    assert response.text.count('role="tabpanel"') == 5
    assert "行动概览" in response.text
    assert "需要人工复核" in response.text
    assert "本次实际范围" in response.text
    assert "可信度与限制" in response.text
    assert "Judge 缺少足够的人类校准证据" in response.text
    assert "高级证据：查看 checksum 校验后的原始结构化 JSON" in response.text
    assert str(seeded.comparison_id) in response.text
    assert f"/v1/reports/{seeded.report_id}/download?format=json" in response.text
    assert f"/v1/report-shares/{share['id']}/revoke" in response.text
    assert share["share_token"] not in response.text
    assert "<script>window.synthetic_xss=true</script>" not in response.text
    assert "&lt;script&gt;window.synthetic_xss=true&lt;/script&gt;" in response.text
