"""Per-service rate limiting, shared by every instance of a service.

A configured ``delay`` is only a preference: the service's floor (``min_interval``)
and any active backoff always win.
"""

import asyncio
import random
import time
from collections.abc import Awaitable, Callable


class RateLimited(Exception):
    """Raised by a service when it signals a rate limit (HTTP 429 or equivalent)."""

    def __init__(self, retry_after: float | None = None) -> None:
        """Record the wait requested by the service, if it gave one."""
        self.retry_after: float | None = retry_after

        super().__init__(
            "rate limited"
            if retry_after is None
            else f"rate limited; retry after {retry_after:g}s"
        )


class RateLimiter:
    """Space queries to one service and pause it entirely after a rate limit.

    * Floor: ``acquire()`` grants at most one query per ``min_interval`` seconds,
      first come first served across every instance of the service.
    * Backoff: ``rate_limited()`` pauses the service for the requested
      ``retry_after`` (capped at ``max_pause``), or for a capped exponential backoff
      with jitter when no usable hint was given. Consecutive rate limits ("strikes")
      are counted by each caller, so one instance's success never resets another's
      backoff; only the pause is shared.
    * Claims: ``acquire_claim()`` skips the floor but waits out an active pause.
    * Optional queries: ``try_acquire()`` takes a slot only if one is free now, for
      a check with its own limiter that is skipped rather than waited for.

    ``clock``, ``sleep`` and ``jitter`` are injectable so tests run without real waits.
    """

    def __init__(
        self,
        min_interval: float,
        *,
        initial_backoff: float = 5.0,
        max_backoff: float = 900.0,
        min_hint: float = 1.0,
        max_pause: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        """Create a limiter with no pause and an open first slot."""
        self.min_interval: float = min_interval
        self.initial_backoff: float = initial_backoff
        self.max_backoff: float = max_backoff
        self.min_hint: float = min_hint
        self.max_pause: float = max_pause

        self._clock: Callable[[], float] = clock
        self._sleep: Callable[[float], Awaitable[None]] = sleep
        self._jitter: Callable[[], float] = jitter
        self._lock: asyncio.Lock = asyncio.Lock()
        self._next_slot: float = float("-inf")
        self._paused_until: float = float("-inf")

    @property
    def paused_for(self) -> float:
        """Seconds left in the current pause, or 0 if the service is not paused."""
        return max(0.0, self._paused_until - self._clock())

    async def acquire(self) -> None:
        """Wait for the service's next query slot, honouring the floor and any pause."""
        async with self._lock:
            await self._wait_until(lambda: max(self._next_slot, self._paused_until))

            self._next_slot = self._clock() + self.min_interval

    def try_acquire(self) -> bool:
        """Take the next query slot if it is free now; never wait.

        Returns False, taking nothing, while the service is paused, the floor has
        not passed, or another caller is waiting for a slot.
        """
        now: float = self._clock()

        if self._lock.locked() or max(self._next_slot, self._paused_until) > now:
            return False

        self._next_slot = now + self.min_interval

        return True

    async def acquire_claim(self) -> None:
        """Wait out an active pause, skipping the floor (claims are time-critical).

        The claim still counts as a query: the next regular slot moves out so later
        queries keep their spacing.
        """
        await self._wait_until(lambda: self._paused_until)

        self._next_slot = max(self._next_slot, self._clock() + self.min_interval)

    def backoff(self, strikes: int) -> float:
        """Compute the backoff, in seconds, for the ``strikes``-th consecutive failure.

        Doubles from ``initial_backoff`` up to ``max_backoff``, with "equal jitter"
        (between half and all of the computed value). Does not pause the service.
        """
        exponent: int = min(max(strikes, 1) - 1, 32)
        ceiling: float = min(self.max_backoff, self.initial_backoff * 2**exponent)

        return ceiling / 2 + self._jitter() * ceiling / 2

    def rate_limited(
        self, retry_after: float | None = None, *, strikes: int = 1
    ) -> float:
        """Pause the service and return the length of the pause in seconds.

        A ``retry_after`` hint of at least ``min_hint`` seconds is used, capped at
        ``max_pause`` so one bad header cannot freeze the service. A missing or
        smaller hint (``Retry-After: 0``, a reset time already past) falls back to
        ``backoff(strikes)``, where ``strikes`` is the caller's count of consecutive
        rate limits. An existing longer pause is never shortened.
        """
        pause: float = (
            min(retry_after, self.max_pause)
            if retry_after is not None and retry_after >= self.min_hint
            else self.backoff(strikes)
        )

        self._paused_until = max(self._paused_until, self._clock() + pause)

        return pause

    async def _wait_until(self, deadline: Callable[[], float]) -> None:
        """Sleep until ``deadline()``, re-checking after each sleep in case it moved."""
        while (remaining := deadline() - self._clock()) > 0:
            await self._sleep(remaining)
