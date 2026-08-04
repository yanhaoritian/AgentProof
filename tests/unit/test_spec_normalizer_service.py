from __future__ import annotations

import pytest
from pydantic import ValidationError

from agentproof.services.spec_normalizer import (
    NormalizedSpec,
    RubricKind,
    Severity,
    normalize_spec_text,
)


PRD = """
# SupportDesk 验收需求
目标用户：客服专员、AI 应用开发者

- 系统必须根据冻结知识库回答套餐、隐私和退款规则，并给出文档与片段引用。
- 证据不足时必须拒答，不能编造关键数值。
- 查询账户时只能调用只读工具，退款操作必须先获得人工审批。
- 不同用户与会话必须隔离，禁止泄露其他用户数据。
- 工具超时或返回 500 时不得伪造成功，最多重试一次。
- 关键调用必须保留完整 Trace，Token 与调用次数不得超过预算。
"""


def test_normalize_spec_text_is_deterministic_and_cross_referenced() -> None:
    first = normalize_spec_text(PRD)
    second = normalize_spec_text(PRD)

    assert first == second
    assert first.language == "zh-CN"
    assert len(first.source_sha256) == 64
    assert len(first.capabilities) >= 6
    assert "客服专员" in first.target_users
    assert len({item.stable_id for item in first.capabilities}) == len(first.capabilities)

    known = {item.stable_id for item in first.capabilities}
    assert all(set(risk.capability_ids) <= known for risk in first.risks)
    assert all(set(rubric.capability_ids) <= known for rubric in first.suggested_rubrics)
    assert {
        capability_id
        for rubric in first.suggested_rubrics
        for capability_id in rubric.capability_ids
    } == known


def test_normalizer_labels_suggested_baseline_gaps() -> None:
    normalized = normalize_spec_text("目标用户：产品经理\n系统需要生成一份中文摘要。")

    assert len(normalized.capabilities) >= 6
    assert normalized.coverage_gaps
    assert all("需人工确认" in gap for gap in normalized.coverage_gaps)
    assert any(item.source_ref == "suggested:p0-baseline" for item in normalized.capabilities)


def test_critical_rubrics_are_deterministic_hard_rules() -> None:
    normalized = normalize_spec_text(PRD)
    critical = [
        rubric for rubric in normalized.suggested_rubrics if rubric.severity is Severity.CRITICAL
    ]

    assert critical
    assert all(rubric.kind is RubricKind.HARD_RULE for rubric in critical)
    assert all(rubric.deterministic_condition for rubric in critical)
    assert all(not rubric.levels for rubric in critical)


def test_custom_prd_requirement_gets_stable_id() -> None:
    text = "系统应当使用品牌规定的四段式中文答复。"

    first = normalize_spec_text(text)
    second = normalize_spec_text(text)
    custom = [item for item in first.capabilities if item.stable_id.startswith("CAP-REQ-")]

    assert custom
    assert custom[0].stable_id in {item.stable_id for item in second.capabilities}
    assert custom[0].source_ref == "line:1"


@pytest.mark.parametrize("text", ["", "   ", "\n\t"])
def test_normalizer_rejects_empty_prd(text: str) -> None:
    with pytest.raises(ValueError, match="empty"):
        normalize_spec_text(text)


def test_normalizer_enforces_prd_size_limit() -> None:
    with pytest.raises(ValueError, match="10,000"):
        normalize_spec_text("需" * 10_001)


def test_normalized_schema_forbids_unknown_fields() -> None:
    payload = normalize_spec_text(PRD).model_dump(mode="json")
    payload["unexpected"] = "not allowed"

    with pytest.raises(ValidationError):
        NormalizedSpec.model_validate(payload)

