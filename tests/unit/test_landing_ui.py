from __future__ import annotations

import uuid
from html.parser import HTMLParser

from fastapi.testclient import TestClient

from agentproof.api.routes import ui
from agentproof.application.sample_report import SampleReportHtml
from agentproof.config import Settings
from apps.api.main import app


class _DocumentAudit(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.elements: list[tuple[str, dict[str, str]]] = []
        self.headings: list[str] = []
        self.links: list[dict[str, object]] = []
        self._active_link: dict[str, object] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {name: value or "" for name, value in attrs}
        self.elements.append((tag, attributes))
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.headings.append(tag)
        if tag == "a":
            self._active_link = {"attrs": attributes, "text": []}

    def handle_data(self, data: str) -> None:
        if self._active_link is not None:
            text = self._active_link["text"]
            assert isinstance(text, list)
            text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._active_link is not None:
            text = self._active_link["text"]
            assert isinstance(text, list)
            self._active_link["text"] = " ".join("".join(text).split())
            self.links.append(self._active_link)
            self._active_link = None

    @property
    def ids(self) -> set[str]:
        return {
            attrs["id"]
            for _, attrs in self.elements
            if attrs.get("id")
        }


def _parse(document: str) -> _DocumentAudit:
    audit = _DocumentAudit()
    audit.feed(document)
    audit.close()
    return audit


def _has_element(
    audit: _DocumentAudit,
    tag: str,
    **expected_attributes: str,
) -> bool:
    return any(
        element_tag == tag
        and all(attributes.get(name) == value for name, value in expected_attributes.items())
        for element_tag, attributes in audit.elements
    )


def _assert_aria_references_resolve(audit: _DocumentAudit) -> None:
    for _, attributes in audit.elements:
        references = attributes.get("aria-labelledby", "").split()
        assert all(reference in audit.ids for reference in references)


def test_landing_page_meets_spec_6_1_and_has_accessible_structure() -> None:
    hostile_query = "<img src=x onerror=alert('query')>"

    with TestClient(app) as client:
        response = client.get("/", params={"next": hostile_query})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "把 AI 应用需求转成可复核的验收与回归证据" in response.text
    assert "Fixed · 已修复" in response.text
    assert "Regressed · 新增回归" in response.text
    assert "以下仅解释版本比较类别，不是已测量结果" in response.text
    assert "本产品不替代人工发布决策" in response.text
    assert hostile_query not in response.text

    audit = _parse(response.text)
    assert _has_element(audit, "html", lang="zh-CN")
    assert _has_element(audit, "main", id="main-content", tabindex="-1")
    assert _has_element(audit, "nav", **{"aria-label": "主导航"})
    assert _has_element(audit, "a", href="#main-content", **{"class": "skip-link"})
    assert audit.headings[0] == "h1"
    assert audit.headings.count("h1") == 1
    assert not any(heading in {"h4", "h5", "h6"} for heading in audit.headings)
    assert {
        (link["attrs"]["href"], link["text"])
        for link in audit.links
        if isinstance(link["attrs"], dict) and "href" in link["attrs"]
    } >= {
        ("/sample-report", "查看样例报告"),
        ("/ui/projects/new", "创建评测项目"),
    }
    assert any(
        isinstance(link["attrs"], dict)
        and link["attrs"].get("href") == "/"
        and link["attrs"].get("aria-current") == "page"
        for link in audit.links
    )
    _assert_aria_references_resolve(audit)


def test_sample_report_placeholder_escapes_status_and_is_not_cacheable(
    monkeypatch,
    tmp_path,
) -> None:
    hostile_reason = "<img src=x onerror=alert('stored')>"
    monkeypatch.setattr(ui, "_SAMPLE_REPORT_UNAVAILABLE_REASON", hostile_reason)
    monkeypatch.setattr(
        ui,
        "load_latest_builtin_sample_report_html",
        lambda _session, *, artifact_store, agentproof_code_sha, agentproof_image_digest, judge_provider, judge_model: None,
    )
    monkeypatch.setattr(
        ui,
        "get_settings",
        lambda: Settings(artifact_root=tmp_path / "unavailable-artifacts"),
    )

    with TestClient(app) as client:
        response = client.get(
            "/sample-report",
            params={"report": "<script>alert('query')</script>"},
        )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-robots-tag"] == "noindex, nofollow"
    assert response.headers["x-agentproof-sample-report"] == "unavailable"
    assert response.headers["content-security-policy"].startswith("default-src 'self'")
    assert "样例报告尚不可用" in response.text
    assert "只有在内置 Demo 完整执行" in response.text
    assert hostile_reason not in response.text
    assert "<script>alert('query')</script>" not in response.text
    assert "&lt;img src=x onerror=alert" in response.text

    audit = _parse(response.text)
    assert audit.headings[0] == "h1"
    assert audit.headings.count("h1") == 1
    assert _has_element(audit, "main", id="main-content", tabindex="-1")
    assert not any(
        tag in {"img", "script"} and attrs.get("src") == "x"
        for tag, attrs in audit.elements
    )
    assert any(
        isinstance(link["attrs"], dict)
        and link["attrs"].get("href") == "/sample-report"
        and link["attrs"].get("aria-current") == "page"
        for link in audit.links
    )
    _assert_aria_references_resolve(audit)


def test_sample_report_uses_fixed_template_descriptor_without_external_secret(
    monkeypatch,
    tmp_path,
) -> None:
    observed: dict[str, str] = {}

    def load_sample(
        _session,
        *,
        artifact_store,
        agentproof_code_sha,
        agentproof_image_digest,
        judge_provider,
        judge_model,
    ):
        del artifact_store, agentproof_code_sha, agentproof_image_digest
        observed.update(provider=judge_provider, model=judge_model)
        return None

    monkeypatch.setattr(ui, "load_latest_builtin_sample_report_html", load_sample)
    monkeypatch.setattr(
        ui,
        "get_settings",
        lambda: Settings(
            _env_file=None,
            artifact_root=tmp_path / "template-sample-artifacts",
            judge_provider="openai",
            judge_model="external-model-must-not-be-used",
            control_evaluator_mode="openai",
            control_evaluator_model="external-model-must-not-be-used",
            openai_api_key=None,
        ),
    )

    with TestClient(app) as client:
        response = client.get("/sample-report")

    assert response.status_code == 200
    assert observed == {
        "provider": "template",
        "model": "offline-exact-evidence-v1",
    }
    assert ui._SAMPLE_REPORT_JUDGE_DESCRIPTOR.provider_endpoint_sha256 is None


def test_sample_report_inlines_only_validated_html_with_restrictive_csp(
    monkeypatch,
    tmp_path,
) -> None:
    content = b"<!doctype html><html><body><h1>Validated synthetic report</h1></body></html>"
    monkeypatch.setattr(
        ui,
        "load_latest_builtin_sample_report_html",
        lambda _session, *, artifact_store, agentproof_code_sha, agentproof_image_digest, judge_provider, judge_model: SampleReportHtml(
            report_id=uuid.uuid4(),
            content=content,
        ),
    )
    monkeypatch.setattr(
        ui,
        "get_settings",
        lambda: Settings(artifact_root=tmp_path / "inline-artifacts"),
    )

    with TestClient(app) as client:
        response = client.get("/sample-report")

    assert response.status_code == 200
    assert response.content == content
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"] == (
        'inline; filename="agentproof-sample-report.html"'
    )
    assert response.headers["content-security-policy"] == (
        "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-agentproof-sample-report"] == "available"
    assert "样例报告尚不可用" not in response.text


