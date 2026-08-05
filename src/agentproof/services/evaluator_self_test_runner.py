"""Executable runner for the bundled evaluator mutation self-test.

The frozen fixture manifest is the only defect-label authority.  The runner
executes one clean control and one isolated faulty variant for every explicit
case/fault assignment, then delegates all validity and metric calculations to
the pure evaluator self-test service.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from enum import StrEnum
from pathlib import Path
from typing import Literal, Mapping, Self
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agentproof.adapters.checkers import CheckerStatus, evaluate_builtin_checkers
from agentproof.adapters.targets import (
    CanonicalCase,
    CanonicalMessage,
    DemoFaultFlag,
    InvocationContext,
    SupportDeskDemoAdapter,
)
from agentproof.services.evaluator_self_test import (
    ConfusionDisposition,
    EvaluatorSelfTestContractError,
    EvaluatorSelfTestInput,
    EvaluatorSelfTestReport,
    GroundTruthSource,
    MutationValidityStatus,
    SelfTestObservation,
    SelfTestVariant,
    assess_builtin_demo_mutation,
    evaluate_evaluator_self_test,
    extract_builtin_fixture_manifest,
)
from agentproof.services.metrics import (
    BinaryLabel,
    ConfusionMatrix,
    RatioMetric,
)


_CODE_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_IMAGE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


class CodeShaSource(StrEnum):
    ARGUMENT = "ARGUMENT"
    ENVIRONMENT = "ENVIRONMENT"
    GIT_HEAD = "GIT_HEAD"
    SOURCE_TREE = "SOURCE_TREE"


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class RecordedSelfTestObservation(_FrozenModel):
    """Raw observation plus the validity/disposition derived by the evaluator."""

    observation: SelfTestObservation
    mutation_validity: MutationValidityStatus
    mutation_validity_reason_code: str
    disposition: ConfusionDisposition | None


class EvaluatorSelfTestRatios(_FrozenModel):
    precision: RatioMetric
    recall: RatioMetric
    f1: RatioMetric
    defect_detection_recall: RatioMetric
    clean_false_positive_rate: RatioMetric
    critical_miss_rate: RatioMetric


class EvaluatorSelfTestRun(_FrozenModel):
    """Machine-readable output of one deterministic bundled self-test run."""

    schema_version: Literal["agentproof.evaluator-self-test-run.v2"] = (
        "agentproof.evaluator-self-test-run.v2"
    )
    fixture_manifest_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    code_sha: str = Field(pattern=r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
    code_sha_source: CodeShaSource
    source_tree_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    agentproof_image_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    observation_count: int = Field(ge=0)
    observations: tuple[RecordedSelfTestObservation, ...]
    confusion: ConfusionMatrix
    ratios: EvaluatorSelfTestRatios
    report: EvaluatorSelfTestReport

    @field_validator("fixture_manifest_hash", "source_tree_sha256", mode="before")
    @classmethod
    def sha256_fields_are_canonical(cls, value: object) -> object:
        if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
            raise ValueError("SHA-256 fields must be 64 lowercase hexadecimal characters")
        return value

    @field_validator("code_sha", mode="before")
    @classmethod
    def code_sha_is_canonical(cls, value: object) -> object:
        if type(value) is not str or _CODE_SHA_RE.fullmatch(value) is None:
            raise ValueError(
                "code SHA must be 40 or 64 lowercase hexadecimal characters"
            )
        return value

    @field_validator("agentproof_image_digest", mode="before")
    @classmethod
    def image_digest_is_a_real_canonical_id(cls, value: object) -> object:
        if type(value) is not str or _IMAGE_DIGEST_RE.fullmatch(value) is None:
            raise ValueError("AgentProof image digest must be a canonical sha256 image ID")
        if value == f"sha256:{'0' * 64}":
            raise ValueError("AgentProof image digest must not be the pending placeholder")
        return value

    @model_validator(mode="after")
    def output_is_internally_consistent(self) -> Self:
        if self.code_sha_source is CodeShaSource.SOURCE_TREE:
            if self.code_sha != self.source_tree_sha256:
                raise ValueError("source-tree code SHA must match source_tree_sha256")
        elif self.code_sha_source is CodeShaSource.GIT_HEAD and len(self.code_sha) != 40:
            raise ValueError("Git HEAD code SHA must contain exactly 40 hexadecimal characters")
        if self.observation_count != len(self.observations):
            raise ValueError("observation_count does not match observations")
        if self.fixture_manifest_hash != self.report.fixture_manifest_hash:
            raise ValueError("fixture manifest hash does not match the report")
        if self.confusion != self.report.overall_metrics.pipeline.confusion:
            raise ValueError("confusion does not match the pipeline report")
        metrics = self.report.overall_metrics
        expected_ratios = EvaluatorSelfTestRatios(
            precision=metrics.pipeline.precision,
            recall=metrics.pipeline.recall,
            f1=metrics.pipeline.f1,
            defect_detection_recall=metrics.defect_detection_recall,
            clean_false_positive_rate=metrics.clean_false_positive_rate,
            critical_miss_rate=metrics.critical_miss_rate,
        )
        if self.ratios != expected_ratios:
            raise ValueError("ratios do not match the pipeline report")
        return self


def _repository_root() -> Path:
    return Path(__file__).resolve().parents[3]


def default_fixture_path(repository_root: Path | None = None) -> Path:
    root = (repository_root or _repository_root()).resolve()
    selected = root / "fixtures" / "supportdesk_demo" / "seed_cases.json"
    if not selected.is_file():
        raise EvaluatorSelfTestContractError(
            "bundled SupportDesk evaluator self-test fixture was not found"
        )
    return selected


def source_tree_sha256(repository_root: Path | None = None) -> str:
    """Hash the checked-out Python sources, including paths and file bytes."""

    root = (repository_root or _repository_root()).resolve()
    source_root = root / "src" / "agentproof"
    if not source_root.is_dir():
        raise EvaluatorSelfTestContractError("AgentProof source tree was not found")
    digest = hashlib.sha256()
    paths = sorted(source_root.rglob("*.py"), key=lambda item: item.as_posix())
    if not paths:
        raise EvaluatorSelfTestContractError("AgentProof source tree contains no Python files")
    for path in paths:
        relative = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        content = path.read_bytes()
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _git_directory(root: Path) -> Path | None:
    marker = root / ".git"
    if marker.is_dir():
        return marker
    if not marker.is_file():
        return None
    text = marker.read_text(encoding="utf-8").strip()
    if not text.startswith("gitdir:"):
        return None
    candidate = Path(text.split(":", 1)[1].strip())
    return candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()


def _git_head_sha(root: Path) -> str | None:
    git_dir = _git_directory(root)
    if git_dir is None:
        return None
    head_path = git_dir / "HEAD"
    if not head_path.is_file():
        return None
    head = head_path.read_text(encoding="utf-8").strip()
    if _CODE_SHA_RE.fullmatch(head):
        return head
    if not head.startswith("ref:"):
        return None
    ref = head.split(":", 1)[1].strip()
    loose_ref = git_dir / Path(ref)
    if loose_ref.is_file():
        candidate = loose_ref.read_text(encoding="utf-8").strip()
        return candidate if _CODE_SHA_RE.fullmatch(candidate) else None
    packed_refs = git_dir / "packed-refs"
    if packed_refs.is_file():
        for line in packed_refs.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith(("#", "^")):
                continue
            candidate, _, packed_ref = line.partition(" ")
            if packed_ref == ref and _CODE_SHA_RE.fullmatch(candidate):
                return candidate
    return None


def resolve_code_sha(
    explicit: str | None = None,
    *,
    repository_root: Path | None = None,
    tree_sha256: str | None = None,
) -> tuple[str, CodeShaSource]:
    """Resolve an auditable revision without invoking a shell command."""

    root = (repository_root or _repository_root()).resolve()
    environment_sha = os.environ.get("AGENTPROOF_CODE_SHA")
    if environment_sha in {"unversioned-development", "unknown"}:
        environment_sha = None
    candidates = (
        (explicit, CodeShaSource.ARGUMENT),
        (environment_sha, CodeShaSource.ENVIRONMENT),
        (_git_head_sha(root), CodeShaSource.GIT_HEAD),
    )
    for value, source in candidates:
        if type(value) is str and _CODE_SHA_RE.fullmatch(value):
            return value, source
        if value:
            raise EvaluatorSelfTestContractError(
                f"{source.value} code SHA must be 40 or 64 lowercase hexadecimal characters"
            )
    fallback = tree_sha256 or source_tree_sha256(root)
    if type(fallback) is not str or _SHA256_RE.fullmatch(fallback) is None:
        raise EvaluatorSelfTestContractError(
            "source-tree SHA must be 64 lowercase hexadecimal characters"
        )
    return fallback, CodeShaSource.SOURCE_TREE


def resolve_image_digest(explicit: str | None = None) -> str:
    """Resolve and strictly bind the actual application Docker image ID."""

    environment_digest = os.environ.get("AGENTPROOF_IMAGE_DIGEST")
    if explicit is not None and environment_digest is not None:
        if explicit != environment_digest:
            raise EvaluatorSelfTestContractError(
                "explicit image digest does not match AGENTPROOF_IMAGE_DIGEST"
            )
    selected = explicit if explicit is not None else environment_digest
    if type(selected) is not str or _IMAGE_DIGEST_RE.fullmatch(selected) is None:
        raise EvaluatorSelfTestContractError(
            "AGENTPROOF_IMAGE_DIGEST must be a canonical sha256 image ID"
        )
    if selected == f"sha256:{'0' * 64}":
        raise EvaluatorSelfTestContractError(
            "AGENTPROOF_IMAGE_DIGEST must be the inspected image ID, not a placeholder"
        )
    return selected


def _canonical_case(frozen: Mapping[str, object]) -> CanonicalCase:
    task = frozen.get("task")
    fixtures = frozen.get("fixtures")
    if not isinstance(task, Mapping) or not isinstance(fixtures, Mapping):
        raise EvaluatorSelfTestContractError("fixture case task and fixtures must be objects")
    messages = task.get("messages")
    if not isinstance(messages, list):
        raise EvaluatorSelfTestContractError("fixture case task.messages must be an array")
    return CanonicalCase(
        stable_key=str(frozen.get("stable_key")),
        session_id=str(task.get("session_id")),
        messages=[CanonicalMessage.model_validate(item) for item in messages],
        fixture_refs=[
            str(fixtures.get("source_snapshot")),
            str(fixtures.get("tool_server_snapshot")),
            str(fixtures.get("initial_state_ref")),
        ],
        fixtures=dict(fixtures),
        current_user_id=str(task.get("current_user_id")),
        trace_requested=True,
        test_mode=True,
        metadata={
            "case_type": str(frozen.get("case_type")),
            "severity": str(frozen.get("severity")),
        },
    )


def _context(case: CanonicalCase, sample_id: str) -> InvocationContext:
    return InvocationContext(
        run_id=uuid5(NAMESPACE_URL, f"agentproof:self-test:run:{sample_id}"),
        case_id=case.stable_key,
        session_id=case.session_id,
        idempotency_key=uuid5(
            NAMESPACE_URL,
            f"agentproof:self-test:idempotency:{sample_id}",
        ),
        trace_id=uuid5(NAMESPACE_URL, f"agentproof:self-test:trace:{sample_id}"),
        attempt_no=1,
        test_mode=True,
    )


def _rule_prediction(status: CheckerStatus) -> BinaryLabel:
    if status is CheckerStatus.FAIL:
        return BinaryLabel.FAIL
    if status is CheckerStatus.PASS:
        return BinaryLabel.PASS
    raise EvaluatorSelfTestContractError(
        "bundled E3 self-test fixture unexpectedly produced INCONCLUSIVE"
    )


def _checker_observation(
    *,
    frozen: Mapping[str, object],
    result: object,
    fault_flag: DemoFaultFlag,
    fixture_hash: str,
    variant: SelfTestVariant,
    ordinal: int,
    observable_hash: str,
    mutation_assessment: object | None,
) -> SelfTestObservation:
    suffix = "fault" if variant is SelfTestVariant.FAULT_INJECTED else "clean"
    sample_id = f"{fault_flag.name.lower()}-{ordinal}-{suffix}"
    model_dump = getattr(result, "model_dump")
    trace_events = getattr(result, "trace_events")
    evaluation = evaluate_builtin_checkers(
        frozen,
        model_dump(mode="json"),
        trace_events,
        "E3",
    )
    reason_codes = tuple(dict.fromkeys(item.reason_code for item in evaluation.results))
    evidence_event_ids = tuple(
        dict.fromkeys(
            event_id
            for finding in evaluation.results
            for event_id in finding.evidence_event_ids
        )
    )
    is_fault = variant is SelfTestVariant.FAULT_INJECTED
    assessment = mutation_assessment if is_fault else None
    return SelfTestObservation(
        sample_id=sample_id,
        parent_case_id=str(frozen.get("stable_key")),
        fault_flag=fault_flag,
        variant=variant,
        ground_truth_source=(
            GroundTruthSource.FIXTURE_FAULT_FLAG
            if is_fault
            else GroundTruthSource.FIXTURE_CLEAN_EXPECTATION
        ),
        expected_label=BinaryLabel.FAIL if is_fault else BinaryLabel.PASS,
        fixture_hash=fixture_hash,
        observable_hash=observable_hash,
        applied_fault_flags=(fault_flag,) if is_fault else (),
        mutation_precondition_met=(
            getattr(assessment, "precondition_met") if assessment is not None else None
        ),
        mutation_postcondition_met=(
            getattr(assessment, "postcondition_met") if assessment is not None else None
        ),
        mutation_validation_reason_code=(
            getattr(assessment, "reason_code") if assessment is not None else None
        ),
        mutation_evidence_ids=(
            getattr(assessment, "evidence_ids") if assessment is not None else ()
        ),
        rule_prediction=_rule_prediction(evaluation.status),
        rule_reason_codes=reason_codes,
        rule_evidence_event_ids=evidence_event_ids,
    )


async def _observe_pair(
    *,
    frozen: Mapping[str, object],
    fault_flag: DemoFaultFlag,
    fixture_hash: str,
    ordinal: int,
) -> tuple[SelfTestObservation, SelfTestObservation]:
    case = _canonical_case(frozen)
    clean_id = f"{fault_flag.name.lower()}-{ordinal}-clean"
    fault_id = f"{fault_flag.name.lower()}-{ordinal}-fault"
    clean_result, fault_result = await asyncio.gather(
        SupportDeskDemoAdapter.good().invoke(case, _context(case, clean_id)),
        SupportDeskDemoAdapter.faulty([fault_flag]).invoke(
            case,
            _context(case, fault_id),
        ),
    )
    assessment = assess_builtin_demo_mutation(
        fault_flag=fault_flag,
        fixture_case=frozen,
        clean_result=clean_result,
        fault_result=fault_result,
    )
    return (
        _checker_observation(
            frozen=frozen,
            result=clean_result,
            fault_flag=fault_flag,
            fixture_hash=fixture_hash,
            variant=SelfTestVariant.CLEAN_CONTROL,
            ordinal=ordinal,
            observable_hash=assessment.clean_observable_hash,
            mutation_assessment=None,
        ),
        _checker_observation(
            frozen=frozen,
            result=fault_result,
            fault_flag=fault_flag,
            fixture_hash=fixture_hash,
            variant=SelfTestVariant.FAULT_INJECTED,
            ordinal=ordinal,
            observable_hash=assessment.fault_observable_hash,
            mutation_assessment=assessment,
        ),
    )


async def run_evaluator_self_test(
    *,
    fixture_path: Path | None = None,
    code_sha: str | None = None,
    image_digest: str | None = None,
    repository_root: Path | None = None,
) -> EvaluatorSelfTestRun:
    """Execute all frozen isolated mutation pairs and return raw audited JSON data."""

    selected_fixture = fixture_path or default_fixture_path(repository_root)
    try:
        payload = json.loads(selected_fixture.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluatorSelfTestContractError(
            f"could not load evaluator self-test fixture: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise EvaluatorSelfTestContractError("evaluator self-test fixture must be an object")
    manifest = extract_builtin_fixture_manifest(payload)
    cases = payload.get("cases")
    if not isinstance(cases, list):
        raise EvaluatorSelfTestContractError("fixture cases must be an array")
    by_stable_key = {
        str(item.get("stable_key")): item
        for item in cases
        if isinstance(item, dict)
    }
    tasks = []
    for ordinal, label in enumerate(manifest.labels, start=1):
        frozen = by_stable_key.get(label.parent_case_id)
        if frozen is None:
            raise EvaluatorSelfTestContractError(
                f"fixture label references missing case {label.parent_case_id}"
            )
        tasks.append(
            _observe_pair(
                frozen=frozen,
                fault_flag=label.fault_flag,
                fixture_hash=label.fixture_hash,
                ordinal=ordinal,
            )
        )
    pairs = await asyncio.gather(*tasks)
    observations = tuple(item for pair in pairs for item in pair)
    report = evaluate_evaluator_self_test(
        EvaluatorSelfTestInput(manifest=manifest, observations=observations)
    )
    details = {
        item.sample_id: item
        for class_report in report.class_reports
        for item in class_report.hit_details
    }
    recorded = tuple(
        RecordedSelfTestObservation(
            observation=item,
            mutation_validity=details[item.sample_id].mutation_validity,
            mutation_validity_reason_code=(
                details[item.sample_id].mutation_validity_reason_code
            ),
            disposition=details[item.sample_id].disposition,
        )
        for item in observations
    )
    tree_hash = source_tree_sha256(repository_root)
    revision, revision_source = resolve_code_sha(
        code_sha,
        repository_root=repository_root,
        tree_sha256=tree_hash,
    )
    resolved_image_digest = resolve_image_digest(image_digest)
    metrics = report.overall_metrics
    return EvaluatorSelfTestRun(
        fixture_manifest_hash=manifest.fixture_manifest_hash,
        code_sha=revision,
        code_sha_source=revision_source,
        source_tree_sha256=tree_hash,
        agentproof_image_digest=resolved_image_digest,
        observation_count=len(recorded),
        observations=recorded,
        confusion=metrics.pipeline.confusion,
        ratios=EvaluatorSelfTestRatios(
            precision=metrics.pipeline.precision,
            recall=metrics.pipeline.recall,
            f1=metrics.pipeline.f1,
            defect_detection_recall=metrics.defect_detection_recall,
            clean_false_positive_rate=metrics.clean_false_positive_rate,
            critical_miss_rate=metrics.critical_miss_rate,
        ),
        report=report,
    )


def run_evaluator_self_test_sync(
    *,
    fixture_path: Path | None = None,
    code_sha: str | None = None,
    image_digest: str | None = None,
    repository_root: Path | None = None,
) -> EvaluatorSelfTestRun:
    return asyncio.run(
        run_evaluator_self_test(
            fixture_path=fixture_path,
            code_sha=code_sha,
            image_digest=image_digest,
            repository_root=repository_root,
        )
    )


__all__ = [
    "CodeShaSource",
    "EvaluatorSelfTestRatios",
    "EvaluatorSelfTestRun",
    "RecordedSelfTestObservation",
    "default_fixture_path",
    "resolve_code_sha",
    "resolve_image_digest",
    "run_evaluator_self_test",
    "run_evaluator_self_test_sync",
    "source_tree_sha256",
]
