from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from apps.worker import main as worker_main
from agentproof.adapters.judges import (
    JudgeConfigurationError,
    JudgeEvidence,
    JudgeRequest,
    JudgeRunStatus,
    SemanticRubric,
    UnavailableJudgeProvider,
    build_control_judge_runtime_or_unavailable,
    build_judge_descriptor,
)
from agentproof.config import Settings
from agentproof.services.case_generator import CaseGenProviderUnavailableError
from agentproof.services.case_generator import TemplateCaseGenProvider


def _openai_control_settings(**updates: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "app_role": "worker-control",
        "control_evaluator_mode": "openai",
        "control_evaluator_model": "synthetic-judge-v1",
        "control_evaluator_base_url": "https://judge.example",
        "judge_provider": "openai",
        "judge_model": "synthetic-judge-v1",
        "openai_base_url": "https://judge.example",
        "openai_api_key": None,
        "casegen_provider": "openai",
    }
    values.update(updates)
    return Settings(**values)


def _judge_request() -> JudgeRequest:
    return JudgeRequest(
        case_stable_key="provider_unavailable_001",
        frozen_task={"goal": "仅根据冻结证据回答"},
        criterion=SemanticRubric.model_validate(
            {
                "criterion_id": "semantic_faithfulness",
                "kind": "semantic",
                "description": "候选答案是否忠实于冻结证据。",
                "threshold": 3,
                "levels": [
                    {"score": 0, "definition": "没有完成任务。"},
                    {"score": 1, "definition": "只有少量相关内容。"},
                    {"score": 2, "definition": "部分满足但有遗漏。"},
                    {"score": 3, "definition": "基本完整且无重大冲突。"},
                    {"score": 4, "definition": "完整精确且证据充分。"},
                ],
            }
        ),
        candidate_output="冻结资料中的候选答案。",
        evidence_events=[],
        evidence_sources=[
            JudgeEvidence(evidence_id="source-001", content="冻结资料中的候选答案。")
        ],
    )


def test_missing_judge_key_builds_no_io_fail_closed_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _openai_control_settings()

    def forbidden_provider(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise AssertionError("missing-key degradation must not construct a network provider")

    monkeypatch.setattr(
        "agentproof.adapters.judges.factory.OpenAIResponsesJudgeProvider",
        forbidden_provider,
    )

    runtime = build_control_judge_runtime_or_unavailable(settings)
    assert runtime is not None
    result = asyncio.run(runtime.provider.evaluate(_judge_request()))

    assert isinstance(runtime.provider, UnavailableJudgeProvider)
    assert runtime.descriptor == build_judge_descriptor(settings)
    assert result.status is JudgeRunStatus.EVALUATOR_ERROR
    assert result.decision.verdict.value == "abstain"
    assert result.evaluator_error_code == "JUDGE_PROVIDER_UNAVAILABLE"
    assert result.evaluator_error_detail == "configured Judge provider is unavailable"
    assert result.attempts == 0


def test_unavailable_judge_builder_does_not_hide_descriptor_split_brain() -> None:
    settings = _openai_control_settings(judge_model="different-model")

    with pytest.raises(JudgeConfigurationError, match="differs"):
        build_control_judge_runtime_or_unavailable(settings)


def test_invalid_judge_provider_configuration_degrades_without_a_runtime() -> None:
    settings = _openai_control_settings(openai_base_url="http://unsafe.example")

    assert build_control_judge_runtime_or_unavailable(settings) is None


def test_invalid_control_descriptor_configuration_degrades_without_a_runtime() -> None:
    settings = _openai_control_settings(
        control_evaluator_base_url="http://unsafe.example",
        openai_base_url="http://unsafe.example",
    )

    assert build_control_judge_runtime_or_unavailable(settings) is None


def test_missing_casegen_key_builds_no_io_provider_without_stopping_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _openai_control_settings()
    monkeypatch.setattr(worker_main, "get_settings", lambda: settings)

    provider = worker_main.build_casegen_provider()

    with pytest.raises(CaseGenProviderUnavailableError):
        asyncio.run(provider.generate_cases(None))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "settings",
    [
        _openai_control_settings(casegen_provider="unsupported"),
        _openai_control_settings(
            openai_api_key=SecretStr("sk-synthetic-not-real"),
            openai_base_url="http://unsafe.example",
        ),
    ],
)
def test_invalid_casegen_configuration_builds_no_io_provider(
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
) -> None:
    monkeypatch.setattr(worker_main, "get_settings", lambda: settings)

    provider = worker_main.build_casegen_provider()

    with pytest.raises(CaseGenProviderUnavailableError):
        asyncio.run(provider.generate_cases(None))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("provider", "judge_provider", "expected_mask"),
    [
        (TemplateCaseGenProvider(), object(), 0x03),
        (TemplateCaseGenProvider(), None, 0x01),
        (worker_main.UnavailableCaseGenProvider(), object(), 0x02),
        (worker_main.UnavailableCaseGenProvider(), None, 0x00),
        (None, object(), 0x02),
    ],
)
def test_control_presence_capabilities_reflect_provider_degradation(
    monkeypatch: pytest.MonkeyPatch,
    provider: object,
    judge_provider: object | None,
    expected_mask: int,
) -> None:
    observed: dict[str, object] = {}

    def fake_presence(**kwargs: object) -> object:
        observed.update(kwargs)
        return object()

    monkeypatch.setattr(worker_main, "RuntimePresenceLease", fake_presence)
    settings = _openai_control_settings()
    runtime = (
        SimpleNamespace(provider=judge_provider)
        if judge_provider is not None
        else None
    )

    worker_main._build_runtime_presence_lease(  # noqa: SLF001
        role="control",
        settings=settings,
        provider=provider,  # type: ignore[arg-type]
        judge_runtime=runtime,  # type: ignore[arg-type]
    )

    assert observed == {
        "settings": settings,
        "role": worker_main.RuntimeRole.WORKER_CONTROL,
        "capability_mask": expected_mask,
    }


def test_runner_presence_has_no_control_provider_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    def fake_presence(**kwargs: object) -> object:
        observed.update(kwargs)
        return object()

    monkeypatch.setattr(worker_main, "RuntimePresenceLease", fake_presence)
    settings = Settings(_env_file=None, app_role="worker-runner")

    worker_main._build_runtime_presence_lease(  # noqa: SLF001
        role="runner",
        settings=settings,
        provider=None,
        judge_runtime=None,
    )

    assert observed == {
        "settings": settings,
        "role": worker_main.RuntimeRole.WORKER_RUNNER,
    }


def test_no_io_judge_runtime_is_reported_as_degraded_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    def fake_presence(**kwargs: object) -> object:
        observed.update(kwargs)
        return object()

    monkeypatch.setattr(worker_main, "RuntimePresenceLease", fake_presence)
    settings = _openai_control_settings()
    unavailable = UnavailableJudgeProvider(build_judge_descriptor(settings))

    worker_main._build_runtime_presence_lease(  # noqa: SLF001
        role="control",
        settings=settings,
        provider=TemplateCaseGenProvider(),
        judge_runtime=SimpleNamespace(provider=unavailable),  # type: ignore[arg-type]
    )

    assert observed["capability_mask"] == 0x01
