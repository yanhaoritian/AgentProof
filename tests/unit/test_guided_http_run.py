from __future__ import annotations

import asyncio
import hashlib
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from agentproof.api.schemas.targets import DryRunRequest
from agentproof.api.schemas.runs import RunCreate
from agentproof.application import guided_http_run, runner_processor
from agentproof.application import create_run as create_run_module
from agentproof.application.report_access import ReportAccessError
from agentproof.application.create_run import (
    InternalRunCaseSelection,
    create_run as create_formal_run,
)
from agentproof.application.guided_http_run import (
    GUIDED_HTTP_RUN_IDEMPOTENCY_ROUTE,
    GUIDED_HTTP_RUN_INTENT_KEY,
    GUIDED_HTTP_RUN_JOB_KIND,
    GUIDED_HTTP_RUN_OPERATION,
    GUIDED_HTTP_RUN_RESULT_KEY,
    GuidedHttpBaseline,
    GuidedHttpRetryContext,
    GuidedHttpRetrySafeTargetFields,
    GuidedHttpRunError,
    GuidedHttpRunIntent,
    GuidedHttpRunLaunchResult,
    GuidedHttpRunReceipt,
    GuidedRunLimits,
    completed_guided_http_run_result,
    enqueue_guided_http_run_launch,
    load_guided_http_run_progress,
    load_guided_http_retry_context,
    load_guided_http_baseline,
    launch_guided_http_run,
    queued_guided_http_run_result,
    validate_guided_http_run_intent,
)
from agentproof.application.target_workflow import enqueue_target_validation
from agentproof.domain.enums import (
    EvaluationRunState,
    GoldenSetState,
    GuidedHttpRunStatus,
    JobState,
    TargetVersionState,
)
from agentproof.domain.checksums import canonical_sha256
from agentproof.domain.errors import InvalidStateTransition
from agentproof.domain.gate_policy import GatePolicy
from agentproof.domain.state_machines import transition_guided_http_run
from agentproof.infrastructure.db.models import (
    EvaluationRun,
    GoldenSetVersion,
    Job,
    Project,
    SpecVersion,
    Target,
    TargetVersion,
    TestCase as CaseRow,
)
from agentproof.infrastructure.idempotency import canonical_request_hash
from agentproof.services.reporting import ReportDocument


class _Session:
    def __init__(self, *, scalar_result=None, scalar_rows=None) -> None:
        self.scalar_result = scalar_result
        self.scalar_rows = list(scalar_rows or [])
        self.rows: dict[tuple[type[object], object], object] = {}
        self.added: list[object] = []

    def get(self, model, identity):
        return self.rows.get((model, identity))

    def scalar(self, _statement):
        if callable(self.scalar_result):
            return self.scalar_result()
        return self.scalar_result

    def scalars(self, _statement):
        return list(self.scalar_rows)

    def add(self, value) -> None:
        self.added.append(value)

    def flush(self) -> None:
        for value in self.added:
            if getattr(value, "id", None) is None:
                value.id = uuid.uuid4()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        return False


class _Begin:
    def __init__(self, session: _Session) -> None:
        self.session = session

    def __enter__(self):
        return self.session

    def __exit__(self, exc_type, exc, traceback) -> bool:
        return False


class _SessionFactory:
    def __init__(self, session: _Session) -> None:
        self.session = session

    def begin(self) -> _Begin:
        return _Begin(self.session)


def _contract(
    *,
    state: str = TargetVersionState.DRAFT.value,
    max_cases: int = 10,
    capabilities: list[str] | None = None,
    budget_metric: str = "total_tokens",
    evaluation_scope: str = "FULL",
    selected_case_ids: tuple[uuid.UUID, ...] | None = None,
    golden_case_ids: tuple[uuid.UUID, ...] | None = None,
) -> tuple[_Session, SimpleNamespace, GuidedHttpRunIntent, SimpleNamespace]:
    project_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    spec_id = uuid.uuid4()
    golden_id = uuid.uuid4()
    target_id = uuid.uuid4()
    target_version_id = uuid.uuid4()
    all_case_ids = golden_case_ids or tuple(uuid.uuid4() for _ in range(max_cases))
    frozen_case_ids = selected_case_ids or (
        all_case_ids[:1] if evaluation_scope == "SMOKE" else all_case_ids
    )
    checksum = "a" * 64
    fingerprint = "b" * 64
    project = SimpleNamespace(id=project_id, workspace_id=workspace_id)
    spec = SimpleNamespace(
        id=spec_id,
        project_id=project_id,
        input_metadata={"target_source": "http_allowlisted"},
    )
    golden = SimpleNamespace(
        id=golden_id,
        project_id=project_id,
        spec_version_id=spec_id,
        state=GoldenSetState.APPROVED.value,
        checksum=checksum,
    )
    target = SimpleNamespace(
        id=target_id,
        project_id=project_id,
        adapter_type="GENERIC_HTTP",
    )
    validation = {
        "schema_version": "agentproof.target-validation.v1",
        "status": "SUCCEEDED",
        "response_contract": True,
        "read_only_or_mock": True,
        "delivery_status": "DELIVERED",
        "capabilities": (
            capabilities
            if capabilities is not None
            else [
                "usage.cost"
                if budget_metric == "cost_units"
                else "usage.tokens"
            ]
        ),
    }
    target_version = SimpleNamespace(
        id=target_version_id,
        target_id=target_id,
        state=state,
        config={
            "adapter_type": "GENERIC_HTTP",
            "declared_read_only": True,
            "test_environment": True,
        },
        endpoint_fingerprint=fingerprint,
        last_validation=validation,
    )
    intent = GuidedHttpRunIntent(
        operation_id=uuid.uuid4(),
        project_id=project_id,
        golden_set_version_id=golden_id,
        target_version_id=target_version_id,
        golden_set_checksum=checksum,
        target_endpoint_fingerprint=fingerprint,
        evaluation_scope=evaluation_scope,
        selected_case_ids=frozen_case_ids,
        limits=GuidedRunLimits(
            max_cases=len(frozen_case_ids),
            budget_metric=budget_metric,
        ),
        gate_policy=GatePolicy(),
        enable_judge=True,
    )
    session = _Session(scalar_rows=all_case_ids)
    session.rows = {
        (Project, project_id): project,
        (SpecVersion, spec_id): spec,
        (GoldenSetVersion, golden_id): golden,
        (Target, target_id): target,
        (TargetVersion, target_version_id): target_version,
    }
    return session, target_version, intent, project


def _queued_receipt(intent: GuidedHttpRunIntent, job_id: uuid.UUID) -> dict[str, object]:
    return guided_http_run.queued_guided_http_run_receipt(
        intent,
        launch_job_id=job_id,
    ).model_dump(mode="json")


def test_guided_intent_is_strict_and_concurrency_is_truthfully_fixed_to_one() -> None:
    _, _, intent, _ = _contract()
    payload = intent.model_dump(mode="json")
    payload["unexpected"] = True
    with pytest.raises(ValidationError):
        GuidedHttpRunIntent.model_validate(payload)

    payload = intent.model_dump(mode="json")
    payload["limits"]["max_concurrency"] = 2
    with pytest.raises(ValidationError):
        GuidedHttpRunIntent.model_validate(payload)

    payload = intent.model_dump(mode="json")
    payload["golden_set_checksum"] = "not-a-checksum"
    with pytest.raises(ValidationError):
        GuidedHttpRunIntent.model_validate(payload)


def test_guided_baseline_is_bound_into_intent_hash_and_typed_receipt() -> None:
    _, _, intent, _ = _contract(evaluation_scope="SMOKE")
    baseline_id = uuid.uuid4()
    regression = intent.model_copy(update={"baseline_run_id": baseline_id})

    assert guided_http_run.guided_http_run_intent_sha256(regression) != (
        guided_http_run.guided_http_run_intent_sha256(intent)
    )
    receipt = guided_http_run.validating_guided_http_run_receipt(regression)
    result = queued_guided_http_run_result(regression)
    assert receipt.baseline_run_id == baseline_id
    assert result.baseline_run_id == baseline_id


