"""Runtime selection for the semantic Judge without persisting credentials."""

from __future__ import annotations

from dataclasses import dataclass

from agentproof.adapters.judges.base import (
    JUDGE_PROMPT_SHA256,
    JUDGE_PROMPT_VERSION,
    JudgeProvider,
)
from agentproof.adapters.judges.openai_responses import (
    OpenAIResponsesJudgeProvider,
    openai_responses_endpoint_sha256,
    openai_responses_evaluator_fingerprint,
)
from agentproof.adapters.judges.template import TemplateJudgeProvider
from agentproof.config import Settings


class JudgeConfigurationError(ValueError):
    """The configured Judge cannot be constructed safely."""


@dataclass(frozen=True, slots=True)
class JudgeEvaluatorDescriptor:
    """Non-secret evaluator identity safe to freeze outside worker-control."""

    provider_name: str
    model_name: str
    prompt_version: str
    prompt_sha256: str
    evaluator_fingerprint: str
    provider_endpoint_sha256: str | None = None

    def snapshot_fields(self) -> dict[str, str | None]:
        fields: dict[str, str | None] = {
            "provider": self.provider_name,
            "model": self.model_name,
            "prompt_version": self.prompt_version,
            "prompt_sha256": self.prompt_sha256,
            "evaluator_fingerprint": self.evaluator_fingerprint,
            "provider_endpoint_sha256": self.provider_endpoint_sha256,
        }
        return fields


@dataclass(frozen=True, slots=True)
class JudgeRuntime:
    provider_name: str
    model_name: str
    provider: JudgeProvider

    @property
    def descriptor(self) -> JudgeEvaluatorDescriptor:
        endpoint_sha256 = getattr(
            self.provider,
            "provider_endpoint_sha256",
            None,
        )
        return JudgeEvaluatorDescriptor(
            provider_name=self.provider_name,
            model_name=self.model_name,
            prompt_version=JUDGE_PROMPT_VERSION,
            prompt_sha256=self.provider.prompt_sha256,
            evaluator_fingerprint=self.provider.evaluator_fingerprint,
            provider_endpoint_sha256=endpoint_sha256,
        )


def build_judge_descriptor(settings: Settings) -> JudgeEvaluatorDescriptor:
    """Build reproducibility metadata without resolving or retaining a key."""

    provider_name = settings.control_evaluator_mode.strip().lower()
    if provider_name == "template":
        provider = TemplateJudgeProvider()
        return JudgeEvaluatorDescriptor(
            provider_name="template",
            model_name="offline-exact-evidence-v1",
            prompt_version=JUDGE_PROMPT_VERSION,
            prompt_sha256=provider.prompt_sha256,
            evaluator_fingerprint=provider.evaluator_fingerprint,
        )
    if provider_name == "openai":
        model_name = settings.control_evaluator_model.strip()
        try:
            endpoint_sha256 = openai_responses_endpoint_sha256(
                settings.control_evaluator_base_url
            )
            evaluator_fingerprint = openai_responses_evaluator_fingerprint(
                model=model_name,
                base_url=settings.control_evaluator_base_url,
            )
        except ValueError as exc:
            raise JudgeConfigurationError(str(exc)) from exc
        return JudgeEvaluatorDescriptor(
            provider_name="openai_responses",
            model_name=model_name,
            prompt_version=JUDGE_PROMPT_VERSION,
            prompt_sha256=JUDGE_PROMPT_SHA256,
            evaluator_fingerprint=evaluator_fingerprint,
            provider_endpoint_sha256=endpoint_sha256,
        )
    raise JudgeConfigurationError(
        "CONTROL_EVALUATOR_MODE must be 'template' or 'openai'"
    )


def build_judge_runtime(settings: Settings) -> JudgeRuntime:
    """Build the configured provider; secrets remain only in process memory."""

    provider_name = settings.judge_provider.strip().lower()
    if provider_name == "template":
        return JudgeRuntime(
            provider_name="template",
            model_name="offline-exact-evidence-v1",
            provider=TemplateJudgeProvider(),
        )
    if provider_name == "openai":
        key = (
            settings.openai_api_key.get_secret_value()
            if settings.openai_api_key is not None
            else None
        )
        if not key:
            raise JudgeConfigurationError(
                "OPENAI_API_KEY is required when JUDGE_PROVIDER=openai"
            )
        return JudgeRuntime(
            provider_name="openai_responses",
            model_name=settings.judge_model,
            provider=OpenAIResponsesJudgeProvider(
                model=settings.judge_model,
                api_key=key,
                base_url=settings.openai_base_url,
                max_response_bytes=settings.max_response_bytes,
            ),
        )
    raise JudgeConfigurationError("JUDGE_PROVIDER must be 'template' or 'openai'")


def build_control_judge_runtime(settings: Settings) -> JudgeRuntime:
    """Build the privileged runtime and reject descriptor split-brain at boot."""

    runtime = build_judge_runtime(settings)
    expected = build_judge_descriptor(settings)
    if runtime.descriptor != expected:
        raise JudgeConfigurationError(
            "worker-control Judge runtime differs from CONTROL_EVALUATOR descriptor"
        )
    return runtime


__all__ = [
    "JudgeConfigurationError",
    "JudgeEvaluatorDescriptor",
    "JudgeRuntime",
    "build_control_judge_runtime",
    "build_judge_descriptor",
    "build_judge_runtime",
]
