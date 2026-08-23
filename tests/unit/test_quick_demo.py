from __future__ import annotations

import re
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from starlette.requests import Request

from agentproof.api.routes import ui_quick_demo
from agentproof.api.schemas.runs import GatePolicyInput, RunCreate, RunLimits
from agentproof.application import day5_processors, quick_demo
from agentproof.application.create_run import (
    RunPreconditionError,
    create_run as create_evaluation_run,
)
from agentproof.application.quick_demo import QuickDemoError
from agentproof.application.sample_report import ReusableBundledDemoRecipe
from agentproof.config import Settings
from agentproof.domain.demo_provenance import (
    BundledDemoContinuation,
    BundledDemoExperience,
    BundledDemoProvenance,
)
from agentproof.infrastructure.db.models import EvaluationRun, Project
from agentproof.infrastructure.idempotency import StoredResponse


def _request(path: str, *, method: str = "GET") -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": [(b"x-request-id", b"quick-demo-unit-test")],
            "client": ("127.0.0.1", 1),
            "server": ("testserver", 80),
            "root_path": "",
        }
    )


def _settings(tmp_path, *, judge_provider: str = "template") -> Settings:
    return Settings(
        artifact_root=tmp_path / "quick-demo-artifacts",
        judge_provider=judge_provider,
        control_evaluator_mode=judge_provider,
    )


def _recipe() -> ReusableBundledDemoRecipe:
    return ReusableBundledDemoRecipe(
        project_id=uuid.uuid4(),
        publication_id=uuid.uuid4(),
        publication_manifest_sha256="b" * 64,
        golden_set_version_id=uuid.uuid4(),
        golden_set_checksum="c" * 64,
        faulty_target_version_id=uuid.uuid4(),
        good_target_version_id=uuid.uuid4(),
        source_fixture_sha256="a" * 64,
    )


def _quick_snapshot(
    recipe: ReusableBundledDemoRecipe,
    *,
    generation_id: str,
    continuation_generation_id: str | None = None,
    experience_generation_id: str | None = None,
    experience_publication_id: uuid.UUID | None = None,
) -> dict[str, object]:
    provenance = BundledDemoProvenance(
        source_fixture_sha256=recipe.source_fixture_sha256,
        authored_case_count=10,
        repetitions=4,
        derived_case_count=40,
        generation_id=generation_id,
    )
    continuation = BundledDemoContinuation(
        candidate_target_version_id=recipe.good_target_version_id,
        generation_id=continuation_generation_id or generation_id,
    )
    experience = BundledDemoExperience(
        generation_id=experience_generation_id or generation_id,
        source_publication_id=(
            experience_publication_id or recipe.publication_id
        ),
        source_publication_manifest_sha256=(
            recipe.publication_manifest_sha256
        ),
    )
    return {
        "golden_set_checksum": recipe.golden_set_checksum,
        "bundled_demo_provenance": provenance.model_dump(mode="json"),
        "bundled_demo_continuation": continuation.model_dump(mode="json"),
        "bundled_demo_experience": experience.model_dump(mode="json"),
    }


def test_quick_demo_web_form_has_idempotency_fields_but_no_human_gate_fields(
    tmp_path,
    monkeypatch,
) -> None:
    recipe = _recipe()
    settings = _settings(tmp_path)
    monkeypatch.setattr(ui_quick_demo, "get_settings", lambda: settings)
    monkeypatch.setattr(
        ui_quick_demo,
        "resolve_quick_demo_recipe",
        lambda _session, *, settings: recipe,
    )

    response = ui_quick_demo.quick_demo_review(
        _request("/ui/quick-demo"),
        session=MagicMock(),
    )
    html = response.body.decode("utf-8")

    assert response.status_code == 200
    assert 'action="/ui/quick-demo/start"' in html
    assert re.search(r'name="generation_id" value="[A-Za-z0-9._:-]+"', html)
    assert re.search(
        r'name="idempotency_key" value="quick-demo-ui-[A-Za-z0-9._:-]+"',
        html,
    )
    assert 'name="reviewer_actor_id"' not in html
    assert 'name="reviewer_id"' not in html
    assert 'name="acknowledge_fixture_review"' not in html
    assert 'name="acknowledge_synthetic_fixture_review"' not in html
    assert 'type="checkbox"' not in html


