"""Logging setup: console output, stdlib interception and the optional Discord sink."""

import sys
from contextlib import AsyncExitStack

from loguru import logger
from loguru_discord import AsyncDiscordSink, Intercept

DISCORD_FORMAT: str = "{name}:{function}:{line} - {message}"
"""Discord messages already show the level and time, so omit them from the text."""


def setup_logging(level: str) -> None:
    """Replace Loguru's default sink with stdout at ``level`` and route stdlib logging to Loguru.

    Tracebacks are full: extended (``backtrace``) and annotated with variable values
    (``diagnose``). Service credentials must be typed ``SecretStr`` so they render
    masked there.
    """
    logger.remove()
    logger.add(sys.stdout, level=level, backtrace=True, diagnose=True)

    Intercept.setup()


async def add_discord_sink(stack: AsyncExitStack, url: str, level: str) -> None:
    """Forward log records at ``level`` and above, with full tracebacks, to a Discord webhook.

    Delivery runs on a background task so logging never blocks the event loop. When
    ``stack`` closes, pending records are flushed, the sink is detached and closed.
    """
    sink: AsyncDiscordSink = await stack.enter_async_context(
        AsyncDiscordSink(url, rich=True, username="Ballista")
    )
    handler: int = logger.add(
        sink, level=level, format=DISCORD_FORMAT, backtrace=True, diagnose=True
    )

    async def detach() -> None:
        await logger.complete()

        logger.remove(handler)

    stack.push_async_callback(detach)
