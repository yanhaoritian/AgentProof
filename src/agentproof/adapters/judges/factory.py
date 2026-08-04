"""Runtime selection for the semantic Judge without persisting credentials."""

from __future__ import annotations

from dataclasses import dataclass

from agentproof.adapters.judges.base import JudgeProvider
from agentproof.adapters.judges.openai_responses import OpenAIResponsesJudgeProvider
from agentproof.adapters.judges.template import TemplateJudgeProvider
from agentproof.config import Settings


class JudgeConfigurationError(ValueError):
    """The configured Judge cannot be constructed safely."""


@dataclass(frozen=True, slots=True)
class JudgeRuntime:
    provider_name: str
    model_name: str
    provider: JudgeProvider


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
                max_response_bytes=settings.max_response_bytes,
            ),
        )
    raise JudgeConfigurationError("JUDGE_PROVIDER must be 'template' or 'openai'")


__all__ = [
    "JudgeConfigurationError",
    "JudgeRuntime",
    "build_judge_runtime",
]