def test_quick_demo_failed_post_preserves_form_idempotency_values(
    tmp_path,
    monkeypatch,
) -> None:
    recipe = _recipe()
    settings = _settings(tmp_path)
    generation_id = "browser-generation-01"
    idempotency_key = "quick-demo-ui-browser-01"
    start = Mock(side_effect=QuickDemoError("strict receipt rejected"))
    monkeypatch.setattr(ui_quick_demo, "get_settings", lambda: settings)
    monkeypatch.setattr(ui_quick_demo, "start_quick_demo", start)
    monkeypatch.setattr(
        ui_quick_demo,
        "resolve_quick_demo_recipe",
        lambda _session, *, settings: recipe,
    )

    response = ui_quick_demo.start_quick_demo_from_browser(
        request=_request("/ui/quick-demo/start", method="POST"),
        generation_id=generation_id,
        idempotency_key=idempotency_key,
        session=MagicMock(),
    )
    html = response.body.decode("utf-8")

    assert response.status_code == 409
    assert f'name="generation_id" value="{generation_id}"' in html
    assert f'name="idempotency_key" value="{idempotency_key}"' in html
    start.assert_called_once()
    assert start.call_args.kwargs["generation_id"] == generation_id
    assert start.call_args.kwargs["idempotency_key"] == idempotency_key


def test_quick_demo_without_verified_publication_fails_closed_without_writes(
    tmp_path,
    monkeypatch,
) -> None:
    session = MagicMock()
    create_run = Mock()
    append_audit = Mock()
    save_response = Mock()
    monkeypatch.setattr(
        quick_demo,
        "resolve_quick_demo_recipe",
        lambda _session, *, settings: None,
    )
    monkeypatch.setattr(quick_demo, "create_run", create_run)
    monkeypatch.setattr(quick_demo, "append_audit", append_audit)
    monkeypatch.setattr(quick_demo, "save_response", save_response)

    with pytest.raises(QuickDemoError, match="没有通过严格校验的正式合成 Demo 收据"):
        quick_demo.start_quick_demo(
            session,
            generation_id="missing-receipt-01",
            idempotency_key="quick-demo-ui-missing-receipt-01",
            settings=_settings(tmp_path),
            request_id="missing-receipt-request",
        )

    create_run.assert_not_called()
    append_audit.assert_not_called()
    save_response.assert_not_called()
    session.add.assert_not_called()
    session.flush.assert_not_called()


def test_quick_demo_non_template_judge_fails_before_receipt_lookup_or_writes(
    tmp_path,
    monkeypatch,
) -> None:
    session = MagicMock()
    resolve_recipe = Mock()
    create_run = Mock()
    save_response = Mock()
    monkeypatch.setattr(quick_demo, "resolve_quick_demo_recipe", resolve_recipe)
    monkeypatch.setattr(quick_demo, "create_run", create_run)
    monkeypatch.setattr(quick_demo, "save_response", save_response)

    with pytest.raises(QuickDemoError, match="只允许内置 template Judge"):
        quick_demo.start_quick_demo(
            session,
            generation_id="external-judge-01",
            idempotency_key="quick-demo-ui-external-judge-01",
            settings=_settings(tmp_path, judge_provider="openai"),
            request_id="external-judge-request",
        )

    resolve_recipe.assert_not_called()
    create_run.assert_not_called()
    save_response.assert_not_called()
    session.add.assert_not_called()


