import argparse
import asyncio
import logging
import signal

from agentproof.config import get_settings
from agentproof.logging import configure_logging


async def run(role: str) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signal_name, stop.set)

    logger = logging.getLogger(f"agentproof.worker.{role}")
    logger.info("worker started; Day 1 processors are intentionally disabled")
    await stop.wait()
    logger.info("worker stopped")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--role", choices=("control", "runner"), required=True)
    args = parser.parse_args()
    configure_logging(get_settings().log_level)
    asyncio.run(run(args.role))


if __name__ == "__main__":
    main()