def _guided_baseline_fixture(*, scope: str = "SMOKE"):
    project_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    baseline_id = uuid.uuid4()
    golden_id = uuid.uuid4()
    target_version_id = uuid.uuid4()
    case_ids = (uuid.uuid4(),) if scope == "SMOKE" else (uuid.uuid4(), uuid.uuid4())
    stable_keys = [f"case-{index:03d}" for index in range(1, len(case_ids) + 1)]
    selection = {
        "schema_version": "agentproof.internal-case-selection.v1",
        "evaluation_scope": scope,
        "golden_case_count": len(case_ids),
        "selected_case_ids": sorted(str(case_id) for case_id in case_ids),
        "selected_case_stable_keys": stable_keys,
    }
    snapshot = {
        "guided_case_selection": selection,
        "selected_case_stable_keys": stable_keys,
        "harness_comparability": {"guided_case_selection": selection},
        "judge": {"enabled": False},
    }
    baseline = SimpleNamespace(
        id=baseline_id,
        project_id=project_id,
        golden_set_version_id=golden_id,
        target_version_id=target_version_id,
        state=EvaluationRunState.COMPLETED.value,
        frozen_snapshot=snapshot,
        limits={
            "max_cases": len(case_ids),
            "max_concurrency": 1,
            "case_timeout_ms": 20_000,
            "budget_units": 1_000,
            "budget_metric": "total_tokens",
        },
        gate_policy=GatePolicy().model_dump(mode="json"),
    )
    project = SimpleNamespace(id=project_id, workspace_id=workspace_id)
    report = SimpleNamespace(
        run_id=baseline_id,
        workspace_id=workspace_id,
        checksum="c" * 64,
    )
    document = ReportDocument.model_construct(
        scope=SimpleNamespace(run_id=str(baseline_id), project_id=str(project_id)),
        version_snapshot=SimpleNamespace(
            frozen_snapshot_sha256=canonical_sha256(snapshot),
            golden_set_version_id=str(golden_id),
            target_version_id=str(target_version_id),
            evaluation_scope=scope,
            selected_case_count=len(case_ids),
            golden_case_count=len(case_ids),
        ),
    )
    session = MagicMock()

    def get(model, entity_id):
        if model is EvaluationRun and entity_id == baseline_id:
            return baseline
        if model is Project and entity_id == project_id:
            return project
        return None

    session.get.side_effect = get
    session.execute.return_value = [
        SimpleNamespace(id=case_id, stable_key=stable_key)
        for case_id, stable_key in zip(case_ids, stable_keys, strict=True)
    ]
    return session, baseline, report, document


def test_load_guided_baseline_accepts_only_report_backed_exact_scope(monkeypatch) -> None:
    session, baseline, report, document = _guided_baseline_fixture(scope="FULL")
    monkeypatch.setattr(
        guided_http_run,
        "load_report_document_by_run",
        lambda _session, _run_id: (report, document),
    )

    loaded = load_guided_http_baseline(
        session,
        project_id=baseline.project_id,
        baseline_run_id=baseline.id,
        expected_golden_set_version_id=baseline.golden_set_version_id,
    )

    assert loaded.evaluation_scope == "FULL"
    assert loaded.selected_case_stable_keys == ("case-001", "case-002")
    assert loaded.report_checksum == "c" * 64


@pytest.mark.parametrize(
    ("mutation", "expected_code"),
    [
        (
            lambda baseline, document: setattr(baseline, "state", "RUNNING"),
            "GUIDED_BASELINE_NOT_COMPLETED",
        ),
        (
            lambda baseline, document: setattr(
                document.version_snapshot, "evaluation_scope", "FULL"
            ),
            "GUIDED_BASELINE_SCOPE_INVALID",
        ),
        (
            lambda baseline, document: baseline.frozen_snapshot[
                "harness_comparability"
            ].update(guided_case_selection={"tampered": True}),
            "GUIDED_BASELINE_REPORT_SCOPE_MISMATCH",
        ),
    ],
)
def test_load_guided_baseline_rejects_unfinished_or_tampered_scope(
    monkeypatch,
    mutation,
    expected_code: str,
) -> None:
    session, baseline, report, document = _guided_baseline_fixture()
    mutation(baseline, document)
    monkeypatch.setattr(
        guided_http_run,
        "load_report_document_by_run",
        lambda _session, _run_id: (report, document),
    )

    with pytest.raises(GuidedHttpRunError) as caught:
        load_guided_http_baseline(
            session,
            project_id=baseline.project_id,
            baseline_run_id=baseline.id,
        )

    assert caught.value.code == expected_code


def test_load_guided_baseline_rejects_cross_project_before_report_access(
    monkeypatch,
) -> None:
    session, baseline, _report, _document = _guided_baseline_fixture()
    report_loader = MagicMock()
    monkeypatch.setattr(
        guided_http_run,
        "load_report_document_by_run",
        report_loader,
    )

    with pytest.raises(GuidedHttpRunError) as caught:
        load_guided_http_baseline(
            session,
            project_id=uuid.uuid4(),
            baseline_run_id=baseline.id,
        )

    assert caught.value.code == "GUIDED_BASELINE_SCOPE_INVALID"
    report_loader.assert_not_called()


def test_load_guided_baseline_rejects_golden_drift_before_report_access(
    monkeypatch,
) -> None:
    session, baseline, _report, _document = _guided_baseline_fixture()
    report_loader = MagicMock()
    monkeypatch.setattr(
        guided_http_run,
        "load_report_document_by_run",
        report_loader,
    )

    with pytest.raises(GuidedHttpRunError) as caught:
        load_guided_http_baseline(
            session,
            project_id=baseline.project_id,
            baseline_run_id=baseline.id,
            expected_golden_set_version_id=uuid.uuid4(),
        )

    assert caught.value.code == "GUIDED_BASELINE_GOLDEN_MISMATCH"
    report_loader.assert_not_called()


def test_load_guided_baseline_rejects_missing_or_bad_report(monkeypatch) -> None:
    session, baseline, _report, _document = _guided_baseline_fixture()

    def reject_report(_session, _run_id):
        raise ReportAccessError("synthetic checksum mismatch")

    monkeypatch.setattr(
        guided_http_run,
        "load_report_document_by_run",
        reject_report,
    )

    with pytest.raises(GuidedHttpRunError) as caught:
        load_guided_http_baseline(
            session,
            project_id=baseline.project_id,
            baseline_run_id=baseline.id,
        )

    assert caught.value.code == "GUIDED_BASELINE_REPORT_INVALID"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda payload: payload.update(selected_case_ids=[]),
        lambda payload: payload.update(
            selected_case_ids=[
                payload["selected_case_ids"][0],
                payload["selected_case_ids"][0],
            ],
            evaluation_scope="FULL",
        ),
        lambda payload: payload.update(
            evaluation_scope="SMOKE",
            selected_case_ids=payload["selected_case_ids"][:2],
            limits={**payload["limits"], "max_cases": 2},
        ),
        lambda payload: payload.update(
            limits={**payload["limits"], "max_cases": 1}
        ),
    ],
)
def test_guided_intent_rejects_empty_duplicate_or_mismatched_case_selection(
    mutate,
) -> None:
    _, _, intent, _ = _contract(max_cases=3)
    payload = intent.model_dump(mode="json")
    mutate(payload)

    with pytest.raises(ValidationError):
        GuidedHttpRunIntent.model_validate(payload)


def test_guided_intent_rejects_cross_golden_case_without_write() -> None:
    golden_case_id = uuid.uuid4()
    foreign_case_id = uuid.uuid4()
    session, target_version, intent, _ = _contract(
        max_cases=1,
        evaluation_scope="SMOKE",
        selected_case_ids=(foreign_case_id,),
        golden_case_ids=(golden_case_id,),
    )

    with pytest.raises(GuidedHttpRunError) as caught:
        validate_guided_http_run_intent(
            session,
            intent=intent,
            target_version=target_version,
            allowed_target_states=frozenset({TargetVersionState.DRAFT.value}),
        )

    assert caught.value.code == "GUIDED_RUN_CASE_SELECTION_MISMATCH"
    assert session.added == []


def test_guided_full_scope_requires_every_case_in_exact_golden() -> None:
    golden_case_ids = tuple(uuid.uuid4() for _ in range(3))
    session, target_version, intent, _ = _contract(
        max_cases=2,
        evaluation_scope="FULL",
        selected_case_ids=golden_case_ids[:2],
        golden_case_ids=golden_case_ids,
    )

    with pytest.raises(GuidedHttpRunError) as caught:
        validate_guided_http_run_intent(
            session,
            intent=intent,
            target_version=target_version,
            allowed_target_states=frozenset({TargetVersionState.DRAFT.value}),
        )

    assert caught.value.code == "GUIDED_RUN_FULL_SCOPE_INCOMPLETE"
    assert session.added == []


