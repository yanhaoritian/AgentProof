import io
import zipfile

import pytest

from agentproof.domain.enums import SourceAuditState
from agentproof.domain.errors import InvalidStateTransition
from agentproof.domain.source_bundle import SourceFinding
from agentproof.domain.state_machines import transition_source_audit
from agentproof.security.source_archive import inspect_source_archive
from agentproof.services.source_audit_plan import SourceCheckpoint, advance_source_checkpoint, build_source_report, plan_source_review, source_stop_reason
from agentproof.services.source_review import (
    MAX_REQUEST_BYTES, SOURCE_REVIEW_VERSION, SourceReviewError, SourceReviewRequest,
    SourceReviewResponse, request_budget_units, validate_source_review_response,
)


def snapshot():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("README.md", "A synthetic arithmetic helper.\n")
        archive.writestr("main.py", "def add(a, b):\n    return a + b\n")
    return inspect_source_archive(buffer.getvalue())


@pytest.mark.parametrize("current", list(SourceAuditState))
@pytest.mark.parametrize("target", list(SourceAuditState))
def test_source_machine_all_edges(current, target):
    allowed = {
        "QUEUED": {"READING", "REPORTING", "CANCELLED", "FAILED"},
        "READING": {"REVIEWING", "REPORTING", "CANCELLED", "FAILED"},
        "REVIEWING": {"REPORTING", "CANCELLED", "FAILED"},
        "REPORTING": {"COMPLETED", "CANCELLED", "FAILED"},
    }
    if target.value in allowed.get(current.value, set()):
        assert transition_source_audit(current, target, report_artifact_persisted=True) == target
    else:
        with pytest.raises(InvalidStateTransition):
            transition_source_audit(current, target, report_artifact_persisted=True)


def test_source_completion_requires_report():
    with pytest.raises(InvalidStateTransition):
        transition_source_audit("REPORTING", "COMPLETED")


def test_model_cannot_bypass_mandatory_read_or_review():
    source = snapshot()
    checkpoint = SourceCheckpoint(last_review_complete=True)
    assert source_stop_reason(source, checkpoint) is None
    request = plan_source_review(source, checkpoint, phase="reading")
    assert len(request.chunks) == len(source.chunks)
    assert request_budget_units(request) > 2048
    result = SourceReviewResponse(business_summary="", review_complete=True)
    checkpoint = advance_source_checkpoint(checkpoint, request, result)
    assert source_stop_reason(source, checkpoint) is None
    request = plan_source_review(source, checkpoint, phase="reviewing")
    checkpoint = advance_source_checkpoint(checkpoint, request, result)
    assert source_stop_reason(source, checkpoint) == "REVIEW_FINISHED"


def test_partial_report_has_no_invented_usage_or_execution():
    source = snapshot()
    report = build_source_report(audit_id="synthetic", snapshot=source, checkpoint=SourceCheckpoint(), rule_findings=[], descriptor={}, completed_rounds=0, budget_reserved_units=4000, stop_reason="TIME_LIMIT")
    assert report["dynamic_tests"] == "NOT_EXECUTED"
    assert report["decision"] == "NEEDS_REVIEW"
    assert report["coverage"]["reviewed_chunks"] == 0
    assert len(report["coverage"]["unread_chunks"]) == len(source.chunks)
    assert report["methodology"]["actual_input_tokens"] is None
    assert report["methodology"]["usage_status"] == "NOT_MEASURED"
    assert all("content" not in item for item in report["evidence"])
    assert "请分别查看规则观察与 AI 待确认问题" in report["business_summary"]
    assert "仅包含确定性" not in report["business_summary"]


def _source_with_files(count=12, content="# synthetic source\n" * 200):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for n in range(count):
            archive.writestr(f"module_{n:02d}.txt", content)
    return inspect_source_archive(buffer.getvalue())


def _ai_finding(identifier, evidence_ids, **changes):
    return SourceFinding(**{
        "finding_id": identifier, "origin": "ai", "category": "STATIC_RISK", "severity": "medium",
        "summary": "Synthetic review observation. " * 25,
        "recommendation": "Inspect the caller contract. " * 25,
        "evidence_ids": evidence_ids, "rule_id": SOURCE_REVIEW_VERSION, "verification": "suspected",
        **changes,
    })


