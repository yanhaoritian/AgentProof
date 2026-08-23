from __future__ import annotations

import uuid
from contextlib import AbstractContextManager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentproof.api.dependencies import get_db
from agentproof.api.routes import ui_continuous_golden_review as review_routes
from agentproof.application import continuous_golden_review as workflow
from agentproof.application.golden_workflow import GoldenWriteResult
from agentproof.domain.enums import GoldenSetState, TestCaseReviewState as CaseReviewState
from agentproof.security.identifiers import validate_opaque_identifier


CHECKSUM = "a" * 64
GOLDEN_ID = uuid.UUID("00000000-0000-4000-8000-000000000101")
PROJECT_ID = uuid.UUID("00000000-0000-4000-8000-000000000102")
CASE_A_ID = uuid.UUID("00000000-0000-4000-8000-000000000103")
CASE_B_ID = uuid.UUID("00000000-0000-4000-8000-000000000104")
SPEC_ID = uuid.UUID("00000000-0000-4000-8000-000000000105")


def test_internal_review_key_cannot_be_misclassified_as_phone_pii() -> None:
    # This UUID/digest-shaped input previously produced the phone-like substring
    # ``18678448645`` in a hexadecimal idempotency key and failed nondeterministically.
    key = workflow._derived_idempotency_key(
        "case-review",
        golden_set_version_id=uuid.UUID("3216027e-1105-483a-944b-e7f0da89372c"),
        checksum="5d6a5a381defd1afe8e5525d18678448645d48c5" + "0" * 24,
        reviewer_id="reviewer-ops-01",
        stable_key="case-alpha",
    )

    assert validate_opaque_identifier(key, label="idempotency key") == key
    assert "1" not in key.split("-", 4)[-1]


class _Transaction(AbstractContextManager[None]):
    def __init__(self, session: "_RouteSession") -> None:
        self.session = session

    def __enter__(self) -> None:
        self.session.begin_count += 1
        return None

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        self.session.exit_exception = exc_type
        return False


class _RouteSession:
    def __init__(self, *, target_source: str = "http_allowlisted") -> None:
        self.begin_count = 0
        self.exit_exception: type[BaseException] | None = None
        self.target_source = target_source

    def begin(self) -> _Transaction:
        return _Transaction(self)

    def get(self, model: type[Any], entity_id: uuid.UUID) -> Any:
        if model is review_routes.GoldenSetVersion and entity_id == GOLDEN_ID:
            return SimpleNamespace(spec_version_id=SPEC_ID)
        if model is review_routes.SpecVersion and entity_id == SPEC_ID:
            return SimpleNamespace(
                input_metadata={"target_source": self.target_source}
            )
        return None


def _case(
    case_id: uuid.UUID,
    stable_key: str,
    *,
    status: str,
    hostile: str = "",
) -> workflow.ContinuousReviewCase:
    return workflow.ContinuousReviewCase(
        id=case_id,
        stable_key=stable_key,
        case_type=f"security{hostile}",
        severity=f"CRITICAL{hostile}",
        source=f"manual{hostile}",
        source_refs=(f"fixture{hostile}",),
        task={"goal": f"review task {stable_key} · 中文验收内容{hostile}"},
        expected={
            "acceptable_claims": [f"allowed {stable_key}{hostile}"],
            "forbidden_claims": [f"forbidden {stable_key}{hostile}"],
        },
        checker_plan=({"checker_key": f"checker-{stable_key}{hostile}"},),
        rubric=({"criterion_id": f"rubric-{stable_key}{hostile}"},),
        review_status=status,
        suite_version="golden-v1",
        mode="single_turn",
        fixtures={"mock_tool": f"fixture-{stable_key}{hostile}"},
        labels=(f"label-{stable_key}{hostile}",),
        requirement_ids=(f"CAP-{stable_key}{hostile}",),
    )


def _view(*, all_reviewed: bool = False) -> workflow.ContinuousGoldenReviewView:
    status = (
        CaseReviewState.REVIEWED.value
        if all_reviewed
        else CaseReviewState.DRAFT.value
    )
    hostile = '<script data-source="case">alert(1)</script>'
    cases = (
        _case(CASE_A_ID, "case-alpha", status=status, hostile=hostile),
        _case(CASE_B_ID, "case-beta", status=status),
    )
    return workflow.ContinuousGoldenReviewView(
        golden_set_version_id=GOLDEN_ID,
        project_id=PROJECT_ID,
        project_name="Synthetic project",
        name="Synthetic Golden Set",
        version_no=1,
        state=GoldenSetState.REVIEW_REQUIRED.value,
        checksum=CHECKSUM,
        cases=cases,
        all_cases_reviewed=all_reviewed,
    )


