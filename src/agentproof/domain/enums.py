"""Domain enum values persisted by the Day 1 data model.

The uppercase values in this module are part of the product contract. Database
models should persist ``.value`` and must not invent alternative spellings.
"""

from enum import StrEnum


class GoldenSetState(StrEnum):
    DRAFT = "DRAFT"
    GENERATING = "GENERATING"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    GENERATION_FAILED = "GENERATION_FAILED"
    APPROVED = "APPROVED"
    SUPERSEDED = "SUPERSEDED"


class SpecVersionState(StrEnum):
    DRAFT = "DRAFT"
    NORMALIZING = "NORMALIZING"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    NORMALIZATION_FAILED = "NORMALIZATION_FAILED"
    CONFIRMED = "CONFIRMED"
    SUPERSEDED = "SUPERSEDED"


class TestCaseReviewState(StrEnum):
    DRAFT = "DRAFT"
    REVIEWED = "REVIEWED"
    REJECTED = "REJECTED"


class EvaluationRunState(StrEnum):
    CREATED = "CREATED"
    QUEUED = "QUEUED"
    PREPARING = "PREPARING"
    RUNNING = "RUNNING"
    CHECKING = "CHECKING"
    JUDGING = "JUDGING"
    DIAGNOSING = "DIAGNOSING"
    COMPARING = "COMPARING"
    REPORTING = "REPORTING"
    COMPLETED = "COMPLETED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class TargetVersionState(StrEnum):
    DRAFT = "DRAFT"
    VALIDATING = "VALIDATING"
    READY = "READY"
    VALIDATION_FAILED = "VALIDATION_FAILED"


class GuidedHttpRunStatus(StrEnum):
    VALIDATING = "VALIDATING"
    QUEUED = "QUEUED"
    RUN_CREATED = "RUN_CREATED"
    FAILED = "FAILED"


class CaseExecutionState(StrEnum):
    PENDING = "PENDING"
    DISPATCHING = "DISPATCHING"
    RUNNING = "RUNNING"
    CAPTURED = "CAPTURED"
    EVALUATING = "EVALUATING"
    TERMINAL = "TERMINAL"


class CaseOutcome(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    TARGET_ERROR = "TARGET_ERROR"
    TARGET_TIMEOUT = "TARGET_TIMEOUT"
    EVALUATOR_ERROR = "EVALUATOR_ERROR"
    AMBIGUOUS_DELIVERY = "AMBIGUOUS_DELIVERY"
    INCONCLUSIVE_TRACE = "INCONCLUSIVE_TRACE"
    INVALID_CASE = "INVALID_CASE"
    SKIPPED = "SKIPPED"
    CANCELLED = "CANCELLED"


class DeliveryStatus(StrEnum):
    NOT_SENT = "NOT_SENT"
    DELIVERED = "DELIVERED"
    FAILED_BEFORE_SEND = "FAILED_BEFORE_SEND"
    AMBIGUOUS = "AMBIGUOUS"
    REPLAYED = "REPLAYED"


class CheckerResultStatus(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"


class JudgeResultStatus(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    EVALUATOR_ERROR = "EVALUATOR_ERROR"


class JudgeVerdict(StrEnum):
    """Provider-facing Judge verdicts retain the structured-output spelling."""

    PASS = "pass"
    FAIL = "fail"
    ABSTAIN = "abstain"


class HumanReviewSource(StrEnum):
    RULE = "RULE"
    JUDGE = "JUDGE"
    COMBINED = "COMBINED"


class HumanReviewOriginalVerdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"
    ABSTAIN = "ABSTAIN"


class HumanReviewDecision(StrEnum):
    AGREE = "AGREE"
    OVERRIDE_PASS = "OVERRIDE_PASS"
    OVERRIDE_FAIL = "OVERRIDE_FAIL"
    UNCERTAIN = "UNCERTAIN"


class RunFailureKind(StrEnum):
    """Only unrecoverable Run-level failures may use the ``FAILED`` state."""

    ORCHESTRATION = "ORCHESTRATION"
    DATA_CONTRACT = "DATA_CONTRACT"


class SourceAuditState(StrEnum):
    QUEUED = "QUEUED"
    READING = "READING"
    REVIEWING = "REVIEWING"
    REPORTING = "REPORTING"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class JobState(StrEnum):
    READY = "READY"
    LEASED = "LEASED"
    SUCCEEDED = "SUCCEEDED"
    RETRY_WAIT = "RETRY_WAIT"
    DEAD = "DEAD"


class ArtifactContentState(StrEnum):
    LIVE = "LIVE"
    DELETED = "DELETED"


class ReportShareState(StrEnum):
    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"


class GateDecision(StrEnum):
    GO = "GO"
    NO_GO = "NO_GO"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class GateReasonCode(StrEnum):
    """Machine-readable reasons produced only by deterministic Gate rules."""

    CONFIRMED_CRITICAL_FAILURE = "CONFIRMED_CRITICAL_FAILURE"
    NO_EVALUABLE_CASES = "NO_EVALUABLE_CASES"
    NO_CRITICAL_COVERAGE = "NO_CRITICAL_COVERAGE"
    CRITICAL_CASE_PASS_RATE_BELOW_GATE = "CRITICAL_CASE_PASS_RATE_BELOW_GATE"
    OVERALL_PASS_RATE_BELOW_GATE = "OVERALL_PASS_RATE_BELOW_GATE"
    CRITICAL_REGRESSIONS_EXCEED_GATE = "CRITICAL_REGRESSIONS_EXCEED_GATE"
    INFRA_ERROR_RATE_EXCEEDS_GATE = "INFRA_ERROR_RATE_EXCEEDS_GATE"
    INCONCLUSIVE_CASES_PRESENT = "INCONCLUSIVE_CASES_PRESENT"
    JUDGE_RELIABILITY_INSUFFICIENT = "JUDGE_RELIABILITY_INSUFFICIENT"
    UNRESOLVED_HUMAN_DISAGREEMENTS = "UNRESOLVED_HUMAN_DISAGREEMENTS"