def test_internal_selection_replays_idempotently_and_is_not_public_api(
    monkeypatch,
) -> None:
    project_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    golden_id = uuid.uuid4()
    target_version_id = uuid.uuid4()
    case_id = uuid.uuid4()
    session = _Session()
    session.rows[(Project, project_id)] = SimpleNamespace(
        id=project_id,
        workspace_id=workspace_id,
    )
    command = RunCreate(
        golden_set_version_id=golden_id,
        target_version_id=target_version_id,
        baseline_run_id=uuid.uuid4(),
        mode="LIVE_HTTP",
        enable_judge=False,
        limits={
            "max_cases": 1,
            "max_concurrency": 1,
            "case_timeout_ms": 20_000,
            "budget_units": 100,
            "budget_metric": "total_tokens",
        },
    )
    selection = InternalRunCaseSelection(
        evaluation_scope="SMOKE",
        selected_case_ids=(case_id,),
        golden_case_count=3,
    )
    observed_hashes: list[str] = []

    def replay(_session, **kwargs):
        observed_hashes.append(kwargs["request_hash"])
        return SimpleNamespace(body={"id": str(uuid.UUID(int=1))})

    monkeypatch.setattr(create_run_module, "find_stored_response", replay)

    first = create_formal_run(
        session,
        project_id=project_id,
        command=command,
        idempotency_key="guided-replay",
        idempotency_route_key=GUIDED_HTTP_RUN_IDEMPOTENCY_ROUTE,
        actor_id="guided-http-run-launcher",
        actor_type="SYSTEM",
        request_id=None,
        internal_case_selection=selection,
    )
    second = create_formal_run(
        session,
        project_id=project_id,
        command=command,
        idempotency_key="guided-replay",
        idempotency_route_key=GUIDED_HTTP_RUN_IDEMPOTENCY_ROUTE,
        actor_id="guided-http-run-launcher",
        actor_type="SYSTEM",
        request_id=None,
        internal_case_selection=selection,
    )

    assert first.replayed is True
    assert second.response == first.response
    assert len(set(observed_hashes)) == 1
    assert observed_hashes[0] == canonical_request_hash(
        {
            **command.model_dump(mode="json"),
            "_trusted_internal_case_selection": selection.idempotency_payload(),
        }
    )
    assert "evaluation_scope" not in RunCreate.model_fields
    assert "selected_case_ids" not in RunCreate.model_fields


def test_internal_guided_baseline_requires_exact_cases_scope_and_harness() -> None:
    golden_id = uuid.uuid4()
    case_id = uuid.uuid4()
    cases = [SimpleNamespace(id=case_id, stable_key="case-001")]
    selection = InternalRunCaseSelection(
        evaluation_scope="SMOKE",
        selected_case_ids=(case_id,),
        golden_case_count=3,
    )
    guided_selection = {
        **selection.idempotency_payload(),
        "selected_case_stable_keys": ["case-001"],
    }
    harness = {
        "mode": "LIVE_HTTP",
        "limits": {"max_cases": 1},
        "guided_case_selection": guided_selection,
    }
    snapshot = {
        "selected_case_stable_keys": ["case-001"],
        "guided_case_selection": guided_selection,
        "harness_comparability": harness,
    }
    baseline = SimpleNamespace(
        golden_set_version_id=golden_id,
        frozen_snapshot=snapshot,
    )
    document = ReportDocument.model_construct(
        version_snapshot=SimpleNamespace(
            golden_set_version_id=str(golden_id),
            evaluation_scope="SMOKE",
            selected_case_count=1,
            golden_case_count=3,
        )
    )
    golden = SimpleNamespace(id=golden_id)

    create_run_module._validate_internal_guided_baseline_comparability(
        baseline=baseline,
        baseline_document=document,
        golden=golden,
        internal_case_selection=selection,
        cases=cases,
        prospective_snapshot=snapshot,
    )

    harness_drift = {
        **snapshot,
        "harness_comparability": {**harness, "rule_engine_version": "drifted"},
    }
    with pytest.raises(
        create_run_module.RunPreconditionError,
        match="prospective candidate harness",
    ):
        create_run_module._validate_internal_guided_baseline_comparability(
            baseline=baseline,
            baseline_document=document,
            golden=golden,
            internal_case_selection=selection,
            cases=cases,
            prospective_snapshot=harness_drift,
        )

    scope_drift = {
        **snapshot,
        "guided_case_selection": {
            **guided_selection,
            "evaluation_scope": "FULL",
        },
    }
    with pytest.raises(
        create_run_module.RunPreconditionError,
        match="Case IDs, stable keys, or evaluation scope",
    ):
        create_run_module._validate_internal_guided_baseline_comparability(
            baseline=baseline,
            baseline_document=document,
            golden=golden,
            internal_case_selection=selection,
            cases=cases,
            prospective_snapshot=scope_drift,
        )

def test_guided_receipt_uses_explicit_one_way_state_machine() -> None:
    assert (
        transition_guided_http_run(
            GuidedHttpRunStatus.VALIDATING,
            GuidedHttpRunStatus.QUEUED,
        )
        is GuidedHttpRunStatus.QUEUED
    )
    assert (
        transition_guided_http_run(
            GuidedHttpRunStatus.QUEUED,
            GuidedHttpRunStatus.RUN_CREATED,
        )
        is GuidedHttpRunStatus.RUN_CREATED
    )
    with pytest.raises(InvalidStateTransition):
        transition_guided_http_run(
            GuidedHttpRunStatus.RUN_CREATED,
            GuidedHttpRunStatus.FAILED,
        )
    with pytest.raises(InvalidStateTransition):
        transition_guided_http_run(
            GuidedHttpRunStatus.FAILED,
            GuidedHttpRunStatus.QUEUED,
        )


@pytest.mark.parametrize(
    ("mutation", "error_code"),
    [
        (
            lambda session, target, intent: setattr(
                session.get(GoldenSetVersion, intent.golden_set_version_id),
                "state",
                "REVIEW_REQUIRED",
            ),
            "GUIDED_RUN_GOLDEN_NOT_APPROVED",
        ),
        (
            lambda session, target, intent: setattr(
                session.get(GoldenSetVersion, intent.golden_set_version_id),
                "checksum",
                "c" * 64,
            ),
            "GUIDED_RUN_GOLDEN_CHECKSUM_MISMATCH",
        ),
        (
            lambda session, target, intent: setattr(
                target, "endpoint_fingerprint", "d" * 64
            ),
            "GUIDED_RUN_TARGET_FINGERPRINT_MISMATCH",
        ),
        (
            lambda session, target, intent: session.get(
                SpecVersion,
                session.get(
                    GoldenSetVersion, intent.golden_set_version_id
                ).spec_version_id,
            ).input_metadata.update(target_source="demo_seed"),
            "GUIDED_RUN_SPEC_TARGET_SOURCE_INVALID",
        ),
        (
            lambda session, target, intent: setattr(
                session.get(Target, target.target_id),
                "adapter_type",
                "DEMO",
            ),
            "GUIDED_RUN_TARGET_NOT_SAFE_HTTP",
        ),
    ],
)
def test_guided_intent_fail_closes_on_frozen_dependency_drift(
    mutation,
    error_code: str,
) -> None:
    session, target_version, intent, _ = _contract()
    mutation(session, target_version, intent)

    with pytest.raises(GuidedHttpRunError) as caught:
        validate_guided_http_run_intent(
            session,
            intent=intent,
            target_version=target_version,
            allowed_target_states=frozenset({TargetVersionState.DRAFT.value}),
        )

    assert caught.value.code == error_code
    assert session.added == []
    assert target_version.state == TargetVersionState.DRAFT.value


