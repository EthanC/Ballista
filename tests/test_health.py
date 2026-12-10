"""Tests for the container health check socket and probe."""

import asyncio
import sys
import time
import uuid
from contextlib import AsyncExitStack

import pytest

from ballista.health import probe, serve_health

linux_only = pytest.mark.skipif(
    sys.platform != "linux", reason="abstract Unix sockets are Linux-only"
)


@pytest.fixture
def address() -> str:
    """A fresh abstract socket address, so tests never meet a running Ballista."""
    return f"\0ballista-test-{uuid.uuid4().hex}"


@linux_only
async def test_probe_succeeds_while_serving(address: str) -> None:
    async with AsyncExitStack() as stack:
        await serve_health(stack, address)

        assert await asyncio.to_thread(probe, address, 1.0)


@linux_only
async def test_probe_fails_once_stopped(address: str) -> None:
    async with AsyncExitStack() as stack:
        await serve_health(stack, address)

    assert not await asyncio.to_thread(probe, address, 1.0)


@linux_only
def test_probe_fails_with_nothing_listening(address: str) -> None:
    assert not probe(address, 1.0)


@linux_only
async def test_probe_fails_while_the_event_loop_is_blocked(address: str) -> None:
    async with AsyncExitStack() as stack:
        await serve_health(stack, address)

        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        result: asyncio.Future[bool] = loop.run_in_executor(None, probe, address, 0.2)

        time.sleep(1.0)  # deliberately block the loop: the reply can never be sent

        assert not await result


@linux_only
async def test_taken_address_warns_and_keeps_running(
    address: str, logs: list[tuple[str, str]]
) -> None:
    async with AsyncExitStack() as first, AsyncExitStack() as second:
        await serve_health(first, address)
        await serve_health(second, address)

        assert any(
            level == "WARNING" and "Health check socket unavailable" in message
            for level, message in logs
        )
        assert await asyncio.to_thread(probe, address, 1.0)


async def test_off_linux_does_nothing(
    address: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")

    async with AsyncExitStack() as stack:
        await serve_health(stack, address)

    assert not probe(address, 1.0)