def _client(
    monkeypatch: pytest.MonkeyPatch,
    view: workflow.ContinuousGoldenReviewView,
    *,
    target_source: str = "http_allowlisted",
):
    session = _RouteSession(target_source=target_source)
    monkeypatch.setattr(
        review_routes,
        "load_continuous_golden_review_view",
        lambda _session, _golden_id: view,
    )
    app = FastAPI()
    app.include_router(review_routes.router)

    def override_db():
        yield session

    app.dependency_overrides[get_db] = override_db
    return TestClient(app), session


def test_get_renders_every_case_and_contract_field_with_escaping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _session = _client(monkeypatch, _view())

    response = client.get(f"/ui/golden-set-versions/{GOLDEN_ID}/continuous-review")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-robots-tag"] == "noindex, nofollow"
    assert response.text.count("data-stable-key=") == 2
    assert "case-alpha" in response.text
    assert "case-beta" in response.text
    assert "任务" in response.text
    assert "期望合同" in response.text
    assert "禁止内容" in response.text
    assert "Checkers" in response.text
    assert "Rubric" in response.text
    assert "前置状态与 Mock / Fixtures" in response.text
    assert "能力映射与标签" in response.text
    assert "severity:" in response.text
    assert "source:" in response.text
    assert "review task case-beta" in response.text
    assert "中文验收内容" in response.text
    assert "\\u4e2d\\u6587\\u9a8c\\u6536\\u5185\\u5bb9" not in response.text
    assert "allowed case-beta" in response.text
    assert "forbidden case-beta" in response.text
    assert "checker-case-beta" in response.text
    assert "rubric-case-beta" in response.text
    assert "fixture-case-beta" in response.text
    assert "label-case-beta" in response.text
    assert "CAP-case-beta" in response.text
    assert CHECKSUM in response.text
    assert '<script data-source="case">' not in response.text
    assert "\\u003cscript" in response.text or "&lt;script" in response.text
    bulk_action = (
        f'action="/ui/golden-set-versions/{GOLDEN_ID}/continuous-review/bulk-review"'
    )
    assert bulk_action in response.text
    assert "/continuous-review/approve" not in response.text
    assert 'id="bulk-reviewer-id"' in response.text
    assert 'id="bulk-reviewer-id"' in response.text and 'value=""' in response.text
    assert "不需要去别处查找" in response.text
    assert "reviewer-local-01" in response.text


def test_get_requires_a_second_form_after_cases_are_reviewed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _session = _client(monkeypatch, _view(all_reviewed=True))

    response = client.get(f"/ui/golden-set-versions/{GOLDEN_ID}/continuous-review")

    assert response.status_code == 200
    assert "第 2 次独立 POST" in response.text
    approval_action = (
        f'action="/ui/golden-set-versions/{GOLDEN_ID}/continuous-review/approve"'
    )
    assert approval_action in response.text
    assert "/continuous-review/bulk-review" not in response.text
    assert response.text.count(CHECKSUM) >= 3
    assert 'id="approval-reviewer-id"' in response.text
    assert 'name="confirmed_immutable"' in response.text
    assert "批准并进入快速接入" in response.text


def test_demo_review_keeps_the_ordinary_target_setup_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _session = _client(
        monkeypatch,
        _view(all_reviewed=True),
        target_source="demo",
    )

    response = client.get(f"/ui/golden-set-versions/{GOLDEN_ID}/continuous-review")

    assert response.status_code == 200
    assert "批准并配置待测应用" in response.text
    assert f"/ui/projects/{PROJECT_ID}/quick-connect" not in response.text