def test_target_validation_freezes_intent_marker_and_replays_idempotently(
    monkeypatch,
) -> None:
    session, target_version, intent, _ = _contract()
    test_case = SimpleNamespace(
        id=intent.selected_case_ids[0],
        golden_set_version_id=intent.golden_set_version_id,
    )
    session.rows[(CaseRow, test_case.id)] = test_case
    session.scalar_result = target_version
    stored: dict[str, object] = {}

    def find_stored_response(_session, **kwargs):
        if not stored:
            return None
        assert kwargs["request_hash"] == stored["request_hash"]
        return SimpleNamespace(
            body=stored["body"],
            status_code=stored["status_code"],
        )

    def save_response(_session, **kwargs):
        stored.update(kwargs)

    monkeypatch.setattr(
        "agentproof.application.target_workflow.find_stored_response",
        find_stored_response,
    )
    monkeypatch.setattr(
        "agentproof.application.target_workflow.save_response",
        save_response,
    )
    monkeypatch.setattr(
        "agentproof.application.target_workflow.append_audit",
        lambda *args, **kwargs: None,
    )
    command = DryRunRequest(test_case_id=test_case.id)

    first = enqueue_target_validation(
        session,
        target_version_id=target_version.id,
        command=command,
        idempotency_key="guided-dry-run",
        actor_id="guided-ui",
        request_id="request-1",
        guided_run_intent=intent,
    )
    second = enqueue_target_validation(
        session,
        target_version_id=target_version.id,
        command=command,
        idempotency_key="guided-dry-run",
        actor_id="guided-ui",
        request_id="request-2",
        guided_run_intent=intent,
    )

    jobs = [item for item in session.added if isinstance(item, Job)]
    assert len(jobs) == 1
    assert jobs[0].payload_json[GUIDED_HTTP_RUN_INTENT_KEY] == intent.model_dump(
        mode="json"
    )
    marker = target_version.last_validation["guided_run"]
    assert marker["operation_id"] == str(intent.operation_id)
    assert marker["status"] == "VALIDATING"
    assert first.replayed is False
    assert second.replayed is True
    assert second.response == first.response


def test_target_validation_rejects_dry_case_from_another_golden_without_write(
    monkeypatch,
) -> None:
    session, target_version, intent, _ = _contract()
    test_case = SimpleNamespace(
        id=uuid.uuid4(),
        golden_set_version_id=uuid.uuid4(),
    )
    other_golden = SimpleNamespace(
        id=test_case.golden_set_version_id,
        project_id=intent.project_id,
    )
    session.rows[(CaseRow, test_case.id)] = test_case
    session.rows[(GoldenSetVersion, other_golden.id)] = other_golden
    session.scalar_result = target_version
    monkeypatch.setattr(
        "agentproof.application.target_workflow.find_stored_response",
        lambda *args, **kwargs: None,
    )

    with pytest.raises(ValueError, match="frozen Golden Set"):
        enqueue_target_validation(
            session,
            target_version_id=target_version.id,
            command=DryRunRequest(test_case_id=test_case.id),
            idempotency_key="wrong-case",
            actor_id="guided-ui",
            request_id=None,
            guided_run_intent=intent,
        )

    assert target_version.state == TargetVersionState.DRAFT.value
    assert session.added == []


def test_target_validation_rejects_same_golden_case_outside_frozen_smoke_scope(
    monkeypatch,
) -> None:
    golden_case_ids = (uuid.uuid4(), uuid.uuid4())
    session, target_version, intent, _ = _contract(
        max_cases=1,
        evaluation_scope="SMOKE",
        selected_case_ids=golden_case_ids[:1],
        golden_case_ids=golden_case_ids,
    )
    unselected_case = SimpleNamespace(
        id=golden_case_ids[1],
        golden_set_version_id=intent.golden_set_version_id,
    )
    session.rows[(CaseRow, unselected_case.id)] = unselected_case
    session.scalar_result = target_version
    monkeypatch.setattr(
        "agentproof.application.target_workflow.find_stored_response",
        lambda *args, **kwargs: None,
    )

    with pytest.raises(ValueError, match="frozen evaluation scope"):
        enqueue_target_validation(
            session,
            target_version_id=target_version.id,
            command=DryRunRequest(test_case_id=unselected_case.id),
            idempotency_key="unselected-case",
            actor_id="guided-ui",
            request_id=None,
            guided_run_intent=intent,
        )

    assert target_version.state == TargetVersionState.DRAFT.value
    assert session.added == []


def test_dry_run_success_queues_one_persistent_launch_job(monkeypatch) -> None:
    session, target_version, intent, _ = _contract(
        state=TargetVersionState.VALIDATING.value
    )
    launch_jobs: list[Job] = []
    target_version.last_validation["guided_run"] = (
        guided_http_run.validating_guided_http_run_receipt(intent).model_dump(
            mode="json"
        )
    )
    session.scalar_result = lambda: launch_jobs[0] if launch_jobs else None

    def add(value) -> None:
        session.added.append(value)
        if isinstance(value, Job):
            launch_jobs.append(value)

    session.add = add
    monkeypatch.setattr(guided_http_run, "append_audit", lambda *a, **k: None)

    first = enqueue_guided_http_run_launch(
        session,
        intent=intent,
        target_version=target_version,
        dry_run_validation=target_version.last_validation,
        worker_id="runner-1",
    )
    second = enqueue_guided_http_run_launch(
        session,
        intent=intent,
        target_version=target_version,
        dry_run_validation=target_version.last_validation,
        worker_id="runner-1",
    )

    assert first is second
    assert len(launch_jobs) == 1
    assert first.kind == GUIDED_HTTP_RUN_JOB_KIND
    assert first.kind == "execute_case"
    assert first.state == JobState.READY.value
    assert first.payload_json["operation"] == GUIDED_HTTP_RUN_OPERATION
    assert first.payload_json[GUIDED_HTTP_RUN_INTENT_KEY] == intent.model_dump(
        mode="json"
    )
    assert first.payload_json[GUIDED_HTTP_RUN_RESULT_KEY]["status"] == "QUEUED"
    assert target_version.state == TargetVersionState.VALIDATING.value
    assert target_version.last_validation["guided_run"]["status"] == "VALIDATING"


def test_launch_budget_safety_requires_the_frozen_metric_even_for_one_case() -> None:
    session, target_version, token_intent, _ = _contract(
        state=TargetVersionState.READY.value,
        max_cases=2,
        capabilities=["usage.tokens"],
    )
    validate_guided_http_run_intent(
        session,
        intent=token_intent,
        target_version=target_version,
        allowed_target_states=frozenset({TargetVersionState.READY.value}),
        require_dry_run_success=True,
        require_cost_safety=True,
    )

    session, target_version, intent, _ = _contract(
        state=TargetVersionState.READY.value,
        max_cases=1,
        capabilities=["final_text"],
    )
    with pytest.raises(GuidedHttpRunError) as caught:
        validate_guided_http_run_intent(
            session,
            intent=intent,
            target_version=target_version,
            allowed_target_states=frozenset({TargetVersionState.READY.value}),
            require_dry_run_success=True,
            require_cost_safety=True,
        )
    assert caught.value.code == "GUIDED_RUN_TOKEN_TELEMETRY_REQUIRED"

    session, target_version, cost_intent, _ = _contract(
        state=TargetVersionState.READY.value,
        max_cases=2,
        capabilities=["usage.cost"],
        budget_metric="cost_units",
    )
    validate_guided_http_run_intent(
        session,
        intent=cost_intent,
        target_version=target_version,
        allowed_target_states=frozenset({TargetVersionState.READY.value}),
        require_dry_run_success=True,
        require_cost_safety=True,
    )

    session, target_version, missing_cost, _ = _contract(
        state=TargetVersionState.READY.value,
        max_cases=1,
        capabilities=["usage.tokens"],
        budget_metric="cost_units",
    )
    with pytest.raises(GuidedHttpRunError) as caught:
        validate_guided_http_run_intent(
            session,
            intent=missing_cost,
            target_version=target_version,
            allowed_target_states=frozenset({TargetVersionState.READY.value}),
            require_dry_run_success=True,
            require_cost_safety=True,
        )
    assert caught.value.code == "GUIDED_RUN_COST_TELEMETRY_REQUIRED"


