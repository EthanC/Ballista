"""The Ballista orchestrator: load settings and config, then run every instance."""

import asyncio
import signal
import sys
from collections.abc import Callable
from contextlib import AsyncExitStack
from typing import Any

from loguru import logger
from pydantic import ValidationError

from ballista import __version__
from ballista.config import ConfigError, Instance, describe_input, load_config
from ballista.health import serve_health
from ballista.log import add_discord_sink, setup_logging
from ballista.ratelimit import RateLimiter
from ballista.runner import InstanceRunner
from ballista.services import Service, discover
from ballista.settings import Settings

REPOSITORY: str = "https://github.com/EthanC/Ballista"


class Ballista:
    """Check username availability across services, report via Discord, and claim names.

    https://github.com/EthanC/Ballista
    """

    def __init__(self) -> None:
        """Create an orchestrator; nothing runs until ``run()``."""
        self._stopping: bool = False

    async def run(self) -> int:
        """Run until every instance finishes or a stop signal arrives; return the exit code."""
        restore_signals: Callable[[], None] = self._install_signal_handlers()

        try:
            return await self._main()
        except asyncio.CancelledError:
            if not self._stopping:
                raise

            if (task := asyncio.current_task()) is not None:
                task.uncancel()

            logger.info("Stopped")

            return 0
        finally:
            restore_signals()

    async def _main(self) -> int:
        """Load settings, configure logging and run the instances."""
        try:
            settings: Settings = Settings()
        except ValidationError as e:
            details: str = "\n".join(
                f"  - {'.'.join(str(part) for part in error['loc']).upper()}: "
                f"{error['msg']}{describe_input(Settings, error)}"
                for error in e.errors()
            )

            logger.error(f"Invalid environment settings:\n{details}")

            return 1

        setup_logging(settings.log_level)

        logger.info(f"Ballista {__version__}")
        logger.info(REPOSITORY)

        async with AsyncExitStack() as stack:
            if settings.log_discord_webhook_url is not None:
                await add_discord_sink(
                    stack,
                    str(settings.log_discord_webhook_url),
                    settings.log_discord_webhook_level,
                )

                logger.success("Enabled logging to Discord webhook")

            await serve_health(stack)

            return await self._run(settings)

    async def _run(self, settings: Settings) -> int:
        """Discover services, validate config.toml and run every instance to completion."""
        try:
            services: dict[str, type[Service[Any]]] = discover()
        except Exception as e:
            logger.opt(exception=e).critical("Failed to load service modules")

            return 1

        logger.info(f"Installed services: {', '.join(sorted(services)) or 'none'}")

        try:
            instances: list[Instance] = load_config(settings.config_path, services)
        except ConfigError as e:
            problems: str = "\n".join(f"  - {error}" for error in e.errors)

            logger.error(
                f"Invalid configuration in {settings.config_path}:\n{problems}"
            )

            return 1

        if not instances:
            logger.warning(
                f"No instances configured in {settings.config_path}; nothing to do"
            )

            return 0

        limiters: dict[str, RateLimiter] = {
            instance.service.slug: RateLimiter(instance.service.min_interval)
            for instance in instances
        }
        check_limiters: dict[str, dict[str, RateLimiter]] = {
            instance.service.slug: {
                check.name: RateLimiter(check.min_interval)
                for check in instance.service.checks
                if check.min_interval is not None
            }
            for instance in instances
        }
        runners: list[InstanceRunner] = [
            InstanceRunner(
                instance,
                limiters[instance.service.slug],
                check_limiters=check_limiters[instance.service.slug],
                run_once=settings.run_once,
            )
            for instance in instances
        ]

        logger.info(
            f"Starting {len(runners)} instance(s) across {len(limiters)} service(s) "
            f"({'single pass' if settings.run_once else 'continuous'})"
        )

        async with asyncio.TaskGroup() as group:
            tasks: list[asyncio.Task[bool]] = [
                group.create_task(self._guard(runner)) for runner in runners
            ]

        if failed := sum(not task.result() for task in tasks):
            logger.error(f"{failed} of {len(tasks)} instance(s) stopped with an error")

            return 1

        logger.success("All instances finished")

        return 0

    @staticmethod
    async def _guard(runner: InstanceRunner) -> bool:
        """Run one instance so that its crash ends only that instance."""
        try:
            await runner.run()
        except Exception as e:
            logger.opt(exception=e).error(
                f"{runner.label}: stopped after an unexpected error"
            )

            return False

        return True

    def _install_signal_handlers(self) -> Callable[[], None]:
        """Cancel the main task on SIGINT/SIGTERM and return a function that removes the handlers.

        Python is PID 1 in the container, where SIGTERM has no default action, so it
        must be handled explicitly. Skipped on Windows, where ``KeyboardInterrupt``
        covers Ctrl+C.
        """
        if sys.platform == "win32":
            return lambda: None

        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        task: asyncio.Task[Any] | None = asyncio.current_task()

        if task is None:
            return lambda: None

        def stop(received: signal.Signals) -> None:
            if self._stopping:
                return

            self._stopping = True

            logger.info(f"Received {received.name}; stopping")

            task.cancel()

        for received in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(received, stop, received)

        def restore() -> None:
            for received in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(received)

        return restore