def test_bulk_review_validates_reviewer_and_attestation_before_locking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_called = False

    def unexpected_lock(*_args: Any, **_kwargs: Any) -> None:
        nonlocal lock_called
        lock_called = True

    monkeypatch.setattr(workflow, "_lock_review_snapshot", unexpected_lock)

    with pytest.raises(workflow.ContinuousGoldenReviewError, match="opaque"):
        workflow.bulk_review_golden_set(
            object(),
            golden_set_version_id=GOLDEN_ID,
            displayed_checksum=CHECKSUM,
            reviewer_id="maintainer@example.com",
            acknowledged_all_cases=True,
            request_id=None,
        )
    with pytest.raises(workflow.ContinuousGoldenReviewError, match="confirmation"):
        workflow.bulk_review_golden_set(
            object(),
            golden_set_version_id=GOLDEN_ID,
            displayed_checksum=CHECKSUM,
            reviewer_id="reviewer-ops-01",
            acknowledged_all_cases=False,
            request_id=None,
        )
    assert lock_called is False


def test_bulk_review_locks_and_rejects_stale_checksum_before_loading_cases() -> None:
    class _LockSession:
        def __init__(self) -> None:
            self.case_load_called = False

        def scalar(self, _statement: Any) -> Any:
            return SimpleNamespace(
                id=GOLDEN_ID,
                project_id=PROJECT_ID,
                state=GoldenSetState.REVIEW_REQUIRED.value,
                checksum="b" * 64,
            )

        def scalars(self, _statement: Any) -> Any:
            self.case_load_called = True
            return []

    session = _LockSession()

    with pytest.raises(workflow.ContinuousGoldenReviewError, match="stale"):
        workflow.bulk_review_golden_set(
            session,  # type: ignore[arg-type]
            golden_set_version_id=GOLDEN_ID,
            displayed_checksum=CHECKSUM,
            reviewer_id="reviewer-ops-01",
            acknowledged_all_cases=True,
            request_id=None,
        )

    assert session.case_load_called is False


def test_bulk_review_uses_existing_state_machine_services_in_stable_key_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = workflow._LockedReviewSnapshot(
        golden_set_version_id=GOLDEN_ID,
        project_id=PROJECT_ID,
        checksum=CHECKSUM,
        cases=(
            workflow._LockedReviewCase(id=CASE_B_ID, stable_key="case-beta"),
            workflow._LockedReviewCase(id=CASE_A_ID, stable_key="case-alpha"),
        ),
    )
    monkeypatch.setattr(workflow, "_lock_review_snapshot", lambda _session, _command: snapshot)
    calls: list[tuple[str, dict[str, Any]]] = []

    def record_case(_session: Any, **kwargs: Any) -> GoldenWriteResult:
        calls.append(("case", kwargs))
        return GoldenWriteResult({}, 200, False)

    def record_submit(_session: Any, **kwargs: Any) -> GoldenWriteResult:
        calls.append(("submit", kwargs))
        return GoldenWriteResult({"checksum": CHECKSUM}, 200, False)

    monkeypatch.setattr(workflow, "set_case_review_status", record_case)
    monkeypatch.setattr(workflow, "submit_golden_set_review", record_submit)

    result = workflow.bulk_review_golden_set(
        object(),  # type: ignore[arg-type]
        golden_set_version_id=GOLDEN_ID,
        displayed_checksum=CHECKSUM,
        reviewer_id="reviewer-ops-01",
        acknowledged_all_cases=True,
        request_id="request-1",
    )

    assert [name for name, _kwargs in calls] == ["case", "case", "submit"]
    assert [kwargs["case_id"] for name, kwargs in calls if name == "case"] == [
        CASE_A_ID,
        CASE_B_ID,
    ]
    assert all(
        kwargs["target"] is CaseReviewState.REVIEWED
        and kwargs["actor_id"] == "reviewer-ops-01"
        for name, kwargs in calls
        if name == "case"
    )
    keys = [kwargs["idempotency_key"] for _name, kwargs in calls]
    assert len(keys) == len(set(keys))
    assert all("reviewer-ops-01" not in key for key in keys)
    assert result.reviewed_case_count == 2
    assert result.project_id == PROJECT_ID


def test_bulk_review_rejects_checksum_changed_by_submit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = workflow._LockedReviewSnapshot(
        golden_set_version_id=GOLDEN_ID,
        project_id=PROJECT_ID,
        checksum=CHECKSUM,
        cases=(workflow._LockedReviewCase(id=CASE_A_ID, stable_key="case-alpha"),),
    )
    monkeypatch.setattr(workflow, "_lock_review_snapshot", lambda _session, _command: snapshot)
    monkeypatch.setattr(
        workflow,
        "set_case_review_status",
        lambda _session, **_kwargs: GoldenWriteResult({}, 200, False),
    )
    monkeypatch.setattr(
        workflow,
        "submit_golden_set_review",
        lambda _session, **_kwargs: GoldenWriteResult({"checksum": "b" * 64}, 200, False),
    )

    with pytest.raises(workflow.ContinuousGoldenReviewError, match="changed"):
        workflow.bulk_review_golden_set(
            object(),  # type: ignore[arg-type]
            golden_set_version_id=GOLDEN_ID,
            displayed_checksum=CHECKSUM,
            reviewer_id="reviewer-ops-01",
            acknowledged_all_cases=True,
            request_id=None,
        )


