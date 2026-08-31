from __future__ import annotations

import hashlib
import io
import re
import uuid
import zipfile
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Page, expect


pytestmark = pytest.mark.e2e


def _synthetic_zip(*, total_bytes: int | None = None) -> bytes:
    """Only generated fixture text, never repository files or credentials."""
    files = {
        "README.md": (
            "# Synthetic source audit fixture\n"
            "This fictional project has a planned reply function.\n"
            "TEST-ONLY / NON-HUMAN / NON-PUBLIC.\n"
        ),
        "main.py": (
            '"""Synthetic text fixture; never import or execute this file."""\n'
            'raise RuntimeError("This synthetic module must never be executed.")\n\n'
            "def planned_reply():\n"
            '    raise NotImplementedError("Synthetic placeholder")\n'
        ),
    }

    def build(padding_bytes: int | None) -> bytes:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as archive:
            for path, content in files.items():
                archive.writestr(path, content)
            if padding_bytes is not None:
                # Stored zero bytes exercise upload capacity without increasing
                # readable source. Split across seven members so none exceeds
                # the independent 8 MiB uncompressed-member safety boundary.
                each, remainder = divmod(padding_bytes, 7)
                for index in range(7):
                    size = each + int(index < remainder)
                    assert size <= 8 * 1024 * 1024
                    archive.writestr(f"padding-{index + 1}.bin", b"\0" * size)
        return stream.getvalue()

    if total_bytes is None:
        return build(None)
    overhead = len(build(0))
    assert total_bytes >= overhead
    result = build(total_bytes - overhead)
    assert len(result) == total_bytes
    return result


