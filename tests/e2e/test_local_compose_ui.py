from __future__ import annotations

import re
import uuid

import pytest
from playwright.sync_api import Page, Response, expect


pytestmark = pytest.mark.e2e


def _require_ok(response: Response | None, *, surface: str) -> None:
    assert response is not None, f"{surface} did not return an HTTP response"
    assert response.ok, f"{surface} returned HTTP {response.status}"


def test_home_project_spec_refresh_and_empty_run_center(
    page: Page,
    e2e_base_url: str,
) -> None:
    """Exercise only synthetic draft data; never attest a Human Gate."""
    project_suffix = uuid.uuid4().hex[:12]
    project_name = f"E2E 合成项目 {project_suffix}"
    prd_text = (
        f"合成验收说明 {project_suffix}：内置 Demo 接收虚构问题并返回可观察文本；"
        "不得连接生产系统，不得读取真实用户数据，不得接受明文密钥。"
    )

    response = page.goto(f"{e2e_base_url}/", wait_until="domcontentloaded")
    _require_ok(response, surface="homepage")
    expect(page.locator("html")).to_have_attribute("lang", "zh-CN")
    main = page.get_by_role("main")
    expect(main).to_have_count(1)
    expect(
        main.get_by_role(
            "heading",
            name="把 AI 应用需求转成可复核的验收与回归证据",
            level=1,
            exact=True,
        )
    ).to_be_visible()

    page.keyboard.press("Tab")
    expect(page.get_by_role("link", name="跳到主要内容", exact=True)).to_be_focused()
    page.keyboard.press("Enter")
    expect(main).to_be_focused()

    create_link = main.get_by_role("link", name="创建评测项目", exact=True)
    expect(create_link).to_have_count(1)
    expect(create_link).to_have_attribute("href", "/ui/projects/new")
    create_link.click()
    expect(page).to_have_url(f"{e2e_base_url}/ui/projects/new")
    expect(
        page.get_by_role("heading", name="创建评测项目", level=1, exact=True)
    ).to_be_visible()

    page.get_by_label("项目名称", exact=False).fill(project_name)
    page.get_by_label("项目说明", exact=True).fill("仅用于本地 Compose E2E 的虚构项目。")
    page.get_by_label("AI 应用用途", exact=False).fill("验证虚构问答流程的可观察行为。")
    page.get_by_label("目标用户", exact=False).fill("合成测试操作者")
    page.get_by_label("核心任务", exact=False).fill("回答虚构问题\n拒绝生产数据请求")
    page.get_by_role(
        "button",
        name="创建并继续录入 Spec",
        exact=True,
    ).click()

    expect(
        page.get_by_role("heading", name="录入产品 Spec", level=1, exact=True)
    ).to_be_visible()
    project_id_input = page.locator('input[name="project_id"]')
    expect(project_id_input).to_have_count(1)
    project_id = project_id_input.input_value()
    uuid.UUID(project_id)

    page.get_by_label("PRD / 能力说明", exact=False).fill(prd_text)
    task_dimension = page.locator(
        'input[name="quality_dimensions"][value="task_understanding"]'
    )
    recovery_dimension = page.locator(
        'input[name="quality_dimensions"][value="recovery"]'
    )
    task_dimension.check()
    recovery_dimension.check()
    demo_source = page.locator('input[name="target_source"][value="demo"]')
    expect(demo_source).to_be_checked()
    page.get_by_role("button", name="保存草稿", exact=True).click()

    spec_id_input = page.locator('input[name="spec_version_id"]')
    expect(spec_id_input).to_have_count(1)
    spec_version_id = spec_id_input.input_value()
    uuid.UUID(spec_version_id)

    canonical_spec_url = f"{e2e_base_url}/ui/spec-versions/{spec_version_id}"
    response = page.goto(canonical_spec_url, wait_until="domcontentloaded")
    _require_ok(response, surface="saved Spec page")
    expect(page).to_have_url(canonical_spec_url)
    expect(page.get_by_label("PRD / 能力说明", exact=False)).to_have_value(prd_text)
    expect(task_dimension).to_be_checked()
    expect(recovery_dimension).to_be_checked()
    expect(demo_source).to_be_checked()
    expect(page.get_by_role("link", name=project_name, exact=True)).to_be_visible()

    page.reload(wait_until="domcontentloaded")
    expect(page.get_by_label("PRD / 能力说明", exact=False)).to_have_value(prd_text)
    expect(task_dimension).to_be_checked()
    expect(recovery_dimension).to_be_checked()
    expect(demo_source).to_be_checked()

    response = page.goto(
        f"{e2e_base_url}/ui/projects/{project_id}/runs",
        wait_until="domcontentloaded",
    )
    _require_ok(response, surface="Run center")
    run_main = page.get_by_role("main")
    expect(run_main).to_have_count(1)
    expect(
        run_main.get_by_role("heading", name="运行中心", level=1, exact=True)
    ).to_be_visible()
    expect(run_main.get_by_text("前置条件不足。", exact=True)).to_be_visible()
    expect(run_main.get_by_text("尚无 Run。", exact=True)).to_be_visible()
    expect(
        run_main.get_by_role("button", name="冻结快照并创建 Run", exact=True)
    ).to_have_count(0)


