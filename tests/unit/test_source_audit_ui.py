from __future__ import annotations

import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentproof.api.routes import ui_source_audit


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "web" / "static" / "source-audit.js"


class _Elements(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.elements: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.elements.append((tag, dict(attrs)))


@pytest.mark.parametrize("enabled", [False, True])
def test_source_audit_page_is_simple_explicitly_consented_and_private(monkeypatch, enabled):
    monkeypatch.setattr(
        ui_source_audit, "get_settings", lambda: SimpleNamespace(source_audit_enabled=enabled, app_env="development")
    )
    app = FastAPI()
    app.include_router(ui_source_audit.router)
    with TestClient(app) as client:
        response = client.get("/source-audit", params={"audit": "<script>alert('x')</script>"})
    assert response.status_code == 200
    assert "无需填写接口地址、密钥" in response.text
    expected_bytes = ui_source_audit.source_archive.MAX_ARCHIVE_BYTES
    assert f"{expected_bytes / (1024 * 1024):g} MiB" in response.text
    assert f'data-max-zip-bytes="{expected_bytes}"' in response.text
    assert "256 个文件/目录" in response.text
    assert "单个文件解压后最多 8 MiB" in response.text
    assert "64 KiB" in response.text
    assert "512 KiB" in response.text
    assert "上传容量不等于 AI 可读文本容量" in response.text
    assert ".env" in response.text
    assert "NOT_EXECUTED" in response.text
    assert "报告结构完整不等于穷尽全部缺陷" in response.text
    assert "原 ZIP 不保存" in response.text
    assert "<script>alert('x')</script>" not in response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-robots-tag"] == "noindex, nofollow"
    assert "connect-src 'self'" in response.headers["content-security-policy"]
    assert "'unsafe-inline'" not in response.headers["content-security-policy"]
    audit = _Elements()
    audit.feed(response.text)
    controls = {attrs["id"]: attrs for tag, attrs in audit.elements if tag == "input"}
    assert set(controls) == {"source-zip", "source-consent"}
    assert controls["source-zip"]["accept"] == ".zip,application/zip"
    assert controls["source-consent"]["type"] == "checkbox"
    assert "required" in controls["source-consent"]
    assert "checked" not in controls["source-consent"]
    assert ("disabled" in controls["source-consent"]) is not enabled
    assert ("disabled" in controls["source-zip"]) is not enabled
    assert all("onload" not in attrs and "onclick" not in attrs for _, attrs in audit.elements)
    assert not any(tag == "script" and "src" not in attrs for tag, attrs in audit.elements)
    ids = {attrs["id"] for _, attrs in audit.elements if "id" in attrs}
    for _, attrs in audit.elements:
        assert all(ref in ids for ref in (attrs.get("aria-labelledby") or "").split())
        assert all(ref in ids for ref in (attrs.get("aria-describedby") or "").split())


def test_home_has_separate_read_only_source_audit_entry():
    template = (ROOT / "web" / "templates" / "home.html").read_text(encoding="utf-8")
    assert 'href="/source-audit"' in template
    assert "源码上传提供独立的只读审计" in template


def test_source_audit_upload_is_disabled_outside_development(monkeypatch):
    monkeypatch.setattr(
        ui_source_audit, "get_settings", lambda: SimpleNamespace(source_audit_enabled=True, app_env="production")
    )
    app = FastAPI()
    app.include_router(ui_source_audit.router)
    with TestClient(app) as client:
        response = client.get("/source-audit")
    assert 'data-enabled="false"' in response.text
    assert "当前环境尚未开启本地源码审计" in response.text


def test_source_audit_template_limit_is_derived_from_backend_constant(monkeypatch):
    monkeypatch.setattr(
        ui_source_audit, "get_settings", lambda: SimpleNamespace(source_audit_enabled=True, app_env="development")
    )
    monkeypatch.setattr(ui_source_audit.source_archive, "MAX_ARCHIVE_BYTES", 50 * 1024 * 1024)
    monkeypatch.setattr(ui_source_audit.source_archive, "MAX_MEMBER_BYTES", 4 * 1024 * 1024)
    app = FastAPI()
    app.include_router(ui_source_audit.router)
    with TestClient(app) as client:
        response = client.get("/source-audit")
    assert 'data-max-zip-bytes="52428800"' in response.text
    assert "ZIP 最大 50 MiB" in response.text
    assert "可读文本另限单个最多 64 KiB，合计最多 512 KiB" in response.text
    assert "单个文件解压后最多 4 MiB" in response.text


_NODE_HELPERS = r"""
const assert = require('node:assert/strict');
const {createController, renderReport, errorMessage, stopText} = require(process.argv[1]);
class Element {
  constructor(tag = 'div') {
    this.tagName = tag; this.children = []; this._text = ''; this.dataset = {};
    this.hidden = false; this.disabled = false; this.checked = false; this.files = [];
    this.listeners = {}; this.attributes = {};
  }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(item => item.textContent).join(''); }
  set innerHTML(_) { throw new Error('unsafe HTML rendering'); }
  appendChild(node) { this.children.push(node); return node; }
  replaceChildren(...nodes) { this._text = ''; this.children = nodes; }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, listener) { this.listeners[name] = listener; }
}
const AUDIT_ID = '12345678-1234-1234-1234-123456789abc';
function fixture({enabled = true, query = '', maxZipBytes = '52428800'} = {}) {
  const nodes = new Map();
  ['audit', 'audit-form', 'zip', 'consent', 'start', 'message', 'progress', 'status',
    'read-count', 'round-count', 'budget', 'limits', 'stop-reason', 'cancel', 'new',
    'refresh', 'report', 'report-body', 'download', 'cancel-container', 'download-container'].forEach(id => nodes.set('source-' + id, new Element()));
  nodes.get('source-audit').dataset.enabled = String(enabled);
  nodes.get('source-audit').dataset.maxZipBytes = maxZipBytes;
  nodes.get('source-zip').files = [{name: 'synthetic.zip', size: 900}];
  const document = {
    createElement: tag => new Element(tag),
    getElementById: id => { assert(nodes.has(id), id); return nodes.get(id); }
  };
  const requests = [], answers = [], history = [], timers = [];
  let key = 0;
  const environment = {
    crypto: {randomUUID: () => '12345678-1234-1234-1234-' + String(++key).padStart(12, '0')},
    location: {href: 'http://127.0.0.1:8000/source-audit' + query},
    history: {replaceState: (_state, _title, path) => history.push(path)},
    clearTimeout: () => {}, setTimeout: (fn, delay) => { timers.push({fn, delay}); return timers.length; },
    fetch: async (url, options) => {
      requests.push({url, options});
      const answer = answers.shift(); assert(answer, 'missing mock for ' + url);
      if (answer.error) throw new Error(answer.error);
      return {ok: answer.status < 400, status: answer.status, json: async () => answer.payload};
    }
  };
  return {document, environment, requests, answers, history, timers, node: id => nodes.get('source-' + id)};
}
function progress(status = 'READING', report_available = false) {
  return {id: AUDIT_ID, status, report_available, completed_rounds: 2, reviewed_chunks: 1,
    total_chunks: 2, budget_reserved_units: 900, limits: {max_rounds: 24, wall_seconds: 900, budget_units: 200000}};
}
function report() {
  return {report_version: 'source-audit-report.v1', audit_id: AUDIT_ID, decision: 'NEEDS_REVIEW', archive_sha256: 'a'.repeat(64), dynamic_tests: 'NOT_EXECUTED',
    business_summary: '合成项目业务', business_summary_evidence_ids: ['chunk-1'],
    findings: [{origin: 'ai', category: 'STATIC_RISK', severity: 'high', summary: '合成问题',
      recommendation: '合成建议', evidence_ids: ['chunk-1'], verification: 'supported'}],
    evidence: [{evidence_id: 'chunk-1', path: 'main.py', start_line: 1, end_line: 10},
      {evidence_id: 'chunk-2', path: 'other.py', start_line: 1, end_line: 2}],
    coverage: {reviewed_chunks: 1, total_chunks: 2, reviewed_files: 1, total_files: 2,
      unread_chunks: ['chunk-2'], excluded_files: [{path: 'image.png', reason: 'BINARY'}]},
    methodology: {completed_rounds: 2, review_rounds: 1, budget_reserved_units: 900,
      actual_input_tokens: null, actual_output_tokens: null, usage_status: 'NOT_MEASURED', stop_reason: 'ROUND_LIMIT'},
    limitations: ['这是合成测试，不代表真实模型质量。']};
}
const flush = () => new Promise(resolve => setImmediate(resolve));
"""


def _node_test(body: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for browser-controller unit tests")
    completed = subprocess.run(
        [node, "-e", _NODE_HELPERS + "\n(async () => {\n" + body + "\n})().catch(error => {console.error(error); process.exitCode = 1;});", str(SCRIPT)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_browser_requires_explicit_consent_and_valid_zip_before_upload():
    _node_test(r"""
const f = fixture(); const controller = createController(f.document, f.environment);
await controller.start();
assert.equal(f.requests.length, 0); assert.match(f.node('message').textContent, /授权/);
f.node('consent').checked = true; f.node('zip').files[0].size = 52428801;
await controller.start(); assert.equal(f.requests.length, 0); assert.match(f.node('message').textContent, /50 MiB/);
f.node('zip').files[0] = {name: 'synthetic.tar', size: 50};
await controller.start(); assert.equal(f.requests.length, 0);
const disabled = fixture({enabled: false}); disabled.node('consent').checked = true;
await createController(disabled.document, disabled.environment).start();
assert.equal(disabled.requests.length, 0);
""")


def test_browser_accepts_exact_50_mib_and_rejects_one_more_byte():
    _node_test(r"""
const exact = fixture(); exact.node('consent').checked = true;
exact.node('zip').files[0].size = 52428800;
exact.answers.push({status: 202, payload: {id: AUDIT_ID}}, {status: 200, payload: progress()});
await createController(exact.document, exact.environment).start();
assert.equal(exact.requests.length, 2);
assert.equal(exact.requests[0].options.body.size, 52428800);
const over = fixture(); over.node('consent').checked = true;
over.node('zip').files[0].size = 52428801;
await createController(over.document, over.environment).start();
assert.equal(over.requests.length, 0);
assert.match(over.node('message').textContent, /不超过 50 MiB/);
assert.match(over.node('message').textContent, /上传容量不等于 AI 可读文本容量/);
""")


def test_browser_obeys_rendered_limit_and_fails_closed_without_it():
    _node_test(r"""
const smaller = fixture({maxZipBytes: '1024'}); smaller.node('consent').checked = true;
smaller.node('zip').files[0].size = 1025;
await createController(smaller.document, smaller.environment).start();
assert.equal(smaller.requests.length, 0);
for (const value of ['', undefined, 'not-a-number', '-1', '1.5']) {
  const invalid = fixture(); invalid.node('audit').dataset.maxZipBytes = value;
  invalid.node('consent').checked = true;
  await createController(invalid.document, invalid.environment).start();
  assert.equal(invalid.requests.length, 0);
  assert.match(invalid.node('message').textContent, /未提供有效的上传上限/);
}
""")


def test_browser_capacity_limit_explains_partial_report_without_claiming_test_failure():
    _node_test(r"""
const message = stopText('SOURCE_REVIEW_CAPACITY_LIMIT');
assert.match(message, /完整证据超出本轮容量/);
assert.match(message, /已保留已有报告/);
assert(!message.includes('测试失败'));
""")


def test_browser_member_limit_explains_uncompressed_file_boundary():
    _node_test(r"""
const message = errorMessage(400, {detail: 'SOURCE_MEMBER_TOO_LARGE'});
assert.match(message, /某个文件解压后超过单文件安全上限/);
assert.match(message, /移除非必要大文件/);
assert.match(message, /仅提高压缩率不能解决/);
assert(!message.includes('SOURCE_MEMBER_TOO_LARGE'));
""")


def test_browser_raw_zip_retry_reuses_key_and_recovers_via_query_without_source_storage():
    _node_test(r"""
const f = fixture(); f.node('consent').checked = true;
f.answers.push({error: 'opaque network failure'}, {status: 202, payload: {id: AUDIT_ID}}, {status: 200, payload: progress()});
const controller = createController(f.document, f.environment);
await controller.start(); await controller.start();
assert.equal(f.requests.length, 3);
assert.equal(f.requests[0].options.headers['Idempotency-Key'], f.requests[1].options.headers['Idempotency-Key']);
assert.equal(f.requests[1].options.headers['X-Source-Consent'], 'screened-source-ai-v1');
assert.equal(f.requests[1].options.headers['Content-Type'], 'application/zip');
assert.equal(f.requests[1].options.body, f.node('zip').files[0]);
assert.equal(f.requests[1].options.redirect, 'error');
assert.equal(f.requests[1].options.cache, 'no-store');
assert.deepEqual(f.history, ['/source-audit?audit=' + AUDIT_ID]);
assert.equal(f.node('start').disabled, true);
assert.equal(f.node('read-count').textContent, '1 / 2 个源码片段');
""")
    source = SCRIPT.read_text(encoding="utf-8")
    assert "localStorage" not in source
    assert "sessionStorage" not in source
    assert "FormData" not in source
    assert "innerHTML" not in source


def test_browser_reselecting_zip_renews_key_and_never_displays_error_body():
    _node_test(r"""
const f = fixture(); f.node('consent').checked = true;
f.answers.push({status: 422, payload: {detail: '<img src=x>secret payload'}}, {status: 422, payload: {detail: 'SOURCE_SECRET_DETECTED'}});
const controller = createController(f.document, f.environment);
await controller.start();
assert(!f.node('message').textContent.includes('secret payload'));
f.node('zip').listeners.change(); await controller.start();
assert.notEqual(f.requests[0].options.headers['Idempotency-Key'], f.requests[1].options.headers['Idempotency-Key']);
assert.match(f.node('message').textContent, /敏感信息/);
assert(!f.node('message').textContent.includes('SOURCE_SECRET_DETECTED'));
""")


def test_browser_existing_id_only_reads_and_cancel_is_idempotent():
    _node_test(r"""
const f = fixture({query: '?audit=' + AUDIT_ID});
f.answers.push({status: 200, payload: progress()}, {error: 'network'}, {status: 200, payload: {}}, {status: 200, payload: progress('CANCELLED')});
const controller = createController(f.document, f.environment); await flush(); await flush();
await controller.cancel(); await controller.cancel();
const writes = f.requests.filter(item => item.options.method === 'POST');
assert.equal(writes.length, 2);
assert(writes.every(item => item.url === '/v1/source-audits/' + AUDIT_ID + '/cancel'));
assert.equal(writes[0].options.body, '{}');
assert.equal(writes[0].options.headers['Idempotency-Key'], writes[1].options.headers['Idempotency-Key']);
assert.equal(f.node('cancel-container').hidden, true);
assert.match(f.node('message').textContent, /尚无可用报告/);
const invalid = fixture({query: '?audit=%3Cscript%3E'});
createController(invalid.document, invalid.environment);
assert.equal(invalid.requests.length, 0); assert.match(invalid.node('message').textContent, /格式不正确/);
""")


def test_browser_polling_stops_after_connection_failures_without_reupload():
    _node_test(r"""
const f = fixture({query: '?audit=' + AUDIT_ID});
f.answers.push({error: 'one'}, {error: 'two'}, {error: 'three'});
const controller = createController(f.document, f.environment); await flush(); await flush();
await controller.poll(); await controller.poll();
assert.equal(f.requests.length, 3); assert.equal(f.timers.length, 2);
assert(f.requests.every(item => item.options.method !== 'POST'));
assert.match(f.node('message').textContent, /自动刷新已暂停/);
assert.equal(f.node('refresh').disabled, false);
""")


def test_browser_report_renders_evidence_coverage_and_unknown_usage_as_text_only():
    _node_test(r"""
const f = fixture(); const payload = report();
payload.business_summary = '<img src=x onerror=alert(1)>';
payload.findings[0].summary = '<script>synthetic hostile source</script>';
renderReport(f.document, f.node('report-body'), payload);
const content = f.node('report-body').textContent;
assert(content.includes('<img src=x onerror=alert(1)>'));
assert(content.includes('main.py · 第 1–10 行'));
assert(content.includes('已读片段（1）')); assert(content.includes('未读片段（1）'));
assert(content.includes('other.py · 第 1–2 行'));
assert(content.includes('AI 复核后仍认为有依据，待人工确认'));
assert(content.includes('实际 Token 用量：未测量'));
assert(content.includes('已达到轮次上限'));
const allTags = node => [node.tagName, ...node.children.flatMap(allTags)];
assert(!allTags(f.node('report-body')).includes('img'));
assert(!allTags(f.node('report-body')).includes('script'));
payload.dynamic_tests = 'EXECUTED';
assert.throws(() => renderReport(f.document, f.node('report-body'), payload), /只读审计合同不匹配/);
""")


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("UNSUPPORTED_FORMAT", "必要说明可另存为 UTF-8 文本"),
        ("NOT_UTF8_TEXT", "转换为 UTF-8 编码后重新打包"),
        ("BINARY_OR_CONTROL_CHARACTERS", "清理控制字符后重新打包"),
        ("LINE_EXCEEDS_CHUNK_LIMIT", "单行超过 4000 个字符"),
        ("GENERATED_OR_VENDOR_DIRECTORY", "移除这些目录，仅保留需要审阅的项目源码"),
    ],
)
def test_browser_excluded_files_explain_actual_archive_codes_and_next_action(reason, expected):
    _node_test(
        "const f = fixture(); const payload = report(); "
        f"payload.coverage.excluded_files = [{{path: 'synthetic.bin', reason: '{reason}'}}]; "
        "renderReport(f.document, f.node('report-body'), payload); "
        "const content = f.node('report-body').textContent; "
        f"assert(content.includes('{expected}')); assert(!content.includes('{reason}'));"
    )


def test_browser_completed_report_uses_fixed_local_download_path():
    _node_test(r"""
const f = fixture({query: '?audit=' + AUDIT_ID});
f.answers.push({status: 200, payload: progress('COMPLETED', true)}, {status: 200, payload: report()});
createController(f.document, f.environment); await flush(); await flush();
assert.equal(f.node('report').hidden, false);
assert.equal(f.node('download').href, '/v1/source-audits/' + AUDIT_ID + '/report');
assert.equal(f.node('download-container').hidden, false); assert.equal(f.timers.length, 0);
assert.equal(f.node('new').hidden, false);
""")


def test_browser_unknown_report_counts_are_not_fabricated_as_zero():
    _node_test(r"""
const f = fixture(); const payload = report(); delete payload.coverage.reviewed_chunks;
renderReport(f.document, f.node('report-body'), payload);
assert(f.node('report-body').textContent.includes('已审阅 未记录 / 2'));
assert(f.node('report-body').textContent.includes('无法可靠列出已读范围'));
payload.decision = 'GO';
assert.throws(() => renderReport(f.document, f.node('report-body'), payload), /只读审计合同不匹配/);
""")


def test_browser_report_cannot_be_silently_swapped_between_audits():
    _node_test(r"""
const f = fixture({query: '?audit=' + AUDIT_ID}); const wrong = report();
wrong.audit_id = 'aaaaaaaa-1234-1234-1234-123456789abc';
f.node('report').hidden = true;
f.answers.push({status: 200, payload: progress('COMPLETED', true)}, {status: 200, payload: wrong});
createController(f.document, f.environment); await flush(); await flush();
assert.equal(f.node('report').hidden, true);
assert.match(f.node('message').textContent, /标识不一致/);
""")


def test_browser_canonicalizes_uuid_and_rejects_unknown_status():
    _node_test(r"""
const f = fixture({query: '?audit=' + AUDIT_ID.toUpperCase()});
f.answers.push({status: 200, payload: progress('toString')});
createController(f.document, f.environment); await flush(); await flush();
assert.equal(f.requests[0].url, '/v1/source-audits/' + AUDIT_ID);
assert.match(f.node('message').textContent, /不会将未知状态当成已完成/);
assert.match(errorMessage(404, {detail: 'SOURCE_AUDIT_DISABLED'}), /暂不可用/);
""")


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("SOURCE_AUDIT_BUSY", "上限"),
        ("SOURCE_AUDIT_DISABLED", "暂不可用"),
        ("SOURCE_CONSENT_REQUIRED", "授权"),
        ("SOURCE_CONTENT_UNAVAILABLE", "不可用"),
        ("UNKNOWN_INTERNAL_DETAIL", "异常"),
    ],
)
def test_browser_errors_are_safe_actionable_chinese(code, expected):
    _node_test(
        f"const result = errorMessage(500, {{detail: '{code}'}}); "
        f"assert(result.includes('{expected}')); assert(!result.includes('{code}'));"
    )