def test_planner_sizes_the_complete_request_without_losing_checkpoint_history():
    source = _source_with_files()
    evidence = source.chunks[0].evidence_id
    checkpoint = SourceCheckpoint(
        read_ids=[c.evidence_id for c in source.chunks],
        business_summary="Synthetic project summary. " * 35,
        business_summary_evidence_ids=[evidence],
        findings=[_ai_finding(f"old-{n}", [evidence]) for n in range(12)],
    )
    original = checkpoint.model_dump(mode="json")
    request = plan_source_review(source, checkpoint, phase="reviewing", model="test-model")
    assert request_budget_units(request, model="test-model") - request.requested_output_tokens <= MAX_REQUEST_BYTES
    assert 1 <= len(request.findings) < 12
    assert checkpoint.model_dump(mode="json") == original
    provided = {c.evidence_id for c in request.chunks}
    assert all(set(f.evidence_ids) <= provided for f in request.findings)
    originals = {c.evidence_id: c.content for c in source.chunks}
    assert all(c.content == originals[c.evidence_id] for c in request.chunks)


def test_capacity_reduction_keeps_the_old_findings_whole_evidence_group():
    source = _source_with_files(count=3)
    ids = [c.evidence_id for c in source.chunks]
    checkpoint = SourceCheckpoint(
        read_ids=ids, business_summary="业" * 3000, business_summary_evidence_ids=ids[:1],
        findings=[_ai_finding("old", ids[:2], summary="中" * 2000, recommendation="文" * 2000)],
    )
    request = plan_source_review(source, checkpoint, phase="reviewing", model="test-model")
    assert len(request.chunks) == 2
    assert set(request.findings[0].evidence_ids) <= {c.evidence_id for c in request.chunks}
    assert request.findings[0].finding_id == "old"
    assert request_budget_units(request, model="test-model") - 2048 <= MAX_REQUEST_BYTES


def test_omitted_summary_context_preserves_prior_business_understanding():
    source = _source_with_files(count=1, content="中" * 3999 + "\n")
    evidence = source.chunks[0].evidence_id
    checkpoint = SourceCheckpoint(
        read_ids=[evidence], business_summary="业" * 3000, business_summary_evidence_ids=[evidence],
        findings=[_ai_finding("old", [evidence], summary="中" * 2000, recommendation="文" * 2000)],
    )
    request = plan_source_review(source, checkpoint, phase="reviewing", model="test-model")
    assert request.business_summary == ""
    result = SourceReviewResponse(
        business_summary="本轮片段的简短补充。", business_summary_evidence_ids=[evidence],
    )
    validate_source_review_response(result, request)
    after = advance_source_checkpoint(checkpoint, request, result)
    assert after.business_summary == checkpoint.business_summary
    assert after.business_summary_evidence_ids == checkpoint.business_summary_evidence_ids
    assert after.findings == checkpoint.findings


def test_minimum_group_over_capacity_has_explicit_partial_report_reason():
    source = _source_with_files(count=3, content="\\" * 1600 + "x" * 1400 + "\n")
    ids = [c.evidence_id for c in source.chunks]
    # These three complete chunks fit during first-pass reading; adding the
    # later valid finding can make its mandatory recheck group exceed capacity.
    reading = plan_source_review(source, SourceCheckpoint(), phase="reading", model="test-model")
    assert len(reading.chunks) == 3
    checkpoint = SourceCheckpoint(read_ids=ids, findings=[_ai_finding(
        "old", ids, summary="Synthetic observation. " * 86,
        recommendation="Inspect expected behavior. " * 73,
    )])
    with pytest.raises(SourceReviewError, match="SOURCE_REVIEW_CAPACITY_LIMIT"):
        plan_source_review(source, checkpoint, phase="reviewing", model="test-model")
    report = build_source_report(
        audit_id="synthetic", snapshot=source, checkpoint=checkpoint, rule_findings=[], descriptor={},
        completed_rounds=1, budget_reserved_units=request_budget_units(reading, model="test-model"),
        stop_reason="SOURCE_REVIEW_CAPACITY_LIMIT",
    )
    assert report["methodology"]["stop_reason"] == "SOURCE_REVIEW_CAPACITY_LIMIT"
    assert report["findings"] == [checkpoint.findings[0].model_dump(mode="json")]
    assert report["dynamic_tests"] == "NOT_EXECUTED"


