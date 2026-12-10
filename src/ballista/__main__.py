"""Entry point for ``ballista`` and ``python -m ballista``."""

import asyncio
import sys

from loguru import logger

from ballista.app import Ballista


def main() -> None:
    """Run Ballista and exit with its status code."""
    try:
        code: int = asyncio.run(Ballista().run())
    except KeyboardInterrupt:
        logger.info("Stopped")

        code = 0

    sys.exit(code)


if __name__ == "__main__":
    main()
