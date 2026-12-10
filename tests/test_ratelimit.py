"""The shared per-service rate limiter, on a virtual clock."""

import asyncio

from ballista.ratelimit import RateLimited, RateLimiter
from tests.conftest import FakeClock


def limiter(
    clock: FakeClock, min_interval: float = 2.0, jitter: float = 1.0
) -> RateLimiter:
    """A limiter with 5s initial and 40s maximum backoff."""
    return RateLimiter(
        min_interval,
        initial_backoff=5,
        max_backoff=40,
        clock=clock,
        sleep=clock.sleep,
        jitter=lambda: jitter,
    )


async def test_first_acquire_is_immediate(clock: FakeClock) -> None:
    await limiter(clock).acquire()

    assert clock.now == 0
    assert clock.sleeps == []


async def test_floor_is_shared_by_instances(clock: FakeClock) -> None:
    shared: RateLimiter = limiter(clock, min_interval=2)
    grants: list[tuple[str, float]] = []

    async def instance(label: str) -> None:
        for _ in range(3):
            await shared.acquire()

            grants.append((label, clock.now))

    async with asyncio.TaskGroup() as group:
        group.create_task(instance("a"))
        group.create_task(instance("b"))

    times: list[float] = [at for _, at in grants]

    assert times == [0, 2, 4, 6, 8, 10]
    assert {label for label, _ in grants} == {"a", "b"}


async def test_rate_limit_pauses_every_instance(clock: FakeClock) -> None:
    shared: RateLimiter = limiter(clock, min_interval=1)

    await shared.acquire()

    assert shared.rate_limited(30) == 30
    assert shared.paused_for == 30

    await shared.acquire()

    assert clock.now == 30

    await shared.acquire()

    assert clock.now == 31


async def test_backoff_grows_caps_and_resets(clock: FakeClock) -> None:
    shared: RateLimiter = limiter(clock, jitter=1.0)

    assert [shared.rate_limited(strikes=n) for n in range(1, 7)] == [
        5,
        10,
        20,
        40,
        40,
        40,
    ]
    assert shared.rate_limited(strikes=1) == 5


async def test_tiny_hint_falls_back_to_backoff(clock: FakeClock) -> None:
    shared: RateLimiter = limiter(clock)

    assert shared.rate_limited(0, strikes=1) == 5
    assert shared.rate_limited(0.5, strikes=3) == 20
    assert shared.rate_limited(-10, strikes=2) == 10
    assert shared.rate_limited(1, strikes=3) == 1


async def test_oversized_hint_is_capped(clock: FakeClock) -> None:
    shared: RateLimiter = RateLimiter(
        1, max_pause=600, clock=clock, sleep=clock.sleep, jitter=lambda: 1.0
    )

    assert shared.rate_limited(99_999_999) == 600
    assert shared.paused_for == 600


async def test_backoff_jitter_keeps_at_least_half(clock: FakeClock) -> None:
    shared: RateLimiter = limiter(clock, jitter=0.0)

    assert [shared.rate_limited(strikes=n) for n in range(1, 4)] == [2.5, 5, 10]


async def test_backoff_does_not_overflow(clock: FakeClock) -> None:
    shared: RateLimiter = limiter(clock)

    assert shared.rate_limited(strikes=5000) == 40
    assert shared.backoff(0) == 5


async def test_longer_pause_is_not_shortened(clock: FakeClock) -> None:
    shared: RateLimiter = limiter(clock)

    shared.rate_limited(60)
    shared.rate_limited(5)

    assert shared.paused_for == 60


async def test_claim_skips_floor_but_honours_backoff(clock: FakeClock) -> None:
    shared: RateLimiter = limiter(clock, min_interval=10)

    await shared.acquire()
    await shared.acquire_claim()

    assert clock.now == 0

    shared.rate_limited(7)

    await shared.acquire_claim()

    assert clock.now == 7


async def test_claim_pushes_back_the_next_query(clock: FakeClock) -> None:
    shared: RateLimiter = limiter(clock, min_interval=10)

    await shared.acquire()

    clock.now = 9

    await shared.acquire_claim()
    await shared.acquire()

    assert clock.now == 19


async def test_pause_during_wait_is_honoured(clock: FakeClock) -> None:
    shared: RateLimiter = limiter(clock, min_interval=10)

    await shared.acquire()

    waiter: asyncio.Task[None] = asyncio.create_task(shared.acquire())

    await asyncio.sleep(0)

    shared.rate_limited(50)

    await waiter

    assert clock.now >= 50


def test_rate_limited_exception_message() -> None:
    assert str(RateLimited()) == "rate limited"
    assert RateLimited(2.5).retry_after == 2.5
    assert str(RateLimited(2.5)) == "rate limited; retry after 2.5s"


def test_try_acquire_takes_only_a_free_slot(clock: FakeClock) -> None:
    own: RateLimiter = limiter(clock, min_interval=60)

    assert own.try_acquire()
    assert not own.try_acquire()

    clock.now = 60

    assert own.try_acquire()


def test_try_acquire_never_waits_out_a_pause(clock: FakeClock) -> None:
    own: RateLimiter = limiter(clock, min_interval=0)

    own.rate_limited(30)

    assert not own.try_acquire()
    assert clock.sleeps == []

    clock.now = 30

    assert own.try_acquire()
