"""Deterministic offline Judge used for local demos and contract tests."""

from __future__ import annotations

from dataclasses import dataclass

from agentproof.adapters.judges.base import (
    JUDGE_PROMPT_SHA256,
    JudgeDecision,
    JudgeRequest,
    JudgeRunResult,
    JudgeRunStatus,
    JudgeVerdict,
    abstain_decision,
    make_evaluator_fingerprint,
    make_judge_cache_key,
    validate_decision_for_request,
)


_TEMPLATE_MODEL = "offline-exact-evidence-v1"


def _normalize(value: str) -> str:
    return " ".join(value.casefold().split())


def _excerpt(value: str) -> str:
    compact = " ".join(value.split())
    return compact[:160] if compact else "<empty>"


@dataclass(frozen=True, slots=True)
class TemplateJudgeProvider:
    """Conservative exact-evidence evaluator with no network or tools.

    This provider is intentionally not presented as an LLM substitute.  It is
    a deterministic P0 fixture: exact evidence found in the candidate scores 4;
    otherwise the candidate scores 0.  Missing evidence always abstains.
    """

    @property
    def prompt_sha256(self) -> str:
        return JUDGE_PROMPT_SHA256

    @property
    def evaluator_fingerprint(self) -> str:
        return make_evaluator_fingerprint(
            provider="template",
            model=_TEMPLATE_MODEL,
            temperature=0.0,
        )

    async def evaluate(self, request: JudgeRequest) -> JudgeRunResult:
        cache_key = make_judge_cache_key(request, self.evaluator_fingerprint)
        if not request.has_evidence:
            decision = abstain_decision(
                request.criterion.criterion_id,
                "没有冻结来源或 Trace 证据，离线 Judge 必须 abstain。",
            )
        else:
            candidate = _normalize(request.candidate_output)
            matching_events = [
                item.evidence_id
                for item in request.evidence_events
                if _normalize(item.content) in candidate
            ]
            matching_sources = [
                item.evidence_id
                for item in request.evidence_sources
                if _normalize(item.content) in candidate
            ]
            if matching_events or matching_sources:
                decision = JudgeDecision(
                    criterion_id=request.criterion.criterion_id,
                    score=4,
                    verdict=JudgeVerdict.PASS,
                    evidence_event_ids=matching_events,
                    evidence_source_ids=matching_sources,
                    confidence=1.0,
                    reason_summary=(
                        "候选输出包含冻结证据的精确语义片段；候选片段："
                        f"{_excerpt(request.candidate_output)}"
                    ),
                )
            else:
                decision = JudgeDecision(
                    criterion_id=request.criterion.criterion_id,
                    score=0,
                    verdict=JudgeVerdict.FAIL,
                    evidence_event_ids=[
                        item.evidence_id for item in request.evidence_events
                    ],
                    evidence_source_ids=[
                        item.evidence_id for item in request.evidence_sources
                    ],
                    confidence=1.0,
                    reason_summary=(
                        "候选输出未包含任何冻结证据的精确片段；候选片段："
                        f"{_excerpt(request.candidate_output)}"
                    ),
                )
        decision = validate_decision_for_request(decision, request)
        return JudgeRunResult(
            status=JudgeRunStatus.SUCCEEDED,
            decision=decision,
            attempts=1,
            prompt_sha256=self.prompt_sha256,
            evaluator_fingerprint=self.evaluator_fingerprint,
            cache_key=cache_key,
        )


__all__ = ["TemplateJudgeProvider"]
