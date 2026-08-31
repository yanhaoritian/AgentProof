import argparse
import asyncio
import logging
import signal

from agentproof.adapters.llm.openai_responses import OpenAIResponsesCaseGenProvider
from agentproof.adapters.judges import (
    JudgeRuntime,
    UnavailableJudgeProvider,
    build_control_judge_runtime_or_unavailable,
)
from agentproof.application.day2_processors import process_one_control_job
from agentproof.application.day4_processors import process_one_evaluation_job
from agentproof.application.day5_processors import process_one_day5_job
from agentproof.application.runner_processor import process_one_runner_job
from agentproof.application.source_audit_processor import process_one_source_audit_job
from agentproof.adapters.llm.source_review import build_source_review_provider
from agentproof.config import Settings, get_settings
from agentproof.infrastructure.runtime_presence import (
    RuntimePresenceLease,
    RuntimeRole,
    control_capability_mask,
)
from agentproof.logging import configure_logging
from agentproof.security.identifiers import new_opaque_machine_identifier
from agentproof.services.case_generator import (
    CaseGenProvider,
    CaseGenProviderUnavailableError,
    CaseGenerationResult,
    TemplateCaseGenProvider,
)
from agentproof.services.spec_normalizer import NormalizedSpec


class UnavailableCaseGenProvider:
    """No-I/O provider used when only CaseGen configuration is unavailable."""

    async def generate_cases(
        self,
        spec: NormalizedSpec,
        *,
        count: int = 30,
    ) -> CaseGenerationResult:
        del spec, count
        raise CaseGenProviderUnavailableError(
            "configured CaseGen provider is unavailable"
        )


def build_casegen_provider() -> CaseGenProvider:
    settings = get_settings()
    provider_name = settings.casegen_provider.strip().lower()
    if provider_name == "template":
        return TemplateCaseGenProvider()
    if provider_name == "openai":
        key = settings.openai_api_key.get_secret_value() if settings.openai_api_key else None
        if not key:
            return UnavailableCaseGenProvider()
        try:
            return OpenAIResponsesCaseGenProvider(
                model=settings.casegen_model,
                api_key=key,
                base_url=settings.openai_base_url,
                max_response_bytes=settings.max_response_bytes,
            )
        except ValueError:
            return UnavailableCaseGenProvider()
    return UnavailableCaseGenProvider()


def _build_runtime_presence_lease(
    *,
    role: str,
    settings: Settings,
    provider: CaseGenProvider | None,
    judge_runtime: JudgeRuntime | None,
) -> RuntimePresenceLease:
    if role == "runner":
        return RuntimePresenceLease(
            settings=settings,
            role=RuntimeRole.WORKER_RUNNER,
        )
    if role != "control":
        raise ValueError("worker runtime presence role is invalid")
    return RuntimePresenceLease(
        settings=settings,
        role=RuntimeRole.WORKER_CONTROL,
        capability_mask=control_capability_mask(
            casegen_available=(
                provider is not None
                and not isinstance(provider, UnavailableCaseGenProvider)
            ),
            judge_available=(
                judge_runtime is not None
                and not isinstance(judge_runtime.provider, UnavailableJudgeProvider)
            ),
        ),
    )


async def run(role: str) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signal_name, stop.set)

    logger = logging.getLogger(f"agentproof.worker.{role}")
    worker_id = new_opaque_machine_identifier(role)
    settings = get_settings()
    provider = build_casegen_provider() if role == "control" else None
    source_provider = build_source_review_provider(settings) if role == "control" else None
    judge_runtime: JudgeRuntime | None = (
        build_control_judge_runtime_or_unavailable(settings)
        if role == "control"
        else None
    )
    presence = _build_runtime_presence_lease(
        role=role,
        settings=settings,
        provider=provider,
        judge_runtime=judge_runtime,
    )
    try:
        presence.start()
        logger.info("worker started role=%s", role)
        while not stop.is_set():
            processed = False
            if role == "control":
                processed = await process_one_control_job(
                    owner=worker_id,
                    settings=settings,
                    provider=provider,
                )
                if not processed:
                    processed = await process_one_evaluation_job(
                        owner=worker_id,
                        judge_runtime=judge_runtime,
                    )
                if not processed:
                    processed = await process_one_day5_job(
                        owner=worker_id,
                        settings=settings,
                    )
                if not processed:
                    processed = await process_one_source_audit_job(
                        owner=worker_id, settings=settings, provider=source_provider,
                    )
            elif role == "runner":
                processed = await process_one_runner_job(
                    owner=worker_id,
                    settings=settings,
                )
            if not processed:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=1.0)
                except TimeoutError:
                    pass
    finally:
        presence.close()
        logger.info("worker stopped role=%s", role)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--role", choices=("control", "runner"), required=True)
    args = parser.parse_args()
    configure_logging(get_settings().log_level)
    asyncio.run(run(args.role))


if __name__ == "__main__":
    main()