def test_same_quick_demo_idempotency_key_replays_typed_baseline_without_new_write(
    tmp_path,
    monkeypatch,
) -> None:
    recipe = _recipe()
    settings = _settings(tmp_path)
    generation_id = "same-request-01"
    idempotency_key = "quick-demo-ui-same-request-01"
    baseline_id = uuid.uuid4()
    project = SimpleNamespace(
        id=recipe.project_id,
        workspace_id=uuid.uuid4(),
    )
    baseline = SimpleNamespace(
        id=baseline_id,
        project_id=recipe.project_id,
        golden_set_version_id=recipe.golden_set_version_id,
        target_version_id=recipe.faulty_target_version_id,
        baseline_run_id=None,
        frozen_snapshot=_quick_snapshot(
            recipe,
            generation_id=generation_id,
        ),
    )
    session = MagicMock()

    def get(model, entity_id):
        if model is Project and entity_id == recipe.project_id:
            return project
        if model is EvaluationRun and entity_id == baseline_id:
            return baseline
        return None

    session.get.side_effect = get
    session.scalar.return_value = None
    stored: StoredResponse | None = None
    observed_request_hashes: list[str] = []

    def find_stored_response(_session, **kwargs):
        observed_request_hashes.append(kwargs["request_hash"])
        return stored

    def save_stored_response(_session, **kwargs):
        nonlocal stored
        stored = StoredResponse(
            status_code=kwargs["status_code"],
            body=dict(kwargs["body"]),
        )

    create_run = Mock(
        return_value=SimpleNamespace(response={"id": str(baseline_id)})
    )
    append_audit = Mock()
    save_response = Mock(side_effect=save_stored_response)
    monkeypatch.setattr(
        quick_demo,
        "resolve_quick_demo_recipe",
        lambda _session, *, settings: recipe,
    )
    monkeypatch.setattr(
        quick_demo,
        "find_stored_response",
        find_stored_response,
    )
    monkeypatch.setattr(quick_demo, "save_response", save_response)
    monkeypatch.setattr(quick_demo, "create_run", create_run)
    monkeypatch.setattr(quick_demo, "append_audit", append_audit)

    first = quick_demo.start_quick_demo(
        session,
        generation_id=generation_id,
        idempotency_key=idempotency_key,
        settings=settings,
        request_id="same-request-first",
    )
    second = quick_demo.start_quick_demo(
        session,
        generation_id=generation_id,
        idempotency_key=idempotency_key,
        settings=settings,
        request_id="same-request-replay",
    )

    assert first.baseline_run_id == second.baseline_run_id == baseline_id
    assert first.replayed is False
    assert second.replayed is True
    assert observed_request_hashes[0] == observed_request_hashes[1]
    create_run.assert_called_once()
    append_audit.assert_called_once()
    save_response.assert_called_once()
    create_kwargs = create_run.call_args.kwargs
    assert isinstance(
        create_kwargs["bundled_demo_provenance"], BundledDemoProvenance
    )
    assert isinstance(
        create_kwargs["bundled_demo_continuation"], BundledDemoContinuation
    )
    assert isinstance(
        create_kwargs["bundled_demo_experience"], BundledDemoExperience
    )
    assert (
        create_kwargs["bundled_demo_continuation"].candidate_target_version_id
        == recipe.good_target_version_id
    )
    assert create_kwargs["idempotency_route_key"] == (
        "INTERNAL quick-demo baseline Run"
    )
    assert append_audit.call_args.kwargs["actor_type"] == "USER"


def test_create_run_requires_continuation_and_experience_marker_pairing() -> None:
    recipe = _recipe()
    project = SimpleNamespace(id=recipe.project_id, workspace_id=uuid.uuid4())
    session = MagicMock()
    session.get.return_value = project
    command = RunCreate(
        golden_set_version_id=recipe.golden_set_version_id,
        target_version_id=recipe.faulty_target_version_id,
    )
    snapshot = _quick_snapshot(recipe, generation_id="paired-markers-01")
    provenance = BundledDemoProvenance.model_validate(
        snapshot["bundled_demo_provenance"]
    )
    continuation = BundledDemoContinuation.model_validate(
        snapshot["bundled_demo_continuation"]
    )
    experience = BundledDemoExperience.model_validate(
        snapshot["bundled_demo_experience"]
    )

    with pytest.raises(
        RunPreconditionError,
        match="continuation requires a quick-experience marker",
    ):
        create_evaluation_run(
            session,
            project_id=recipe.project_id,
            command=command,
            idempotency_key="quick-demo-unpaired-continuation",
            actor_id="quick-demo-ui",
            request_id="unpaired-continuation",
            bundled_demo_provenance=provenance,
            bundled_demo_continuation=continuation,
        )

    with pytest.raises(
        RunPreconditionError,
        match="quick-experience baseline requires a typed continuation",
    ):
        create_evaluation_run(
            session,
            project_id=recipe.project_id,
            command=command,
            idempotency_key="quick-demo-unpaired-experience",
            actor_id="quick-demo-ui",
            request_id="unpaired-experience",
            bundled_demo_provenance=provenance,
            bundled_demo_experience=experience,
        )

    session.scalar.assert_not_called()