def test_approval_requires_independent_immutable_confirmation_and_delegates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[dict[str, Any]] = []

    def record_approval(_session: Any, **kwargs: Any) -> GoldenWriteResult:
        called.append(kwargs)
        return GoldenWriteResult(
            {
                "id": str(GOLDEN_ID),
                "project_id": str(PROJECT_ID),
                "checksum": CHECKSUM,
            },
            200,
            False,
        )

    monkeypatch.setattr(workflow, "approve_golden_set_version", record_approval)

    with pytest.raises(workflow.ContinuousGoldenReviewError, match="confirmation"):
        workflow.approve_continuously_reviewed_golden_set(
            object(),  # type: ignore[arg-type]
            golden_set_version_id=GOLDEN_ID,
            displayed_checksum=CHECKSUM,
            reviewer_id="reviewer-ops-01",
            confirmed_immutable=False,
            request_id=None,
        )
    assert called == []

    result = workflow.approve_continuously_reviewed_golden_set(
        object(),  # type: ignore[arg-type]
        golden_set_version_id=GOLDEN_ID,
        displayed_checksum=CHECKSUM,
        reviewer_id="reviewer-ops-01",
        confirmed_immutable=True,
        request_id="request-2",
    )

    assert result.project_id == PROJECT_ID
    assert called[0]["submitted_checksum"] == CHECKSUM
    assert called[0]["actor_id"] == "reviewer-ops-01"
    assert "reviewer-ops-01" not in called[0]["idempotency_key"]


def test_route_failure_exits_transaction_with_exception_and_does_not_echo_reviewer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = _client(monkeypatch, _view())

    response = client.post(
        f"/ui/golden-set-versions/{GOLDEN_ID}/continuous-review/bulk-review",
        data={
            "reviewer_id": "reviewer-ops-01",
            "displayed_checksum": CHECKSUM,
        },
    )

    assert response.status_code == 409
    assert session.begin_count == 1
    assert session.exit_exception is workflow.ContinuousGoldenReviewError
    assert 'id="bulk-reviewer-id"' in response.text
    assert 'value="reviewer-ops-01"' not in response.text


def test_approval_route_redirects_to_project_quick_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = _client(monkeypatch, _view(all_reviewed=True))
    monkeypatch.setattr(
        review_routes,
        "approve_continuously_reviewed_golden_set",
        lambda _session, **_kwargs: workflow.ContinuousApprovalResult(
            golden_set_version_id=GOLDEN_ID,
            project_id=PROJECT_ID,
            checksum=CHECKSUM,
        ),
    )

    response = client.post(
        f"/ui/golden-set-versions/{GOLDEN_ID}/continuous-review/approve",
        data={
            "reviewer_id": "reviewer-ops-01",
            "displayed_checksum": CHECKSUM,
            "confirmed_immutable": "true",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/ui/projects/{PROJECT_ID}/quick-connect"
    assert response.headers["cache-control"] == "no-store"
    assert session.begin_count == 1
    assert session.exit_exception is None


def test_demo_approval_route_redirects_to_ordinary_target_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = _client(
        monkeypatch,
        _view(all_reviewed=True),
        target_source="demo",
    )
    monkeypatch.setattr(
        review_routes,
        "approve_continuously_reviewed_golden_set",
        lambda _session, **_kwargs: workflow.ContinuousApprovalResult(
            golden_set_version_id=GOLDEN_ID,
            project_id=PROJECT_ID,
            checksum=CHECKSUM,
        ),
    )

    response = client.post(
        f"/ui/golden-set-versions/{GOLDEN_ID}/continuous-review/approve",
        data={
            "reviewer_id": "reviewer-ops-01",
            "displayed_checksum": CHECKSUM,
            "confirmed_immutable": "true",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/ui/projects/{PROJECT_ID}/targets"
    assert session.begin_count == 1
