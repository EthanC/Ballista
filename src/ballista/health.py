"""Container health check: a liveness socket the app serves and the probe Docker runs.

The app answers on an abstract Unix socket (Linux only), which needs no file, no
port and no permissions, so it works as any UID on a read-only filesystem. The
reply is written by the event loop, so a probe succeeds only while the loop is
running callbacks: a blocked or hung loop makes the container unhealthy.
"""

import asyncio
import socket
import sys
from contextlib import AsyncExitStack

from loguru import logger

ADDRESS: str = "\0ballista-health"
"""Abstract Unix socket address (the leading NUL keeps it off the filesystem)."""

REPLY: bytes = b"ok\n"
"""What the app sends to every probe before closing the connection."""

TIMEOUT: float = 5.0
"""Seconds the probe waits on each step (connect, each read)."""


async def serve_health(stack: AsyncExitStack, address: str = ADDRESS) -> None:
    """Answer health probes on ``address`` until ``stack`` closes.

    Does nothing off Linux, where abstract sockets do not exist. If the address is
    taken (another Ballista sharing the network namespace), logs a warning and
    carries on without it.
    """
    if sys.platform != "linux":
        return

    async def answer(
        _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            writer.write(REPLY)

            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    try:
        server: asyncio.Server = await asyncio.start_unix_server(answer, address)
    except OSError as e:
        logger.warning(f"Health check socket unavailable, health checks will fail: {e}")

        return

    await stack.enter_async_context(server)

    logger.debug("Serving health checks")


def probe(address: str = ADDRESS, timeout: float = TIMEOUT) -> bool:
    """Return whether a running Ballista answered on ``address`` within ``timeout`` seconds."""
    if sys.platform != "linux":
        return False

    reply: bytes = b""

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(address)

            while chunk := client.recv(len(REPLY)):
                reply += chunk
    except OSError:
        return False

    return reply == REPLY


def main() -> None:
    """Exit 0 if Ballista is healthy, 1 otherwise (``python -m ballista.health``)."""
    sys.exit(0 if probe() else 1)


if __name__ == "__main__":
    main()