def test_automatic_good_candidate_is_created_as_system_with_matching_markers(
    tmp_path,
    monkeypatch,
) -> None:
    recipe = _recipe()
    generation_id = "automatic-candidate-01"
    snapshot = _quick_snapshot(recipe, generation_id=generation_id)
    baseline = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=recipe.project_id,
        golden_set_version_id=recipe.golden_set_version_id,
        baseline_run_id=None,
        frozen_snapshot={
            **snapshot,
            "judge": {"enabled": True},
            "harness_comparability": {"fixture": "quick-demo-test"},
        },
        limits=RunLimits().model_dump(mode="json"),
        gate_policy=GatePolicyInput().model_dump(mode="json"),
        summary={},
        state="COMPLETED",
    )
    candidate_id = uuid.uuid4()
    candidate = SimpleNamespace(
        id=candidate_id,
        frozen_snapshot={
            "harness_comparability": {"fixture": "quick-demo-test"}
        },
    )
    project = SimpleNamespace(id=recipe.project_id, workspace_id=uuid.uuid4())
    session = MagicMock()

    def get(model, entity_id):
        if model is EvaluationRun and entity_id == candidate_id:
            return candidate
        if model is Project and entity_id == recipe.project_id:
            return project
        return None

    session.get.side_effect = get
    create_run = Mock(
        return_value=SimpleNamespace(response={"id": str(candidate_id)})
    )
    append_audit = Mock()
    append_run_event = Mock()
    monkeypatch.setattr(day5_processors, "create_run", create_run)
    monkeypatch.setattr(day5_processors, "append_audit", append_audit)
    monkeypatch.setattr(
        day5_processors,
        "append_run_event",
        append_run_event,
    )

    loaded_candidate_id = (
        day5_processors._continue_bundled_demo_after_baseline(
            session,
            baseline=baseline,
            settings=_settings(tmp_path),
            worker_id="worker-control-test",
        )
    )

    assert loaded_candidate_id == candidate_id
    create_run.assert_called_once()
    kwargs = create_run.call_args.kwargs
    assert kwargs["actor_type"] == "SYSTEM"
    assert kwargs["idempotency_route_key"] == (
        "INTERNAL quick-demo candidate Run"
    )
    assert kwargs["actor_id"] == "quick-demo-orchestrator"
    assert kwargs["command"].baseline_run_id == baseline.id
    assert kwargs["command"].target_version_id == recipe.good_target_version_id
    assert "bundled_demo_continuation" not in kwargs
    assert kwargs["bundled_demo_provenance"].model_dump(mode="json") == snapshot[
        "bundled_demo_provenance"
    ]
    assert kwargs["bundled_demo_experience"].model_dump(mode="json") == snapshot[
        "bundled_demo_experience"
    ]
    assert append_audit.call_args.kwargs["actor_type"] == "WORKER"
    append_run_event.assert_called_once()