def test_runner_launch_is_system_idempotent_and_never_mutates_ready_target(
    monkeypatch,
) -> None:
    session, target_version, intent, _ = _contract(
        state=TargetVersionState.READY.value
    )
    launch_job_id = uuid.uuid4()
    target_version.last_validation["guided_run"] = _queued_receipt(
        intent, launch_job_id
    )
    golden = session.get(GoldenSetVersion, intent.golden_set_version_id)
    locked_rows = iter((target_version, golden, target_version, golden))
    session.scalar_result = lambda: next(locked_rows)
    created: list[dict[str, object]] = []
    run_id = uuid.uuid4()

    def create_run(_session, **kwargs):
        created.append(kwargs)
        return SimpleNamespace(response={"id": str(run_id)})

    settings = SimpleNamespace()
    monkeypatch.setattr(guided_http_run, "create_run", create_run)
    monkeypatch.setattr(guided_http_run, "append_audit", lambda *a, **k: None)

    first = launch_guided_http_run(
        session,
        intent=intent,
        launch_job_id=launch_job_id,
        settings=settings,
        worker_id="runner-1",
    )
    frozen_validation = dict(target_version.last_validation)
    second = launch_guided_http_run(
        session,
        intent=intent,
        launch_job_id=launch_job_id,
        settings=settings,
        worker_id="runner-1",
    )

    assert first == second == run_id
    assert len(created) == 2
    call = created[0]
    assert call["actor_type"] == "SYSTEM"
    assert call["idempotency_route_key"] == GUIDED_HTTP_RUN_IDEMPOTENCY_ROUTE
    assert call["idempotency_key"] == str(intent.operation_id)
    assert call["command"].mode == "LIVE_HTTP"
    assert call["command"].limits.max_concurrency == 1
    assert call["command"].limits.budget_metric == "total_tokens"
    assert "creation_overrides" not in call
    selection = call["internal_case_selection"]
    assert isinstance(selection, InternalRunCaseSelection)
    assert selection.evaluation_scope == "FULL"
    assert selection.selected_case_ids == intent.selected_case_ids
    assert selection.golden_case_count == len(intent.selected_case_ids)
    assert not any(key.startswith("bundled_demo") for key in call)
    assert created[1]["idempotency_key"] == call["idempotency_key"]
    assert target_version.last_validation == frozen_validation


def test_runner_deterministic_block_is_acked_and_written_to_job(monkeypatch) -> None:
    session, _, intent, project = _contract(
        state=TargetVersionState.READY.value
    )
    job = SimpleNamespace(
        id=uuid.uuid4(),
        kind=GUIDED_HTTP_RUN_JOB_KIND,
        state=JobState.LEASED.value,
        lease_owner="runner-1",
        workspace_id=project.workspace_id,
        payload_json={
            "operation": GUIDED_HTTP_RUN_OPERATION,
            "intent_sha256": guided_http_run.guided_http_run_intent_sha256(
                intent
            ),
            GUIDED_HTTP_RUN_INTENT_KEY: intent.model_dump(mode="json"),
            GUIDED_HTTP_RUN_RESULT_KEY: queued_guided_http_run_result(
                intent
            ).model_dump(mode="json"),
        },
    )
    session.scalar_result = job
    succeeded: list[uuid.UUID] = []
    monkeypatch.setattr(
        runner_processor, "SessionLocal", _SessionFactory(session)
    )
    monkeypatch.setattr(
        runner_processor,
        "launch_guided_http_run",
        lambda *a, **k: (_ for _ in ()).throw(
            GuidedHttpRunError(
                "GUIDED_RUN_COST_TELEMETRY_REQUIRED",
                "cost telemetry required",
            )
        ),
    )
    monkeypatch.setattr(
        runner_processor, "append_audit", lambda *a, **k: None
    )
    monkeypatch.setattr(
        runner_processor,
        "mark_succeeded",
        lambda _session, *, job_id, owner: succeeded.append(job_id),
    )

    runner_processor._persist_guided_run_launch(
        job_id=job.id,
        owner="runner-1",
        settings=SimpleNamespace(),
    )

    assert succeeded == [job.id]
    result = GuidedHttpRunLaunchResult.model_validate(
        job.payload_json[GUIDED_HTTP_RUN_RESULT_KEY]
    )
    assert result.status is GuidedHttpRunStatus.FAILED
    assert result.error_code == "GUIDED_RUN_COST_TELEMETRY_REQUIRED"


def test_dead_launch_job_marks_failed_job_result(monkeypatch) -> None:
    _, _, intent, _ = _contract(state=TargetVersionState.READY.value)
    job = SimpleNamespace(
        id=uuid.uuid4(),
        kind=GUIDED_HTTP_RUN_JOB_KIND,
        state=JobState.DEAD.value,
        workspace_id=uuid.uuid4(),
        last_error_code=None,
        payload_json={
            "operation": GUIDED_HTTP_RUN_OPERATION,
            "intent_sha256": guided_http_run.guided_http_run_intent_sha256(
                intent
            ),
            GUIDED_HTTP_RUN_INTENT_KEY: intent.model_dump(mode="json"),
            GUIDED_HTTP_RUN_RESULT_KEY: queued_guided_http_run_result(
                intent
            ).model_dump(mode="json"),
        },
    )
    monkeypatch.setattr(
        runner_processor, "append_audit", lambda *a, **k: None
    )

    runner_processor.mark_dead_runner_resource(
        SimpleNamespace(), job, "scheduler-recovery"
    )

    result = GuidedHttpRunLaunchResult.model_validate(
        job.payload_json[GUIDED_HTTP_RUN_RESULT_KEY]
    )
    assert result.status is GuidedHttpRunStatus.FAILED
    assert result.error_code == "GUIDED_RUN_LAUNCH_DEAD"


def test_progress_resolver_validates_job_result_and_exact_run_scope() -> None:
    session, target_version, intent, project = _contract(
        state=TargetVersionState.READY.value
    )
    run_id = uuid.uuid4()
    launch_job_id = uuid.uuid4()
    target_version.last_validation["guided_run"] = _queued_receipt(
        intent, launch_job_id
    )
    launch_job = SimpleNamespace(
        id=launch_job_id,
        kind=GUIDED_HTTP_RUN_JOB_KIND,
        state=JobState.SUCCEEDED.value,
        workspace_id=project.workspace_id,
        payload_json={
            "operation": GUIDED_HTTP_RUN_OPERATION,
            "intent_sha256": guided_http_run.guided_http_run_intent_sha256(
                intent
            ),
            GUIDED_HTTP_RUN_INTENT_KEY: intent.model_dump(mode="json"),
            GUIDED_HTTP_RUN_RESULT_KEY: completed_guided_http_run_result(
                intent, run_id=run_id
            ).model_dump(mode="json"),
        },
    )
    session.rows[(Job, launch_job.id)] = launch_job
    session.rows[(EvaluationRun, run_id)] = SimpleNamespace(
        id=run_id,
        project_id=intent.project_id,
        golden_set_version_id=intent.golden_set_version_id,
        target_version_id=intent.target_version_id,
        mode="LIVE_HTTP",
    )

    progress = load_guided_http_run_progress(session, target_version)

    assert progress.status is GuidedHttpRunStatus.RUN_CREATED
    assert progress.launch_job_state is JobState.SUCCEEDED
    assert progress.run_id == run_id


@pytest.mark.parametrize("succeeded", [True, False])
def test_runner_persists_guided_dry_run_without_creating_run(
    monkeypatch,
    succeeded: bool,
) -> None:
    _, target_version, intent, _ = _contract(
        state=TargetVersionState.VALIDATING.value
    )
    target_version.last_validation["guided_run"] = (
        guided_http_run.validating_guided_http_run_receipt(intent).model_dump(
            mode="json"
        )
    )
    test_case_id = intent.selected_case_ids[0]
    target_version.last_validation.update(
        {"test_case_id": str(test_case_id), "validation_no": 1}
    )
    job = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        state=JobState.LEASED.value,
        lease_owner="runner-1",
        payload_json={
            "operation": "validate_target",
            "target_version_id": str(target_version.id),
            "test_case_id": str(test_case_id),
            "validation_no": 1,
            GUIDED_HTTP_RUN_INTENT_KEY: intent.model_dump(mode="json"),
        },
    )
    scalar_rows = iter((job, target_version))
    session = _Session(scalar_result=lambda: next(scalar_rows))
    bundle = SimpleNamespace(
        job_id=job.id,
        target_version_id=target_version.id,
        jsonl_artifact_id=None,
    )
    outcome = SimpleNamespace(
        result=SimpleNamespace(),
        sensitive_values=(),
        provisional_outcome=None if succeeded else SimpleNamespace(value="FAIL"),
    )
    validations: list[dict[str, object]] = []
    queued: list[dict[str, object]] = []
    monkeypatch.setattr(
        runner_processor, "SessionLocal", _SessionFactory(session)
    )
    monkeypatch.setattr(
        runner_processor,
        "_sanitize_result",
        lambda *a, **k: ({}, b"", {}, {}),
    )
    monkeypatch.setattr(
        runner_processor,
        "_validation_payload",
        lambda *a, **k: {
            "status": "SUCCEEDED" if succeeded else "FAILED",
            "response_contract": succeeded,
        },
    )

    def finish(_session, **kwargs):
        validations.append(kwargs)
        target_version.state = (
            TargetVersionState.READY.value
            if kwargs["succeeded"]
            else TargetVersionState.VALIDATION_FAILED.value
        )
        return target_version

    monkeypatch.setattr(runner_processor, "finish_target_validation", finish)
    monkeypatch.setattr(
        runner_processor,
        "enqueue_guided_http_run_launch",
        lambda _session, *, intent, **kwargs: queued.append(
            {"intent": intent, **kwargs}
        )
        or SimpleNamespace(id=uuid.uuid4()),
    )
    monkeypatch.setattr(
        runner_processor, "mark_succeeded", lambda *a, **k: None
    )
    create_run_spy = MagicMock()
    monkeypatch.setattr(guided_http_run, "create_run", create_run_spy)

    runner_processor._persist_dry_run(
        bundle=bundle,
        outcome=outcome,
        owner="runner-1",
        store=SimpleNamespace(),
    )

    assert validations[0]["succeeded"] is succeeded
    assert len(queued) == (1 if succeeded else 0)
    marker = validations[0]["validation"]["guided_run"]
    if succeeded:
        assert queued[0]["intent"] == intent
        assert queued[0]["target_version"] is target_version
        assert queued[0]["dry_run_validation"]["status"] == "SUCCEEDED"
        assert marker["status"] == "QUEUED"
        assert target_version.state == TargetVersionState.READY.value
    else:
        assert marker["status"] == "FAILED"
        assert marker["error_code"] == "GUIDED_RUN_DRY_RUN_FAILED"
    create_run_spy.assert_not_called()