def test_sample_report_surface_is_accessible_and_hardened(
    page: Page,
    e2e_base_url: str,
) -> None:
    response = page.goto(
        f"{e2e_base_url}/sample-report",
        wait_until="domcontentloaded",
    )
    _require_ok(response, surface="sample report")
    headers = {name.lower(): value for name, value in response.all_headers().items()}

    assert headers["cache-control"] == "no-store"
    assert headers["pragma"] == "no-cache"
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-robots-tag"] == "noindex, nofollow"
    publication_state = headers["x-agentproof-sample-report"]
    assert publication_state in {"available", "unavailable"}
    content_security_policy = headers["content-security-policy"]
    assert "base-uri 'none'" in content_security_policy
    assert "frame-ancestors 'none'" in content_security_policy
    if publication_state == "available":
        assert "default-src 'none'" in content_security_policy
        assert "form-action 'none'" in content_security_policy
    else:
        assert "default-src 'self'" in content_security_policy
        assert "script-src 'self'" in content_security_policy
        assert "object-src 'none'" in content_security_policy
        assert "form-action 'self'" in content_security_policy

    main = page.get_by_role("main")
    expect(main).to_have_count(1)
    headings = main.get_by_role("heading", level=1)
    expect(headings).to_have_count(1)
    expect(headings).to_be_visible()


def test_guided_http_smoke_reaches_checksum_valid_report(
    page: Page,
    e2e_base_url: str,
    e2e_golden_set_version_id: str,
    e2e_project_name: str,
) -> None:
    """Run the bundled HTTP Target through the real isolated worker chain."""

    response = page.goto(
        f"{e2e_base_url}/ui/test-my-agent",
        wait_until="domcontentloaded",
    )
    _require_ok(response, surface="guided HTTP setup")
    expect(
        page.get_by_role(
            "heading",
            name="一页接入自己的文本 Agent",
            level=1,
            exact=True,
        )
    ).to_be_visible()

    golden_select = page.get_by_label("已批准 Golden Set", exact=True)
    expect(golden_select).to_have_count(1)
    golden_select.select_option(e2e_golden_set_version_id)
    selected = golden_select.locator("option:checked")
    expect(selected).to_contain_text(e2e_project_name)
    expect(selected).to_contain_text("30 cases")

    suffix = uuid.uuid4().hex[:12]
    page.get_by_label("Agent 名称", exact=True).fill(f"e2e-http-agent-{suffix}")
    page.get_by_label("版本名称", exact=True).fill("e2e-v1")
    page.get_by_label("Endpoint URL", exact=True).fill(
        "http://demo-http-target:8081/invoke"
    )
    page.get_by_label("接口格式", exact=True).select_option("agentproof_canonical")
    page.get_by_label("Model / 版本标识（可选）", exact=True).fill(
        "agentproof-synthetic-http-target-v1"
    )
    page.get_by_label("说明", exact=True).fill(
        "TEST-ONLY / NON-HUMAN / NON-PUBLIC browser E2E"
    )

    page.get_by_text("高级 Mapping、版本与 Secret Ref", exact=True).click()
    page.get_by_label("非敏感 Headers JSON", exact=True).fill(
        '{"X-AgentProof-Data-Classification":"fully_synthetic"}'
    )
    page.get_by_text("调整预算、Judge 与 Critical Gate", exact=True).click()
    page.get_by_label("Judge", exact=True).select_option("disabled")

    page.get_by_label(
        "我确认 Endpoint 只读或使用 Mock，不会产生不可逆外部副作用。",
        exact=True,
    ).check()
    page.get_by_label(
        "我确认这是已授权测试环境，不包含真实用户数据或生产 Trace。",
        exact=True,
    ).check()
    authorization = page.locator('input[name="auto_run_authorized"]')
    expect(authorization).to_have_count(1)
    authorization.check()

    page.get_by_role("button", name="校验配置并开始测试", exact=True).click()
    page.wait_for_url(
        re.compile(r"/ui/guided-http/[0-9a-f-]{36}$"),
        wait_until="domcontentloaded",
        timeout=30_000,
    )
    progress_url = page.url
    assert progress_url.startswith(f"{e2e_base_url}/ui/guided-http/")

    # A reload represents closing/reopening the browser journey. The durable
    # receipt in PostgreSQL must recover the exact TargetVersion and continue.
    page.reload(wait_until="domcontentloaded")
    page.wait_for_url(
        re.compile(r"/ui/reports/[0-9a-f-]{36}$"),
        wait_until="domcontentloaded",
        timeout=120_000,
    )

    expect(
        page.get_by_role("heading", name="验收报告", level=1, exact=True)
    ).to_be_visible()
    expect(page.locator("[data-smoke-scope-warning]")).to_contain_text(
        "这是快速冒烟报告，不是完整验收"
    )
    actual_scope = page.get_by_role("heading", name="本次实际范围", exact=True).locator(
        "xpath=.."
    )
    expect(actual_scope).to_contain_text("快速冒烟")
    expect(actual_scope).to_contain_text("1 / Golden 共 30 条")
    expect(page.locator(".report-json")).to_contain_text(
        '"evaluation_scope": "SMOKE"'
    )
    expect(page.locator(".report-json")).to_contain_text(
        f'"golden_set_version_id": "{e2e_golden_set_version_id}"'
    )
    expect(page.locator(".report-json")).to_contain_text('"total_cases": 1')
