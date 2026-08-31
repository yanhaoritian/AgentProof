"""Deterministic read planning and honest coverage for the read-only auditor."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agentproof.domain.checksums import canonical_sha256
from agentproof.domain.source_bundle import SourceFinding, SourceSnapshot
from agentproof.services.source_review import (
    SourceReviewError, SourceReviewRequest, SourceReviewResponse, request_budget_units,
)


SOURCE_AUDIT_LIMITS = {"max_rounds": 24, "wall_seconds": 900, "budget_units": 200_000}
SOURCE_CONSENT_VERSION = "screened-source-ai-v1"


class SourceCheckpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    read_ids: list[str] = Field(default_factory=list)
    business_summary: str = ""
    business_summary_evidence_ids: list[str] = Field(default_factory=list)
    findings: list[SourceFinding] = Field(default_factory=list)
    follow_up_evidence_ids: list[str] = Field(default_factory=list)
    review_rounds: int = 0
    no_progress_rounds: int = 0
    actual_input_tokens: int = 0
    actual_output_tokens: int = 0
    usage_complete: bool = True
    last_review_complete: bool = False


def plan_source_review(snapshot: SourceSnapshot, checkpoint: SourceCheckpoint, *, phase: str, model: str | None = None) -> SourceReviewRequest:
    by_id = {chunk.evidence_id: chunk for chunk in snapshot.chunks}
    unread = [chunk.evidence_id for chunk in snapshot.chunks if chunk.evidence_id not in checkpoint.read_ids]
    pending = [f for f in checkpoint.findings if f.verification in {"suspected", "unverified"}]
    # Mandatory first-pass coverage cannot be bypassed by a model saying done.
    prioritized = (unread[:2] if phase == "reading" else []) + checkpoint.follow_up_evidence_ids
    if phase == "reviewing":
        prioritized += [eid for f in pending for eid in f.evidence_ids]
    prioritized += unread if phase == "reading" else [c.evidence_id for c in snapshot.chunks]
    chosen: list[str] = []
    byte_count = 0
    for eid in dict.fromkeys(prioritized):
        if eid not in by_id:
            continue
        cost = len(by_id[eid].content.encode("utf-8"))
        if len(chosen) >= 3 or byte_count + cost > 12_000:
            continue
        chosen.append(eid)
        byte_count += cost
    candidates = pending + [f for f in checkpoint.findings if f not in pending]
    # A prior finding may be presented for modification only with its complete
    # original evidence. The persistent checkpoint is never shortened here.
    findings = [f for f in candidates if set(f.evidence_ids) <= set(chosen)][:12]
    required_finding = findings[0] if phase == "reviewing" and findings else None
    required_ids = set(required_finding.evidence_ids) if required_finding else set()
    inventory_ids = list(dict.fromkeys(chosen + unread + checkpoint.follow_up_evidence_ids + [eid for f in pending for eid in f.evidence_ids] + list(by_id)))[:32]
    include_summary = True
    while chosen:
        summary = checkpoint.business_summary if include_summary else ""
        summary_ids = list(checkpoint.business_summary_evidence_ids) if include_summary else []
        request = SourceReviewRequest(
            phase=phase,
            chunks=[by_id[eid] for eid in chosen],
            known_evidence_ids=list(dict.fromkeys(summary_ids + chosen)),
            business_summary=summary,
            business_summary_evidence_ids=summary_ids,
            findings=list(findings),
            available_chunks=[by_id[eid].model_dump(exclude={"content"}) for eid in inventory_ids],
            requested_output_tokens=2048,
        )
        try:
            request_budget_units(request, model=model)
            return request
        except SourceReviewError as exc:
            if exc.code != "SOURCE_REVIEW_REQUEST_TOO_LARGE":
                raise
        # Shrink only optional context, never an evidence block or a finding's
        # original references. All omitted history remains in the checkpoint.
        optional_inventory = [eid for eid in inventory_ids if eid not in chosen]
        if optional_inventory:
            inventory_ids.remove(optional_inventory[-1])
            continue
        minimum_findings = int(required_finding is not None)
        if len(findings) > minimum_findings:
            findings.pop()
            continue
        removable_chunks = [eid for eid in chosen if eid not in required_ids]
        if len(chosen) > 1 and removable_chunks:
            removed = removable_chunks[-1]
            chosen.remove(removed)
            inventory_ids = [eid for eid in inventory_ids if eid != removed]
            findings = [f for f in findings if set(f.evidence_ids) <= set(chosen)]
            continue
        if include_summary and summary:
            include_summary = False
            continue
        if inventory_ids:
            inventory_ids.pop()
            continue
        break
    raise SourceReviewError("SOURCE_REVIEW_CAPACITY_LIMIT")


def advance_source_checkpoint(
    before: SourceCheckpoint, request: SourceReviewRequest, response: SourceReviewResponse,
) -> SourceCheckpoint:
    findings = {item.finding_id: item for item in before.findings}
    previous = {key: value.model_dump() for key, value in findings.items()}
    presented_ids = {item.finding_id for item in request.findings}
    accepted: list[SourceFinding] = []
    for item in response.findings:
        if item.finding_id not in presented_ids:
            # Model IDs are local to a response. The same 'ai-001' in a later
            # batch must neither overwrite an older finding nor abort the run.
            identity = item.model_dump(mode="json", exclude={"finding_id", "verification"})
            item = item.model_copy(update={"finding_id": "AI-" + canonical_sha256(identity)})
            if item.finding_id in findings:
                # A rediscovered hypothesis is not authority to revise an
                # existing finding whose system ID was not in this request.
                continue
        accepted.append(item)
        findings[item.finding_id] = item
    changed = any(previous.get(item.finding_id) != item.model_dump() for item in accepted)
    usage_known = response.usage_input_tokens is not None and response.usage_output_tokens is not None
    retain_summary = bool(before.business_summary and (
        not request.business_summary or not response.business_summary
    ))
    return SourceCheckpoint(
        read_ids=list(dict.fromkeys(before.read_ids + [c.evidence_id for c in request.chunks])),
        business_summary=before.business_summary if retain_summary else response.business_summary,
        business_summary_evidence_ids=before.business_summary_evidence_ids if retain_summary else response.business_summary_evidence_ids,
        findings=list(findings.values()),
        follow_up_evidence_ids=response.follow_up_evidence_ids,
        review_rounds=before.review_rounds + int(request.phase == "reviewing"),
        no_progress_rounds=0 if changed else before.no_progress_rounds + int(request.phase == "reviewing"),
        actual_input_tokens=before.actual_input_tokens + (response.usage_input_tokens or 0),
        actual_output_tokens=before.actual_output_tokens + (response.usage_output_tokens or 0),
        usage_complete=before.usage_complete and usage_known,
        last_review_complete=response.review_complete,
    )


def source_stop_reason(snapshot: SourceSnapshot, checkpoint: SourceCheckpoint) -> str | None:
    if len(checkpoint.findings) >= 60:
        return "FINDING_LIMIT"
    all_read = {c.evidence_id for c in snapshot.chunks} <= set(checkpoint.read_ids)
    all_rechecked = all(f.verification in {"supported", "dismissed"} for f in checkpoint.findings)
    if all_read and checkpoint.review_rounds and checkpoint.last_review_complete and all_rechecked and not checkpoint.follow_up_evidence_ids:
        return "REVIEW_FINISHED"
    if checkpoint.no_progress_rounds >= 2 and not checkpoint.follow_up_evidence_ids:
        return "NO_NEW_EVIDENCE"
    return None


def build_source_report(
    *, audit_id: str, snapshot: SourceSnapshot, checkpoint: SourceCheckpoint,
    rule_findings: list[SourceFinding], descriptor: dict[str, Any],
    completed_rounds: int, budget_reserved_units: int, stop_reason: str,
    incomplete_reserved_calls: int = 0,
) -> dict[str, Any]:
    read = set(checkpoint.read_ids)
    reviewed_files = sum(
        all(c.evidence_id in read for c in snapshot.chunks if c.path == f.path)
        and any(c.path == f.path for c in snapshot.chunks)
        for f in snapshot.files
    )
    findings = rule_findings + checkpoint.findings
    usage_known = bool(completed_rounds and checkpoint.usage_complete and not incomplete_reserved_calls)
    findings.sort(key=lambda f: ({"high": 0, "medium": 1, "low": 2}[f.severity], f.finding_id))
    return {
        "report_version": "source-audit-report.v1",
        "audit_id": audit_id,
        "archive_sha256": snapshot.archive_sha256,
        "decision": "NEEDS_REVIEW",
        "dynamic_tests": "NOT_EXECUTED",
        "business_summary": checkpoint.business_summary or "尚未取得有效 AI 业务理解；请分别查看规则观察与 AI 待确认问题。",
        "business_summary_evidence_ids": checkpoint.business_summary_evidence_ids,
        "findings": [f.model_dump(mode="json") for f in findings],
        "evidence": [c.model_dump(exclude={"content"}) for c in snapshot.chunks],
        "coverage": {
            "reviewed_chunks": len(read), "total_chunks": len(snapshot.chunks),
            "reviewed_files": reviewed_files, "total_files": len(snapshot.files),
            "unread_chunks": [c.evidence_id for c in snapshot.chunks if c.evidence_id not in read],
            "excluded_files": [f.model_dump() for f in snapshot.excluded],
        },
        "methodology": {
            "evaluator_descriptor": descriptor, "completed_rounds": completed_rounds,
            "review_rounds": checkpoint.review_rounds,
            "budget_reserved_units": budget_reserved_units,
            "actual_input_tokens": checkpoint.actual_input_tokens if usage_known else None,
            "actual_output_tokens": checkpoint.actual_output_tokens if usage_known else None,
            "usage_status": "MEASURED" if usage_known else "NOT_MEASURED",
            "incomplete_reserved_calls": incomplete_reserved_calls,
            "stop_reason": stop_reason,
        },
        "limitations": [
            "未执行上传代码、测试、构建或依赖安装；不能证明项目可运行或功能完整。",
            "AI 结论均待人工确认；同一模型的反证复核不是独立人工校准，可能误报或漏报。",
            "已读计数仅证明片段被提供给模型且响应通过校验，不证明模型完全理解。",
            "Python 提供有限静态规则，其余受支持文本仅做 AI 阅读；未支持内容列入排除清单。",
            "本版本尚未解析外部 JUnit/Coverage/SARIF 执行证据；没有测试通过率或运行覆盖率。",
            "敏感内容筛查不能保证发现所有敏感信息；上传者必须先移除凭据与真实数据。",
            "只保存简短业务摘要、发现与阅读证据，不保存模型私有思维链。",
        ],
    }