@pytest.mark.parametrize(
    "tampered_field",
    [
        "limits",
        "gate_policy",
        "enable_judge",
        "evaluation_scope",
        "selected_case_ids",
    ],
)
def test_runner_rejects_guided_job_without_matching_frozen_authorization(
    monkeypatch,
    tampered_field: str,
) -> None:
    _, target_version, intent, _ = _contract(
        state=TargetVersionState.VALIDATING.value
    )
    # All IDs remain identical; only an authorized Run option is tampered.
    if tampered_field == "limits":
        wrong_intent = intent.model_copy(
            update={
                "limits": intent.limits.model_copy(
                    update={"case_timeout_ms": intent.limits.case_timeout_ms + 1}
                )
            }
        )
    elif tampered_field == "gate_policy":
        wrong_intent = intent.model_copy(
            update={
                "gate_policy": intent.gate_policy.model_copy(
                    update={"overall_pass_rate": 0.8}
                )
            }
        )
    elif tampered_field == "evaluation_scope":
        wrong_intent = intent.model_copy(
            update={
                "evaluation_scope": "SMOKE",
                "selected_case_ids": intent.selected_case_ids[:1],
                "limits": intent.limits.model_copy(update={"max_cases": 1}),
            }
        )
    elif tampered_field == "selected_case_ids":
        wrong_intent = intent.model_copy(
            update={
                "selected_case_ids": tuple(
                    uuid.uuid4() for _ in intent.selected_case_ids
                )
            }
        )
    else:
        wrong_intent = intent.model_copy(update={"enable_judge": False})
    target_version.last_validation["guided_run"] = (
        guided_http_run.validating_guided_http_run_receipt(
            intent
        ).model_dump(mode="json")
    )
    test_case_id = uuid.uuid4()
    target_version.last_validation.update(
        {"test_case_id": str(test_case_id), "validation_no": 1}
    )
    job = SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        state=JobState.LEASED.value,
        lease_owner="runner-1",
        payload_json={
            "operation": "validate_target",
            "target_version_id": str(target_version.id),
            "test_case_id": str(test_case_id),
            "validation_no": 1,
            GUIDED_HTTP_RUN_INTENT_KEY: wrong_intent.model_dump(mode="json"),
        },
    )
    scalar_rows = iter((job, target_version))
    monkeypatch.setattr(
        runner_processor,
        "SessionLocal",
        _SessionFactory(_Session(scalar_result=lambda: next(scalar_rows))),
    )
    monkeypatch.setattr(
        runner_processor,
        "_sanitize_result",
        lambda *a, **k: ({}, b"", {}, {}),
    )
    monkeypatch.setattr(
        runner_processor,
        "_validation_payload",
        lambda *a, **k: {"response_contract": True},
    )
    finish = MagicMock()
    enqueue = MagicMock()
    monkeypatch.setattr(runner_processor, "finish_target_validation", finish)
    monkeypatch.setattr(
        runner_processor, "enqueue_guided_http_run_launch", enqueue
    )

    with pytest.raises(
        GuidedHttpRunError,
        match="frozen authorization",
    ):
        runner_processor._persist_dry_run(
            bundle=SimpleNamespace(
                job_id=job.id,
                target_version_id=target_version.id,
                jsonl_artifact_id=None,
            ),
            outcome=SimpleNamespace(
                result=SimpleNamespace(),
                sensitive_values=(),
                provisional_outcome=None,
            ),
            owner="runner-1",
            store=SimpleNamespace(),
        )

    finish.assert_not_called()
    enqueue.assert_not_called()


def test_bundle_load_rejects_same_project_case_from_other_golden_before_invoke(
    monkeypatch,
) -> None:
    session, target_version, intent, project = _contract(
        state=TargetVersionState.VALIDATING.value
    )
    test_case_id = uuid.uuid4()
    wrong_golden_id = uuid.uuid4()
    target_version.last_validation.update(
        {
            "guided_run": guided_http_run.validating_guided_http_run_receipt(
                intent
            ).model_dump(mode="json"),
            "test_case_id": str(test_case_id),
            "validation_no": 1,
        }
    )
    job = SimpleNamespace(
        id=uuid.uuid4(),
        state=JobState.LEASED.value,
        payload_json={
            "operation": "validate_target",
            "target_version_id": str(target_version.id),
            "test_case_id": str(test_case_id),
            "validation_no": 1,
            GUIDED_HTTP_RUN_INTENT_KEY: intent.model_dump(mode="json"),
        },
    )
    session.rows[(Job, job.id)] = job
    session.rows[(CaseRow, test_case_id)] = SimpleNamespace(
        id=test_case_id,
        golden_set_version_id=wrong_golden_id,
    )
    session.rows[(GoldenSetVersion, wrong_golden_id)] = SimpleNamespace(
        id=wrong_golden_id,
        project_id=project.id,
    )
    canonical_case = MagicMock()
    monkeypatch.setattr(runner_processor, "SessionLocal", lambda: session)
    monkeypatch.setattr(runner_processor, "_canonical_case", canonical_case)

    with pytest.raises(
        runner_processor.RunnerContractError,
        match="frozen Case binding",
    ):
        runner_processor._load_bundle(job.id, SimpleNamespace())

    canonical_case.assert_not_called()


def test_runner_routes_launch_operation_before_case_bundle_loading(
    monkeypatch,
) -> None:
    job_id = uuid.uuid4()
    observed: list[uuid.UUID] = []

    async def heartbeat_loop(_job_id, _owner, stop) -> None:
        await stop.wait()

    monkeypatch.setattr(
        runner_processor,
        "_lease",
        lambda owner: (
            job_id,
            {"operation": GUIDED_HTTP_RUN_OPERATION},
        ),
    )
    monkeypatch.setattr(runner_processor, "_heartbeat_loop", heartbeat_loop)
    monkeypatch.setattr(
        runner_processor,
        "_persist_guided_run_launch",
        lambda **kwargs: observed.append(kwargs["job_id"]),
    )
    monkeypatch.setattr(
        runner_processor,
        "_load_bundle",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("launch Job must not load a Case bundle")
        ),
    )

    processed = asyncio.run(
        runner_processor.process_one_runner_job(
            owner="runner-1",
            settings=SimpleNamespace(),
        )
    )

    assert processed is True
    assert observed == [job_id]


def test_guided_launch_reuses_existing_job_kind_without_migration() -> None:
    constraints = " ".join(
        str(constraint.sqltext)
        for constraint in Job.__table__.constraints
        if hasattr(constraint, "sqltext")
    )
    assert GUIDED_HTTP_RUN_JOB_KIND == "execute_case"
    assert "'execute_case'" in constraints
    assert "launch_guided_run" not in constraints


