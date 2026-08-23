"""Runtime selection for the semantic Judge without persisting credentials."""

from __future__ import annotations

from dataclasses import dataclass

from agentproof.adapters.judges.base import (
    JUDGE_PROMPT_SHA256,
    JUDGE_PROMPT_VERSION,
    JudgeProvider,
    JudgeRequest,
    JudgeRunResult,
    JudgeRunStatus,
    abstain_decision,
    make_judge_cache_key,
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


class JudgeProviderUnavailableError(JudgeConfigurationError):
    """The configured Judge provider cannot be used by this worker."""


class JudgeDescriptorMismatchError(JudgeConfigurationError):
    """Privileged Judge identity differs from the control-plane descriptor."""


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


@dataclass(frozen=True, slots=True)
class UnavailableJudgeProvider:
    """Fail-closed provider that never performs an external call.

    The provider retains only the already-public evaluator identity so a Run's
    frozen descriptor is still checked by the Day 4 processor.  It produces a
    normal evaluator-error result, allowing the Case and Run to converge
    without presenting the missing credential or configuration as a verdict.
    """

    descriptor: JudgeEvaluatorDescriptor

    @property
    def prompt_sha256(self) -> str:
        return self.descriptor.prompt_sha256

    @property
    def evaluator_fingerprint(self) -> str:
        return self.descriptor.evaluator_fingerprint

    @property
    def provider_endpoint_sha256(self) -> str | None:
        return self.descriptor.provider_endpoint_sha256

    async def evaluate(self, request: JudgeRequest) -> JudgeRunResult:
        return JudgeRunResult(
            status=JudgeRunStatus.EVALUATOR_ERROR,
            decision=abstain_decision(
                request.criterion.criterion_id,
                "Judge provider 不可用，已 abstain 并需要人工复核。",
            ),
            attempts=0,
            prompt_sha256=self.prompt_sha256,
            evaluator_fingerprint=self.evaluator_fingerprint,
            cache_key=make_judge_cache_key(request, self.evaluator_fingerprint),
            evaluator_error_code="JUDGE_PROVIDER_UNAVAILABLE",
            evaluator_error_detail="configured Judge provider is unavailable",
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


def _judge_runtime_descriptor(settings: Settings) -> JudgeEvaluatorDescriptor:
    """Resolve worker identity without reading a credential."""

    provider_name = settings.judge_provider.strip().lower()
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
        model_name = settings.judge_model.strip()
        try:
            endpoint_sha256 = openai_responses_endpoint_sha256(
                settings.openai_base_url
            )
            evaluator_fingerprint = openai_responses_evaluator_fingerprint(
                model=model_name,
                base_url=settings.openai_base_url,
            )
        except ValueError as exc:
            raise JudgeProviderUnavailableError(
                "configured Judge provider is unavailable"
            ) from exc
        return JudgeEvaluatorDescriptor(
            provider_name="openai_responses",
            model_name=model_name,
            prompt_version=JUDGE_PROMPT_VERSION,
            prompt_sha256=JUDGE_PROMPT_SHA256,
            evaluator_fingerprint=evaluator_fingerprint,
            provider_endpoint_sha256=endpoint_sha256,
        )
    raise JudgeProviderUnavailableError(
        "JUDGE_PROVIDER must be 'template' or 'openai'"
    )


def build_judge_runtime(settings: Settings) -> JudgeRuntime:
    """Build the configured provider; secrets remain only in process memory."""

    descriptor = _judge_runtime_descriptor(settings)
    if descriptor.provider_name == "template":
        return JudgeRuntime(
            provider_name=descriptor.provider_name,
            model_name=descriptor.model_name,
            provider=TemplateJudgeProvider(),
        )
    if descriptor.provider_name == "openai_responses":
        key = (
            settings.openai_api_key.get_secret_value()
            if settings.openai_api_key is not None
            else None
        )
        if not key:
            raise JudgeProviderUnavailableError(
                "OPENAI_API_KEY is required when JUDGE_PROVIDER=openai"
            )
        try:
            provider = OpenAIResponsesJudgeProvider(
                model=descriptor.model_name,
                api_key=key,
                base_url=settings.openai_base_url,
                max_response_bytes=settings.max_response_bytes,
            )
        except ValueError as exc:
            raise JudgeProviderUnavailableError(
                "configured Judge provider is unavailable"
            ) from exc
        return JudgeRuntime(
            provider_name=descriptor.provider_name,
            model_name=descriptor.model_name,
            provider=provider,
        )
    raise AssertionError("unreachable Judge provider descriptor")


def _validated_control_descriptor(settings: Settings) -> JudgeEvaluatorDescriptor:
    expected = build_judge_descriptor(settings)
    observed = _judge_runtime_descriptor(settings)
    if observed != expected:
        raise JudgeDescriptorMismatchError(
            "worker-control Judge runtime differs from CONTROL_EVALUATOR descriptor"
        )
    return expected


def build_control_judge_runtime(settings: Settings) -> JudgeRuntime:
    """Build the privileged runtime and reject descriptor split-brain at boot."""

    expected = _validated_control_descriptor(settings)
    runtime = build_judge_runtime(settings)
    if runtime.descriptor != expected:
        raise JudgeDescriptorMismatchError(
            "worker-control Judge runtime differs from CONTROL_EVALUATOR descriptor"
        )
    return runtime


def build_control_judge_runtime_or_unavailable(
    settings: Settings,
) -> JudgeRuntime | None:
    """Keep control work alive when only the matched provider is unavailable.

    Descriptor disagreement is deliberately checked before the credential and
    remains fatal.  Only a runtime that has the exact configured evaluator
    identity may degrade to the no-I/O provider.
    """

    try:
        expected = build_judge_descriptor(settings)
        observed = _judge_runtime_descriptor(settings)
    except JudgeProviderUnavailableError:
        return None
    except JudgeConfigurationError:
        return None
    if observed != expected:
        raise JudgeDescriptorMismatchError(
            "worker-control Judge runtime differs from CONTROL_EVALUATOR descriptor"
        )
    try:
        runtime = build_judge_runtime(settings)
    except JudgeProviderUnavailableError:
        return JudgeRuntime(
            provider_name=expected.provider_name,
            model_name=expected.model_name,
            provider=UnavailableJudgeProvider(expected),
        )
    if runtime.descriptor != expected:
        raise JudgeDescriptorMismatchError(
            "worker-control Judge runtime differs from CONTROL_EVALUATOR descriptor"
        )
    return runtime


__all__ = [
    "JudgeConfigurationError",
    "JudgeDescriptorMismatchError",
    "JudgeEvaluatorDescriptor",
    "JudgeProviderUnavailableError",
    "JudgeRuntime",
    "UnavailableJudgeProvider",
    "build_control_judge_runtime",
    "build_control_judge_runtime_or_unavailable",
    "build_judge_descriptor",
    "build_judge_runtime",
]