@pytest.mark.parametrize("archive_bytes", [None, 50 * 1024 * 1024], ids=["small-zip", "exact-50-mib"])
def test_source_zip_upload_recovers_and_reports_template_ai_unavailable_honestly(
    page: Page,
    e2e_base_url: str,
    archive_bytes: int | None,
) -> None:
    """Real isolated worker chain, static evidence only, zero live-model claims."""
    upload_requests = []
    browser_errors = []
    page.on("pageerror", lambda error: browser_errors.append(str(error)))
    page.on(
        "request",
        lambda request: upload_requests.append(request)
        if request.method == "POST" and request.url == f"{e2e_base_url}/v1/source-audits"
        else None,
    )
    response = page.goto(f"{e2e_base_url}/source-audit", wait_until="domcontentloaded")
    assert response is not None and response.ok
    assert response.headers["cache-control"] == "no-store"
    expect(page.locator("#source-audit")).to_have_attribute("data-enabled", "true")
    expect(page.locator("#source-audit")).to_have_attribute("data-max-zip-bytes", "52428800")
    expect(page.locator("#source-zip-hint")).to_contain_text("ZIP 最大 50 MiB")
    expect(page.locator("#source-zip-hint")).to_contain_text("单个文件解压后最多 8 MiB")
    expect(page.get_by_role("heading", level=1)).to_have_text(
        "上传项目，得到一份有证据的代码审计报告"
    )
    expect(page.locator("#source-consent")).not_to_be_checked()
    expect(page.locator("#source-progress")).not_to_be_visible()
    expect(page.locator("#source-report")).not_to_be_visible()

    archive = _synthetic_zip(total_bytes=archive_bytes)
    archive_sha256 = hashlib.sha256(archive).hexdigest()
    page.locator("#source-zip").set_input_files(
        {"name": "synthetic-source-audit.zip", "mimeType": "application/zip", "buffer": archive}
    )
    page.get_by_role("button", name="开始审计并生成报告", exact=True).click()
    expect(page.locator("#source-consent")).to_be_focused()
    assert upload_requests == []

    page.locator("#source-consent").check()
    with page.expect_response(
        lambda item: item.url == f"{e2e_base_url}/v1/source-audits"
        and item.request.method == "POST",
        timeout=60_000,
    ) as created_response:
        page.get_by_role("button", name="开始审计并生成报告", exact=True).click()
    created = created_response.value
    assert created.status == 202
    # Large File/blob uploads can evict DevTools request/response bodies. Read
    # the durable audit through its normal API after the application recovers
    # its ID in the URL, rather than relying on the inspector's body cache.
    page.wait_for_url(
        re.compile(r"/source-audit\?audit=[0-9a-f-]{36}$"), timeout=30_000
    )
    audit_id = str(uuid.UUID(parse_qs(urlsplit(page.url).query)["audit"][0]))
    receipt_response = page.request.get(f"{e2e_base_url}/v1/source-audits/{audit_id}")
    assert receipt_response.ok
    receipt = receipt_response.json()
    assert receipt["id"] == audit_id
    assert receipt["archive_sha256"] == archive_sha256
    assert len(upload_requests) == 1
    assert upload_requests[0].headers["content-type"] == "application/zip"
    assert upload_requests[0].headers["x-source-consent"] == "screened-source-ai-v1"
    assert upload_requests[0].headers["idempotency-key"].startswith("source-audit-")

    # This reload must recover the same durable audit, without uploading again.
    page.reload(wait_until="domcontentloaded")
    expect(page.locator("#source-report")).to_be_visible(timeout=180_000)
    assert page.url == f"{e2e_base_url}/source-audit?audit={audit_id}"
    assert len(upload_requests) == 1
    expect(page.locator("#source-cancel-container")).not_to_be_visible()
    expect(page.get_by_role("link", name="审计另一个项目", exact=True)).to_be_visible()
    expect(page.locator("#source-read-count")).to_have_text("0 / 2 个源码片段")
    expect(page.locator("#source-round-count")).to_have_text("0 轮")
    expect(page.locator("#source-report-body")).to_contain_text("尚未取得有效 AI 业务理解")
    expect(page.locator("#source-report-body")).to_contain_text("规则观察")
    expect(page.locator("#source-report-body")).to_contain_text("实际 Token 用量：未测量")
    expect(page.locator("#source-report")).to_contain_text("未执行（NOT_EXECUTED）")
    expect(page.locator("#source-stop-reason")).to_contain_text("模型审查服务暂不可用")
    expect(page.locator("#source-report-body")).to_contain_text("未读片段（2）")
    page.get_by_text("未读片段（2）", exact=True).click()
    expect(page.locator("#source-report-body")).to_contain_text("main.py")
    expect(page.locator("#source-report-body")).to_contain_text("README.md")

    download = page.get_by_role("link", name="下载完整报告", exact=True)
    expect(download).to_be_visible()
    expect(download).to_have_attribute("href", f"/v1/source-audits/{audit_id}/report")
    report_response = page.request.get(f"{e2e_base_url}/v1/source-audits/{audit_id}/report")
    assert report_response.ok
    report = report_response.json()
    assert report["report_version"] == "source-audit-report.v1"
    assert report["audit_id"] == audit_id
    assert report["archive_sha256"] == archive_sha256
    assert report["decision"] == "NEEDS_REVIEW"
    assert report["dynamic_tests"] == "NOT_EXECUTED"
    assert report["coverage"]["reviewed_chunks"] == 0
    assert len(report["coverage"]["unread_chunks"]) == report["coverage"]["total_chunks"] == 2
    assert report["methodology"]["completed_rounds"] == 0
    assert report["methodology"]["usage_status"] == "NOT_MEASURED"
    assert report["methodology"]["stop_reason"] == "SOURCE_REVIEW_UNAVAILABLE"
    assert report["methodology"]["evaluator_descriptor"]["provider"] == "unavailable"
    assert all(item["origin"] == "rule" for item in report["findings"])
    assert any(item["rule_id"].endswith(":NOT_IMPLEMENTED_PATH") for item in report["findings"])
    if archive_bytes is not None:
        assert report["coverage"]["excluded_files"] == [
            {"path": f"padding-{index + 1}.bin", "reason": "UNSUPPORTED_FORMAT"}
            for index in range(7)
        ]
        page.get_by_text("排除文件（7）", exact=True).click()
        for index in range(7):
            expect(page.locator("#source-report-body")).to_contain_text(f"padding-{index + 1}.bin")
        expect(page.locator("#source-report-body")).to_contain_text("暂不支持该文件格式")
    assert not browser_errors
