from __future__ import annotations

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