def _retry_contract(
    *,
    state: str,
    baseline_run_id: uuid.UUID | None = None,
) -> tuple[
    _Session,
    SimpleNamespace,
    SimpleNamespace,
    SimpleNamespace,
    GuidedHttpRunIntent,
    uuid.UUID,
]:
    session, target_version, intent, project = _contract(
        state=state,
        max_cases=1,
        evaluation_scope="SMOKE",
    )
    if baseline_run_id is not None:
        intent = intent.model_copy(update={"baseline_run_id": baseline_run_id})
    target = session.get(Target, target_version.target_id)
    target.name = "synthetic-agent"
    target_version.name = "v1"
    target_version.build_sha = "abcdef1"
    target_version.secret_ref = "env:AGENTPROOF_TARGET_SECRET_MUST_NOT_COPY"
    target_version.config = {
        "adapter_type": "GENERIC_HTTP",
        "url": "https://allowlisted.example/invoke",
        "method": "POST",
        "preset": "generic_answer",
        "headers": {
            "X-Retry-Sentinel": "header-value-must-not-copy",
            "X-Build-Sentinel": "abcdef1",
        },
        "request_mapping": {"/input": "case.last_user_message"},
        "response_mapping": {"answer": "/result/text"},
        "supports_idempotency": True,
        "declared_read_only": True,
        "test_environment": True,
        "secret_header": "Authorization",
        "description": "synthetic read-only target",
        "model_name": "synthetic-model-v1",
        "prompt_version": "prompt-v1",
        "data_version": "data-v1",
        "release_notes": "synthetic release",
    }
    case_id = intent.selected_case_ids[0]
    case = SimpleNamespace(
        id=case_id,
        golden_set_version_id=intent.golden_set_version_id,
    )
    session.rows[(CaseRow, case_id)] = case
    return session, project, target, target_version, intent, case_id


def _retry_validation_job(
    *,
    project: SimpleNamespace,
    target_version: SimpleNamespace,
    intent: GuidedHttpRunIntent,
    case_id: uuid.UUID,
    state: str,
) -> SimpleNamespace:
    dedupe_key = hashlib.sha256(
        (
            f"{target_version.id}:{case_id}:execute_case:dry_run:"
            "target-dry-run-day3-v1:1"
        ).encode("utf-8")
    ).hexdigest()
    return SimpleNamespace(
        id=uuid.uuid4(),
        workspace_id=project.workspace_id,
        run_id=None,
        kind=GUIDED_HTTP_RUN_JOB_KIND,
        state=state,
        dedupe_key=dedupe_key,
        payload_json={
            "operation": "validate_target",
            "target_version_id": str(target_version.id),
            "test_case_id": str(case_id),
            "stage_version": "target-dry-run-day3-v1",
            "validation_no": 1,
            GUIDED_HTTP_RUN_INTENT_KEY: intent.model_dump(mode="json"),
        },
    )


def test_failed_dry_run_retry_recovers_exact_legacy_intent_without_sensitive_fields(
) -> None:
    session, project, target, target_version, intent, case_id = _retry_contract(
        state=TargetVersionState.VALIDATION_FAILED.value,
    )
    target_version.config["description"] = "header-value-must-not-copy"
    target_version.config["model_name"] = target_version.secret_ref
    receipt = guided_http_run.failed_guided_http_run_receipt(
        intent,
        error_code="GUIDED_RUN_DRY_RUN_FAILED",
    )
    target_version.last_validation = {
        "schema_version": "agentproof.target-validation.v1",
        "validation_no": 1,
        "status": "FAILED",
        "guided_run": receipt.model_dump(mode="json"),
    }
    job = _retry_validation_job(
        project=project,
        target_version=target_version,
        intent=intent,
        case_id=case_id,
        state=JobState.SUCCEEDED.value,
    )
    session.scalar_result = job

    context = load_guided_http_retry_context(session, target_version.id)

    assert context.failure_stage == "DRY_RUN"
    assert context.error_code == "GUIDED_RUN_DRY_RUN_FAILED"
    assert context.source_target_id == target.id
    assert context.source_target_version_id == target_version.id
    assert context.source_job_id == job.id
    assert context.dry_run_case_id == case_id
    assert context.intent == intent
    assert context.intent_sha256 == guided_http_run.guided_http_run_intent_sha256(
        intent
    )
    assert context.harness_binding == "LEGACY_UNBOUND"
    assert context.safe_target_fields.endpoint_url == (
        "https://allowlisted.example/invoke"
    )
    assert context.safe_target_fields.request_mapping == {
        "/input": "case.last_user_message"
    }
    assert context.safe_target_fields.response_mapping == {
        "answer": "/result/text"
    }
    assert context.safe_target_fields.description is None
    assert context.safe_target_fields.model_name is None
    assert context.safe_target_fields.build_sha is None
    serialized = context.safe_target_fields.model_dump(mode="json")
    forbidden = {
        "headers",
        "secret_ref",
        "secret_header",
        "supports_idempotency",
        "declared_read_only",
        "test_environment",
        "auto_run_authorized",
    }
    assert forbidden.isdisjoint(serialized)
    assert "header-value-must-not-copy" not in repr(serialized)
    assert "AGENTPROOF_TARGET_SECRET_MUST_NOT_COPY" not in repr(serialized)
    assert "Authorization" not in repr(serialized)


def test_retry_context_rejects_dry_run_case_outside_frozen_scope() -> None:
    _, target_version, intent, _ = _contract(
        max_cases=1,
        evaluation_scope="SMOKE",
    )

    with pytest.raises(ValidationError, match="outside the frozen intent scope"):
        GuidedHttpRetryContext(
            source_target_id=target_version.target_id,
            source_target_version_id=target_version.id,
            source_job_id=uuid.uuid4(),
            dry_run_case_id=uuid.uuid4(),
            failure_stage="DRY_RUN",
            error_code="GUIDED_RUN_DRY_RUN_FAILED",
            intent=intent,
            intent_sha256=guided_http_run.guided_http_run_intent_sha256(intent),
            harness_binding="LEGACY_UNBOUND",
            safe_target_fields=GuidedHttpRetrySafeTargetFields(
                preset="generic_answer"
            ),
        )


def test_retry_context_lock_mode_locks_source_target_job_and_golden() -> None:
    source_session, project, target, target_version, intent, case_id = (
        _retry_contract(state=TargetVersionState.VALIDATION_FAILED.value)
    )
    receipt = guided_http_run.failed_guided_http_run_receipt(
        intent,
        error_code="GUIDED_RUN_DRY_RUN_FAILED",
    )
    target_version.last_validation = {
        "schema_version": "agentproof.target-validation.v1",
        "validation_no": 1,
        "status": "FAILED",
        "test_case_id": str(case_id),
        "guided_run": receipt.model_dump(mode="json"),
    }
    validation_job = _retry_validation_job(
        project=project,
        target_version=target_version,
        intent=intent,
        case_id=case_id,
        state=JobState.SUCCEEDED.value,
    )
    golden = source_session.get(GoldenSetVersion, intent.golden_set_version_id)
    spec = source_session.get(SpecVersion, golden.spec_version_id)
    case = source_session.get(CaseRow, case_id)
    locked_session = MagicMock()
    locked_statements: list[object] = []
    scalar_rows = iter([target_version, target, validation_job, golden])

    def scalar(statement):
        locked_statements.append(statement)
        return next(scalar_rows)

    def get(model, entity_id):
        return {
            (Project, project.id): project,
            (Target, target.id): target,
            (SpecVersion, spec.id): spec,
            (CaseRow, case_id): case,
        }.get((model, entity_id))

    locked_session.scalar.side_effect = scalar
    locked_session.get.side_effect = get
    locked_session.scalars.return_value = [case_id]

    context = load_guided_http_retry_context(
        locked_session,
        target_version.id,
        lock=True,
    )

    assert context.dry_run_case_id == case_id
    assert len(locked_statements) == 4
    assert all("FOR UPDATE" in str(statement) for statement in locked_statements)


@pytest.mark.parametrize(
    "forbidden_field",
    [
        "headers",
        "secret_ref",
        "secret_header",
        "supports_idempotency",
        "declared_read_only",
        "test_environment",
        "auto_run_authorized",
    ],
)
def test_retry_safe_target_fields_schema_forbids_sensitive_or_confirmation_fields(
    forbidden_field: str,
) -> None:
    with pytest.raises(ValidationError):
        GuidedHttpRetrySafeTargetFields.model_validate(
            {
                "preset": "generic_answer",
                forbidden_field: "must-not-be-accepted",
            }
        )