def test_quick_demo_progress_accepts_matching_typed_markers() -> None:
    recipe = _recipe()
    generation_id = "progress-generation-01"
    baseline = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=recipe.project_id,
        golden_set_version_id=recipe.golden_set_version_id,
        baseline_run_id=None,
        frozen_snapshot=_quick_snapshot(
            recipe,
            generation_id=generation_id,
        ),
        summary={},
    )
    candidate_snapshot = _quick_snapshot(
        recipe,
        generation_id=generation_id,
    )
    candidate_snapshot.pop("bundled_demo_continuation")
    candidate = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=recipe.project_id,
        golden_set_version_id=recipe.golden_set_version_id,
        mode="DEMO",
        baseline_run_id=baseline.id,
        target_version_id=recipe.good_target_version_id,
        frozen_snapshot=candidate_snapshot,
    )
    baseline.summary = {
        "quick_demo": {
            "schema_version": "agentproof.bundled-demo-continuation.v1",
            "candidate_run_id": str(candidate.id),
            "generation_id": generation_id,
        }
    }
    session = MagicMock()

    def get(model, entity_id):
        if model is EvaluationRun and entity_id == baseline.id:
            return baseline
        if model is EvaluationRun and entity_id == candidate.id:
            return candidate
        return None

    session.get.side_effect = get

    loaded_baseline, loaded_candidate = quick_demo.load_quick_demo_progress(
        session,
        baseline_run_id=baseline.id,
    )

    assert loaded_baseline is baseline
    assert loaded_candidate is candidate
    session.scalar.assert_not_called()


def test_quick_demo_progress_rejects_generation_or_candidate_marker_drift() -> None:
    recipe = _recipe()
    baseline = SimpleNamespace(
        id=uuid.uuid4(),
        baseline_run_id=None,
        frozen_snapshot=_quick_snapshot(
            recipe,
            generation_id="progress-generation-02",
            continuation_generation_id="progress-generation-drift",
        ),
        summary={},
    )
    session = MagicMock()
    session.get.return_value = baseline

    with pytest.raises(QuickDemoError, match="generation provenance does not match"):
        quick_demo.load_quick_demo_progress(
            session,
            baseline_run_id=baseline.id,
        )

    valid_baseline = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=recipe.project_id,
        golden_set_version_id=recipe.golden_set_version_id,
        baseline_run_id=None,
        frozen_snapshot=_quick_snapshot(
            recipe,
            generation_id="progress-generation-03",
        ),
        summary={},
    )
    wrong_candidate_snapshot = _quick_snapshot(
        recipe,
        generation_id="progress-generation-03",
        experience_publication_id=uuid.uuid4(),
    )
    wrong_candidate_snapshot.pop("bundled_demo_continuation")
    wrong_candidate = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=recipe.project_id,
        golden_set_version_id=recipe.golden_set_version_id,
        mode="DEMO",
        baseline_run_id=valid_baseline.id,
        target_version_id=recipe.good_target_version_id,
        frozen_snapshot=wrong_candidate_snapshot,
    )
    valid_baseline.summary = {
        "quick_demo": {
            "schema_version": "agentproof.bundled-demo-continuation.v1",
            "candidate_run_id": str(wrong_candidate.id),
            "generation_id": "progress-generation-03",
        }
    }

    def get_drifted(model, entity_id):
        if model is EvaluationRun and entity_id == valid_baseline.id:
            return valid_baseline
        if model is EvaluationRun and entity_id == wrong_candidate.id:
            return wrong_candidate
        return None

    session.get.side_effect = get_drifted

    with pytest.raises(
        QuickDemoError,
        match="candidate experience provenance does not match",
    ):
        quick_demo.load_quick_demo_progress(
            session,
            baseline_run_id=valid_baseline.id,
        )

    wrong_target_candidate = SimpleNamespace(
        id=uuid.uuid4(),
        project_id=recipe.project_id,
        golden_set_version_id=recipe.golden_set_version_id,
        mode="DEMO",
        baseline_run_id=valid_baseline.id,
        target_version_id=uuid.uuid4(),
        frozen_snapshot={
            key: value
            for key, value in _quick_snapshot(
                recipe,
                generation_id="progress-generation-03",
            ).items()
            if key != "bundled_demo_continuation"
        },
    )
    valid_baseline.summary["quick_demo"]["candidate_run_id"] = str(
        wrong_target_candidate.id
    )

    def get_wrong_target(model, entity_id):
        if model is EvaluationRun and entity_id == valid_baseline.id:
            return valid_baseline
        if model is EvaluationRun and entity_id == wrong_target_candidate.id:
            return wrong_target_candidate
        return None

    session.get.side_effect = get_wrong_target
    with pytest.raises(
        QuickDemoError,
        match="candidate experience provenance does not match",
    ):
        quick_demo.load_quick_demo_progress(
            session,
            baseline_run_id=valid_baseline.id,
        )