def test_project_list_and_new_project_routes_are_distinct(monkeypatch) -> None:
    monkeypatch.setattr(
        ui,
        "_project_list_context",
        lambda _session: {
            "projects": [],
            "recent_project": None,
            "remaining_projects": [],
            "new_project_url": "/ui/projects/new",
        },
    )
    with TestClient(app) as client:
        projects = client.get("/ui/projects")
        new_project = client.get("/ui/projects/new")

    assert projects.status_code == 200
    assert new_project.status_code == 200
    assert "验收项目" in projects.text
    assert "还没有验收项目" in projects.text
    assert 'href="/ui/projects/new"' in projects.text
    assert "创建评测项目" in new_project.text
    assert 'action="/ui/projects"' in new_project.text
    assert 'action="/ui/projects"' not in projects.text
    assert sum(route.path == "/" for route in app.routes) == 1


def test_http_onboarding_is_carried_by_safe_hidden_fields() -> None:
    with TestClient(app) as client:
        http_project = client.get(
            "/ui/projects/new?flow=http&return_to=quick-connect"
        )
        unsafe_return = client.get(
            "/ui/projects/new?flow=http&return_to=https://attacker.example"
        )
        ordinary_project = client.get("/ui/projects/new")

    assert http_project.status_code == 200
    assert 'name="flow" value="http"' in http_project.text
    assert 'name="return_to" value="quick-connect"' in http_project.text
    assert 'name="flow"' not in unsafe_return.text
    assert "attacker.example" not in unsafe_return.text
    assert 'name="flow"' not in ordinary_project.text
