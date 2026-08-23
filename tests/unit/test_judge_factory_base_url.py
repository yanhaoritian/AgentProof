"""Judge factory must honor OpenAI-compatible base URL overrides (e.g. DeepSeek)."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from agentproof.adapters.judges.factory import (
    JudgeConfigurationError,
    build_control_judge_runtime,
    build_judge_descriptor,
    build_judge_runtime,
)
from agentproof.config import Settings


def test_openai_judge_runtime_uses_configured_base_url() -> None:
    settings = Settings(
        judge_provider="openai",
        judge_model="deepseek-v4-flash",
        openai_api_key=SecretStr("sk-test-not-a-real-key"),
        openai_base_url="https://api.deepseek.com",
    )

    runtime = build_judge_runtime(settings)

    assert runtime.provider_name == "openai_responses"
    assert runtime.model_name == "deepseek-v4-flash"
    assert runtime.provider._base_url == "https://api.deepseek.com"  # noqa: SLF001


def test_non_secret_descriptor_matches_privileged_control_runtime() -> None:
    descriptor_settings = Settings(
        _env_file=None,
        control_evaluator_mode="openai",
        control_evaluator_model="deepseek-v4-flash",
        control_evaluator_base_url="https://API.DeepSeek.com:443/",
        openai_api_key=None,
    )
    descriptor = build_judge_descriptor(descriptor_settings)

    assert descriptor.provider_name == "openai_responses"
    assert descriptor.model_name == "deepseek-v4-flash"
    assert descriptor.provider_endpoint_sha256 is not None
    assert descriptor_settings.openai_api_key is None

    control_settings = Settings(
        app_role="worker-control",
        control_evaluator_mode="openai",
        control_evaluator_model="deepseek-v4-flash",
        control_evaluator_base_url="https://api.deepseek.com",
        judge_provider="openai",
        judge_model="deepseek-v4-flash",
        openai_api_key=SecretStr("sk-test-not-a-real-key"),
        openai_base_url="https://api.deepseek.com",
    )
    runtime = build_control_judge_runtime(control_settings)

    assert runtime.descriptor == descriptor


def test_control_runtime_rejects_split_brain_before_work_starts() -> None:
    settings = Settings(
        app_role="worker-control",
        control_evaluator_mode="openai",
        control_evaluator_model="deepseek-v4-flash",
        control_evaluator_base_url="https://api.deepseek.com",
        judge_provider="openai",
        judge_model="different-model",
        openai_api_key=SecretStr("sk-test-not-a-real-key"),
        openai_base_url="https://api.deepseek.com",
    )

    with pytest.raises(JudgeConfigurationError, match="differs"):
        build_control_judge_runtime(settings)


def test_endpoint_change_rotates_external_evaluator_fingerprint() -> None:
    first = build_judge_descriptor(
        Settings(
            control_evaluator_mode="openai",
            control_evaluator_model="same-model",
            control_evaluator_base_url="https://api.vendor-a.example",
        )
    )
    equivalent = build_judge_descriptor(
        Settings(
            control_evaluator_mode="openai",
            control_evaluator_model="same-model",
            control_evaluator_base_url="https://API.VENDOR-A.EXAMPLE:443/",
        )
    )
    changed = build_judge_descriptor(
        Settings(
            control_evaluator_mode="openai",
            control_evaluator_model="same-model",
            control_evaluator_base_url="https://api.vendor-b.example",
        )
    )

    assert equivalent == first
    assert changed.provider_endpoint_sha256 != first.provider_endpoint_sha256
    assert changed.evaluator_fingerprint != first.evaluator_fingerprint