def test_batch_local_finding_ids_do_not_overwrite_or_abort_later_batches():
    source = _source_with_files(count=2, content="Synthetic text.\n")
    checkpoint = SourceCheckpoint()
    for chunk in source.chunks:
        request = SourceReviewRequest(phase="reading", chunks=[chunk])
        response = SourceReviewResponse(
            business_summary="", findings=[_ai_finding("ai-001", [chunk.evidence_id])],
        )
        validate_source_review_response(response, request)
        checkpoint = advance_source_checkpoint(checkpoint, request, response)
    assert len(checkpoint.findings) == 2
    assert len({f.finding_id for f in checkpoint.findings}) == 2
    assert all(f.finding_id.startswith("AI-") for f in checkpoint.findings)
    assert {tuple(f.evidence_ids) for f in checkpoint.findings} == {(c.evidence_id,) for c in source.chunks}
    assert response.findings[0].finding_id == "ai-001"  # raw response provenance is unchanged


def test_system_assigned_finding_ids_support_normal_later_recheck():
    source = _source_with_files(count=1, content="Synthetic text.\n")
    chunk = source.chunks[0]
    first = SourceReviewRequest(phase="reading", chunks=[chunk])
    checkpoint = advance_source_checkpoint(SourceCheckpoint(), first, SourceReviewResponse(
        business_summary="", findings=[_ai_finding("ai-001", [chunk.evidence_id])],
    ))
    old = checkpoint.findings[0]
    request = plan_source_review(source, checkpoint, phase="reviewing", model="test-model")
    response = SourceReviewResponse(
        business_summary="", findings=[old.model_copy(update={"verification": "dismissed"})], review_complete=True,
    )
    validate_source_review_response(response, request)
    after = advance_source_checkpoint(checkpoint, request, response)
    assert len(after.findings) == 1
    assert after.findings[0].finding_id == old.finding_id
    assert after.findings[0].verification == "dismissed"


def test_read_coverage_counts_only_the_capacity_fitted_batch():
    source = _source_with_files(count=3, content="\\" * 3999 + "\n")
    request = plan_source_review(source, SourceCheckpoint(), phase="reading", model="test-model")
    assert len(request.chunks) < len(source.chunks)
    after = advance_source_checkpoint(SourceCheckpoint(), request, SourceReviewResponse(business_summary=""))
    assert after.read_ids == [c.evidence_id for c in request.chunks]
    assert len(after.read_ids) < len(source.chunks)


def test_rediscovered_new_hypothesis_cannot_reset_an_unpresented_old_review():
    source = _source_with_files(count=1, content="Synthetic text.\n")
    chunk = source.chunks[0]
    request = SourceReviewRequest(phase="reading", chunks=[chunk])
    response = SourceReviewResponse(business_summary="", findings=[_ai_finding("ai-001", [chunk.evidence_id])])
    checkpoint = advance_source_checkpoint(SourceCheckpoint(), request, response)
    old = checkpoint.findings[0].model_copy(update={"verification": "dismissed"})
    checkpoint.findings = [old]
    after = advance_source_checkpoint(checkpoint, request, response)
    assert after.findings == [old]


def test_unfinished_call_makes_total_usage_unknown_even_after_known_round():
    report = build_source_report(audit_id="synthetic", snapshot=snapshot(), checkpoint=SourceCheckpoint(actual_input_tokens=100, actual_output_tokens=50), rule_findings=[], descriptor={}, completed_rounds=1, budget_reserved_units=8000, stop_reason="AMBIGUOUS_MODEL_CALL", incomplete_reserved_calls=1)
    assert report["methodology"]["usage_status"] == "NOT_MEASURED"
    assert report["methodology"]["actual_input_tokens"] is None


def test_requested_counterevidence_does_not_stop_as_no_progress():
    source = snapshot()
    checkpoint = SourceCheckpoint(read_ids=[c.evidence_id for c in source.chunks], review_rounds=2, no_progress_rounds=2, follow_up_evidence_ids=[source.chunks[0].evidence_id])
    assert source_stop_reason(source, checkpoint) is None
