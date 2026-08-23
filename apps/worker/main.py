import argparse
import asyncio
import logging
import signal
import uuid

from agentproof.adapters.llm.openai_responses import OpenAIResponsesCaseGenProvider
from agentproof.adapters.judges import JudgeRuntime, build_control_judge_runtime
from agentproof.application.day2_processors import process_one_control_job
from agentproof.application.day4_processors import process_one_evaluation_job
from agentproof.application.day5_processors import process_one_day5_job
from agentproof.application.runner_processor import process_one_runner_job
from agentproof.config import get_settings
from agentproof.logging import configure_logging
from agentproof.services.case_generator import CaseGenProvider, TemplateCaseGenProvider


def build_casegen_provider() -> CaseGenProvider:
    settings = get_settings()
    provider_name = settings.casegen_provider.strip().lower()
    if provider_name == "template":
        return TemplateCaseGenProvider()
    if provider_name == "openai":
        key = settings.openai_api_key.get_secret_value() if settings.openai_api_key else None
        return OpenAIResponsesCaseGenProvider(
            model=settings.casegen_model,
            api_key=key,
            base_url=settings.openai_base_url,
            max_response_bytes=settings.max_response_bytes,
        )
    raise RuntimeError("CASEGEN_PROVIDER must be 'template' or 'openai'")


async def run(role: str) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signal_name, stop.set)

    logger = logging.getLogger(f"agentproof.worker.{role}")
    worker_id = f"{role}-{uuid.uuid4()}"
    provider = build_casegen_provider() if role == "control" else None
    judge_runtime: JudgeRuntime | None = (
        build_control_judge_runtime(get_settings()) if role == "control" else None
    )
    logger.info("worker started role=%s", role)
    while not stop.is_set():
        processed = False
        if role == "control":
            processed = await process_one_control_job(
                owner=worker_id,
                settings=get_settings(),
                provider=provider,
            )
            if not processed:
                assert judge_runtime is not None
                processed = await process_one_evaluation_job(
                    owner=worker_id,
                    judge_runtime=judge_runtime,
                )
            if not processed:
                processed = await process_one_day5_job(
                    owner=worker_id,
                    settings=get_settings(),
                )
        elif role == "runner":
            processed = await process_one_runner_job(
                owner=worker_id,
                settings=get_settings(),
            )
        if not processed:
            try:
                await asyncio.wait_for(stop.wait(), timeout=1.0)
            except TimeoutError:
                pass
    logger.info("worker stopped")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--role", choices=("control", "runner"), required=True)
    args = parser.parse_args()
    configure_logging(get_settings().log_level)
    asyncio.run(run(args.role))


if __name__ == "__main__":
    main()