def test_failed_dry_run_retry_rejects_receipt_intent_hash_tamper() -> None:
    session, project, _target, target_version, intent, case_id = _retry_contract(
        state=TargetVersionState.VALIDATION_FAILED.value,
    )
    receipt = guided_http_run.failed_guided_http_run_receipt(
        intent,
        error_code="GUIDED_RUN_DRY_RUN_FAILED",
    ).model_dump(mode="json")
    receipt["intent_sha256"] = "f" * 64
    target_version.last_validation = {
        "schema_version": "agentproof.target-validation.v1",
        "validation_no": 1,
        "status": "FAILED",
        "test_case_id": str(case_id),
        "guided_run": receipt,
    }
    session.scalar_result = _retry_validation_job(
        project=project,
        target_version=target_version,
        intent=intent,
        case_id=case_id,
        state=JobState.SUCCEEDED.value,
    )

    with pytest.raises(GuidedHttpRunError) as exc_info:
        load_guided_http_retry_context(session, target_version.id)

    assert exc_info.value.code == "GUIDED_RETRY_INTENT_MISMATCH"


def test_failed_dry_run_retry_rechecks_golden_human_gate() -> None:
    session, project, _target, target_version, intent, case_id = _retry_contract(
        state=TargetVersionState.VALIDATION_FAILED.value,
    )
    receipt = guided_http_run.failed_guided_http_run_receipt(
        intent,
        error_code="GUIDED_RUN_DRY_RUN_FAILED",
    )
    target_version.last_validation = {
        "schema_version": "agentproof.target-validation.v1",
        "validation_no": 1,
        "status": "FAILED",
        "test_case_id": str(case_id),
        "guided_run": receipt.model_dump(mode="json"),
    }
    session.scalar_result = _retry_validation_job(
        project=project,
        target_version=target_version,
        intent=intent,
        case_id=case_id,
        state=JobState.DEAD.value,
    )
    golden = session.get(GoldenSetVersion, intent.golden_set_version_id)
    golden.state = GoldenSetState.REVIEW_REQUIRED.value

    with pytest.raises(GuidedHttpRunError) as exc_info:
        load_guided_http_retry_context(session, target_version.id)

    assert exc_info.value.code == "GUIDED_RUN_GOLDEN_NOT_APPROVED"


def test_failed_launch_retry_is_bound_to_strict_baseline_report(
    monkeypatch,
) -> None:
    baseline_run_id = uuid.uuid4()
    session, project, target, target_version, intent, case_id = _retry_contract(
        state=TargetVersionState.READY.value,
        baseline_run_id=baseline_run_id,
    )
    launch_job_id = uuid.uuid4()
    receipt = guided_http_run.queued_guided_http_run_receipt(
        intent,
        launch_job_id=launch_job_id,
    )
    target_version.last_validation = {
        "schema_version": "agentproof.target-validation.v1",
        "validation_no": 1,
        "status": "SUCCEEDED",
        "response_contract": True,
        "read_only_or_mock": True,
        "delivery_status": "DELIVERED",
        "capabilities": ["usage.tokens"],
        "guided_run": receipt.model_dump(mode="json"),
    }
    intent_sha256 = guided_http_run.guided_http_run_intent_sha256(intent)
    dedupe_key = guided_http_run.hashlib.sha256(
        (
            f"{GUIDED_HTTP_RUN_OPERATION}:{intent.operation_id}:"
            f"{intent_sha256}:v1"
        ).encode("utf-8")
    ).hexdigest()
    failed_result = guided_http_run.failed_guided_http_run_result(
        intent,
        error_code="GUIDED_RUN_CREATE_PRECONDITION_FAILED",
    )
    job = SimpleNamespace(
        id=launch_job_id,
        workspace_id=project.workspace_id,
        run_id=None,
        kind=GUIDED_HTTP_RUN_JOB_KIND,
        state=JobState.SUCCEEDED.value,
        dedupe_key=dedupe_key,
        payload_json={
            "operation": GUIDED_HTTP_RUN_OPERATION,
            "operation_id": str(intent.operation_id),
            "intent_sha256": intent_sha256,
            "target_version_id": str(target_version.id),
            "baseline_run_id": str(baseline_run_id),
            GUIDED_HTTP_RUN_INTENT_KEY: intent.model_dump(mode="json"),
            GUIDED_HTTP_RUN_RESULT_KEY: failed_result.model_dump(mode="json"),
        },
    )
    session.rows[(Job, job.id)] = job
    session.scalar_result = _retry_validation_job(
        project=project,
        target_version=target_version,
        intent=intent,
        case_id=case_id,
        state=JobState.SUCCEEDED.value,
    )
    observed: dict[str, object] = {}
    baseline = GuidedHttpBaseline(
        run=SimpleNamespace(
            id=baseline_run_id,
            golden_set_version_id=intent.golden_set_version_id,
        ),
        report_checksum="c" * 64,
        evaluation_scope=intent.evaluation_scope,
        selected_case_ids=intent.selected_case_ids,
        selected_case_stable_keys=("case-001",),
        golden_case_count=1,
        limits=intent.limits,
        gate_policy=intent.gate_policy,
        enable_judge=intent.enable_judge,
    )

    def load_baseline(_session, **kwargs):
        observed.update(kwargs)
        return baseline

    monkeypatch.setattr(
        guided_http_run,
        "load_guided_http_baseline",
        load_baseline,
    )

    context = load_guided_http_retry_context(session, target_version.id)

    assert context.failure_stage == "LAUNCH"
    assert context.error_code == "GUIDED_RUN_CREATE_PRECONDITION_FAILED"
    assert context.source_target_id == target.id
    assert context.source_job_id == launch_job_id
    assert context.dry_run_case_id == case_id
    assert context.intent == intent
    assert context.harness_binding == "BASELINE_REPORT_BOUND"
    assert observed == {
        "project_id": project.id,
        "baseline_run_id": baseline_run_id,
        "expected_golden_set_version_id": intent.golden_set_version_id,
    }


def test_failed_launch_retry_rejects_top_level_intent_hash_tamper() -> None:
    session, project, _target, target_version, intent, case_id = _retry_contract(
        state=TargetVersionState.READY.value,
    )
    launch_job_id = uuid.uuid4()
    receipt = guided_http_run.queued_guided_http_run_receipt(
        intent,
        launch_job_id=launch_job_id,
    )
    target_version.last_validation = {
        "schema_version": "agentproof.target-validation.v1",
        "validation_no": 1,
        "status": "SUCCEEDED",
        "test_case_id": str(case_id),
        "response_contract": True,
        "read_only_or_mock": True,
        "delivery_status": "DELIVERED",
        "capabilities": ["usage.tokens"],
        "guided_run": receipt.model_dump(mode="json"),
    }
    intent_sha256 = guided_http_run.guided_http_run_intent_sha256(intent)
    dedupe_key = guided_http_run.hashlib.sha256(
        (
            f"{GUIDED_HTTP_RUN_OPERATION}:{intent.operation_id}:"
            f"{intent_sha256}:v1"
        ).encode("utf-8")
    ).hexdigest()
    failed_result = guided_http_run.failed_guided_http_run_result(
        intent,
        error_code="GUIDED_RUN_LAUNCH_DEAD",
    )
    job = SimpleNamespace(
        id=launch_job_id,
        workspace_id=project.workspace_id,
        run_id=None,
        kind=GUIDED_HTTP_RUN_JOB_KIND,
        state=JobState.DEAD.value,
        dedupe_key=dedupe_key,
        payload_json={
            "operation": GUIDED_HTTP_RUN_OPERATION,
            "operation_id": str(intent.operation_id),
            "intent_sha256": "e" * 64,
            "target_version_id": str(target_version.id),
            "baseline_run_id": None,
            GUIDED_HTTP_RUN_INTENT_KEY: intent.model_dump(mode="json"),
            GUIDED_HTTP_RUN_RESULT_KEY: failed_result.model_dump(mode="json"),
        },
    )
    session.rows[(Job, job.id)] = job
    session.scalar_result = _retry_validation_job(
        project=project,
        target_version=target_version,
        intent=intent,
        case_id=case_id,
        state=JobState.SUCCEEDED.value,
    )

    with pytest.raises(GuidedHttpRunError) as exc_info:
        load_guided_http_retry_context(session, target_version.id)

    # The shared progress resolver rejects the split-brain Job before the retry
    # context can be returned.
    assert exc_info.value.code == "GUIDED_RUN_LAUNCH_JOB_MISMATCH"
