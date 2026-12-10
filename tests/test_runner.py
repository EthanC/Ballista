"""InstanceRunner behaviour: transitions, claiming, priority, pacing and isolation."""

import asyncio
from typing import Any

import pytest

from ballista.app import Ballista
from ballista.models import Availability, ClaimOutcome, ClaimResult, Confidence
from ballista.notifier import Event
from ballista.ratelimit import RateLimited, RateLimiter
from ballista.runner import MAX_RATE_LIMIT_RETRIES, InstanceRunner
from ballista.services.base import Service, check
from tests.conftest import (
    FakeClock,
    FakeConfig,
    FakeService,
    RecordingNotifier,
    Script,
    Stop,
    make_instance,
    make_limiter,
    session_factory,
)

A: Availability = Availability.AVAILABLE
U: Availability = Availability.UNAVAILABLE
X: Availability = Availability.UNKNOWN


def runner(
    script: Script,
    clock: FakeClock,
    usernames: list[str],
    *,
    claim: bool = False,
    delay: float = 0,
    run_once: bool = False,
    min_interval: float = 0,
    notifier: RecordingNotifier | None = None,
    service: type[Service[Any]] = FakeService,
    limiter: RateLimiter | None = None,
    check_limiters: dict[str, RateLimiter] | None = None,
    **extra: Any,
) -> InstanceRunner:
    """Build a runner for FakeService on the virtual clock; ``extra`` adds config keys."""
    return InstanceRunner(
        make_instance(usernames, claim=claim, delay=delay, service=service, **extra),
        limiter or make_limiter(clock, min_interval),
        check_limiters=check_limiters,
        run_once=run_once,
        notifier=notifier or RecordingNotifier(script),
        session_factory=session_factory,
        sleep=clock.sleep,
    )


async def run_until_stopped(instance: InstanceRunner) -> None:
    """Run a never-ending instance until the script raises Stop."""
    with pytest.raises(Stop):
        await instance.run()


async def test_notifies_only_on_transition_to_available(
    script: Script, clock: FakeClock
) -> None:
    script.checks["foo"] = [U, A, A, X, A, U, A]
    script.max_checks = 7
    notifier = RecordingNotifier(script)

    await run_until_stopped(runner(script, clock, ["foo"], notifier=notifier))

    assert notifier.events == [
        (Event.AVAILABLE, "foo", None, None),
        (Event.AVAILABLE, "foo", None, None),
    ]
    assert [i for i, call in enumerate(script.calls) if call[0] == "notify"] == [2, 8]


async def test_unknown_first_result_does_not_notify(
    script: Script, clock: FakeClock
) -> None:
    script.checks["foo"] = [X]
    notifier = RecordingNotifier(script)

    await runner(script, clock, ["foo"], run_once=True, notifier=notifier).run()

    assert notifier.events == []


async def test_claims_before_notifying(script: Script, clock: FakeClock) -> None:
    script.checks["foo"] = [A]

    instance: InstanceRunner = runner(script, clock, ["foo"], claim=True)

    await instance.run()

    assert script.calls == [
        ("check", "foo"),
        ("claim", "foo"),
        ("notify", "claimed", "foo"),
    ]
    assert instance.finished
    assert instance.held == "foo"


async def test_claim_drops_it_and_lower_priority_names(
    script: Script, clock: FakeClock
) -> None:
    script.checks = {"a": [U, U, A], "b": [A], "c": [A]}
    notifier = RecordingNotifier(script)
    instance: InstanceRunner = runner(
        script, clock, ["a", "b", "c"], claim=True, notifier=notifier
    )

    await instance.run()

    assert script.calls == [
        ("check", "a"),
        ("check", "b"),
        ("claim", "b"),
        ("notify", "claimed", "b"),
        ("check", "a"),
        ("check", "a"),
        ("claim", "a"),
        ("notify", "claimed", "a"),
    ]
    assert notifier.events[-1] == (Event.CLAIMED, "a", None, "b")
    assert instance.finished
    assert instance.held == "a"


async def test_claim_of_middle_name_keeps_higher_names_active(
    script: Script, clock: FakeClock
) -> None:
    script.checks = {"b": [A]}
    instance: InstanceRunner = runner(
        script, clock, ["a", "b", "c"], claim=True, run_once=True
    )

    await instance.run()

    assert instance.active == ["a"]
    assert not instance.finished
    assert ("check", "c") not in script.calls


async def test_failed_claim_drops_nothing_and_notifies_once_per_window(
    script: Script, clock: FakeClock
) -> None:
    script.checks = {"a": [A, A, U, A], "b": [A]}
    script.claims = {
        "a": [
            ClaimResult(ClaimOutcome.FAILED, "quota"),
            ClaimResult(ClaimOutcome.FAILED, "quota"),
        ]
    }
    script.max_checks = 6
    notifier = RecordingNotifier(script)
    instance: InstanceRunner = runner(
        script, clock, ["a", "b"], claim=True, notifier=notifier
    )

    await run_until_stopped(instance)

    assert script.calls[:4] == [
        ("check", "a"),
        ("claim", "a"),
        ("notify", "claim failed", "a"),
        ("check", "b"),
    ]
    assert [(event, name) for event, name, _, _ in notifier.events] == [
        (Event.CLAIM_FAILED, "a"),
        (Event.CLAIMED, "b"),
        (Event.CLAIM_FAILED, "a"),
    ]
    assert notifier.events[0][2] == "quota"
    assert script.count("claim") == 5
    assert instance.active == ["a"]
    assert instance.held == "b"


async def test_without_claim_order_is_only_check_order(
    script: Script, clock: FakeClock
) -> None:
    script.checks = {"a": [A], "b": [A]}
    notifier = RecordingNotifier(script)
    instance: InstanceRunner = runner(
        script, clock, ["a", "b"], run_once=True, notifier=notifier
    )

    await instance.run()

    assert script.count("claim") == 0
    assert [name for _, name, _, _ in notifier.events] == ["a", "b"]
    assert instance.active == ["a", "b"]


async def test_run_once_makes_a_single_pass(script: Script, clock: FakeClock) -> None:
    await runner(script, clock, ["a", "b", "c"], run_once=True, delay=5).run()

    assert script.calls == [("check", "a"), ("check", "b"), ("check", "c")]
    assert clock.sleeps == [5, 5]


async def test_loop_mode_keeps_cycling(script: Script, clock: FakeClock) -> None:
    script.max_checks = 7

    await run_until_stopped(runner(script, clock, ["a", "b"], delay=1))

    assert [call[1] for call in script.calls] == ["a", "b", "a", "b", "a", "b", "a"]


async def test_delay_pacing(script: Script, clock: FakeClock) -> None:
    script.clock = clock

    await runner(
        script, clock, ["a", "b", "c"], run_once=True, delay=30, min_interval=10
    ).run()

    assert script.check_times == [0, 30, 60]


async def test_service_floor_overrides_shorter_delay(
    script: Script, clock: FakeClock
) -> None:
    script.clock = clock

    await runner(
        script, clock, ["a", "b", "c"], run_once=True, delay=1, min_interval=10
    ).run()

    assert script.check_times == [0, 10, 20]


async def test_rate_limited_check_pauses_and_retries(
    script: Script, clock: FakeClock, logs: list[tuple[str, str]]
) -> None:
    script.checks["foo"] = [RateLimited(45), A]
    notifier = RecordingNotifier(script)

    await runner(script, clock, ["foo"], run_once=True, notifier=notifier).run()

    assert script.calls[:2] == [("check", "foo"), ("check", "foo")]
    assert clock.now == 45
    assert notifier.events == [(Event.AVAILABLE, "foo", None, None)]
    assert any(
        level == "WARNING" and "rate limited by Fake" in message
        for level, message in logs
    )


async def test_persistent_rate_limit_gives_up_as_unknown(
    script: Script, clock: FakeClock
) -> None:
    script.checks["foo"] = [RateLimited(1)]
    notifier = RecordingNotifier(script)

    await runner(script, clock, ["foo", "bar"], run_once=True, notifier=notifier).run()

    assert script.count("check") == MAX_RATE_LIMIT_RETRIES + 1 + 1
    assert notifier.events == []


async def test_rate_limited_claim_is_retried_after_pause(
    script: Script, clock: FakeClock
) -> None:
    script.checks["foo"] = [A]
    script.claims["foo"] = [RateLimited(20), ClaimResult(ClaimOutcome.CLAIMED)]

    instance: InstanceRunner = runner(script, clock, ["foo"], claim=True)

    await instance.run()

    assert script.count("claim") == 2
    assert clock.now == 20
    assert instance.held == "foo"


async def test_check_exception_is_isolated(
    script: Script, clock: FakeClock, logs: list[tuple[str, str]]
) -> None:
    script.checks = {"a": [ValueError("boom")], "b": [A]}
    notifier = RecordingNotifier(script)

    await runner(script, clock, ["a", "b"], run_once=True, notifier=notifier).run()

    assert [name for _, name, _, _ in notifier.events] == ["b"]
    assert any(
        level == "ERROR" and "the lookup check of @a on Fake failed" in message
        for level, message in logs
    )


async def test_claim_exception_counts_as_failed_claim(
    script: Script, clock: FakeClock
) -> None:
    script.checks = {"a": [A]}
    script.claims = {"a": [RuntimeError("login expired")]}
    notifier = RecordingNotifier(script)

    await runner(
        script, clock, ["a"], claim=True, run_once=True, notifier=notifier
    ).run()

    # The service reports the account holds another name, so the claim failed.
    assert script.calls[:3] == [
        ("check", "a"),
        ("claim", "a"),
        ("notify", "claim failed", "a"),
    ]
    assert notifier.events == [
        (Event.CLAIM_FAILED, "a", "RuntimeError: login expired", None)
    ]


async def test_unconfirmed_claim_blocks_lower_priority_claims(
    script: Script, clock: FakeClock
) -> None:
    script.checks = {"b": [A, U], "c": [A]}
    script.claims = {"b": [TimeoutError("read timed out")]}
    script.current = [None]
    notifier = RecordingNotifier(script)
    instance: InstanceRunner = runner(
        script, clock, ["a", "b", "c"], claim=True, run_once=True, notifier=notifier
    )

    await instance.run()

    assert notifier.events == [
        (Event.CLAIM_UNCONFIRMED, "b", "TimeoutError: read timed out", None),
        (Event.AVAILABLE, "c", None, None),
    ]
    assert script.count("claim") == 1
    assert instance.unconfirmed == {"b"}
    assert instance.active == ["a", "b", "c"]
    assert instance.held is None


async def test_unconfirmed_claim_is_settled_when_seen_available_again(
    script: Script, clock: FakeClock
) -> None:
    script.checks = {"b": [A, U, A]}
    script.claims = {
        "b": [TimeoutError("read timed out"), ClaimResult(ClaimOutcome.CLAIMED)]
    }
    script.current = [None]
    script.max_checks = 6
    instance: InstanceRunner = runner(script, clock, ["a", "b"], claim=True)

    await run_until_stopped(instance)

    assert script.count("claim") == 2
    assert instance.unconfirmed == set()
    assert instance.held == "b"
    assert instance.active == ["a"]


async def test_service_confirms_a_claim_that_raised(
    script: Script, clock: FakeClock
) -> None:
    script.checks = {"b": [A]}
    script.claims = {"b": [TimeoutError("read timed out")]}
    script.current = [None, "B"]
    notifier = RecordingNotifier(script)
    instance: InstanceRunner = runner(
        script,
        clock,
        ["a", "b", "c"],
        claim=True,
        run_once=True,
        notifier=notifier,
    )

    await instance.run()

    assert notifier.events == [
        (Event.CLAIMED, "b", "Confirmed after TimeoutError: read timed out", None)
    ]
    assert instance.held == "b"
    assert instance.active == ["a"]


async def test_service_denies_a_claim_that_raised(
    script: Script, clock: FakeClock
) -> None:
    script.checks = {"b": [A, U]}
    script.claims = {"b": [TimeoutError("read timed out")]}
    script.current = ["old"]
    notifier = RecordingNotifier(script)
    instance: InstanceRunner = runner(
        script,
        clock,
        ["a", "b"],
        claim=True,
        run_once=True,
        notifier=notifier,
    )

    await instance.run()

    assert notifier.events == [
        (Event.CLAIM_FAILED, "b", "TimeoutError: read timed out", None)
    ]
    assert instance.unconfirmed == set()
    assert instance.held is None


async def test_unconfirmed_claim_won_by_someone_else_is_settled(
    script: Script, clock: FakeClock
) -> None:
    script.checks = {"b": [A, U], "c": [A]}
    script.claims = {"b": [TimeoutError("read timed out")]}
    script.current = ["fake-account", None, "someone-else"]
    script.max_checks = 7
    notifier = RecordingNotifier(script)
    instance: InstanceRunner = runner(
        script, clock, ["a", "b", "c"], claim=True, notifier=notifier
    )

    await run_until_stopped(instance)

    assert notifier.events == [
        (Event.CLAIM_UNCONFIRMED, "b", "TimeoutError: read timed out", None),
        (Event.AVAILABLE, "c", None, None),
        (Event.CLAIM_FAILED, "b", "Taken by another account", None),
        (Event.CLAIMED, "c", None, None),
    ]
    assert instance.unconfirmed == set()
    assert instance.held == "c"
    assert instance.active == ["a", "b"]


async def test_unconfirmed_claim_confirmed_later(
    script: Script, clock: FakeClock
) -> None:
    script.checks = {"b": [A, U]}
    script.claims = {"b": [TimeoutError("read timed out")]}
    script.current = ["fake-account", None, "b"]
    script.max_checks = 6
    notifier = RecordingNotifier(script)
    instance: InstanceRunner = runner(
        script, clock, ["a", "b", "c"], claim=True, notifier=notifier
    )

    await run_until_stopped(instance)

    assert notifier.events[-1] == (
        Event.CLAIMED,
        "b",
        "Confirmed after an unconfirmed claim",
        None,
    )
    assert instance.held == "b"
    assert instance.active == ["a"]


async def test_run_once_stops_on_permanently_broken_setup(
    script: Script, clock: FakeClock
) -> None:
    script.setups = [RuntimeError("bad credentials")] * 10

    with pytest.raises(RuntimeError, match="bad credentials"):
        await runner(script, clock, ["foo"], run_once=True).run()

    assert script.setup_calls == MAX_RATE_LIMIT_RETRIES + 1
    assert script.count("check") == 0


async def test_held_name_is_restored_at_startup(
    script: Script, clock: FakeClock
) -> None:
    script.checks = {"c": [A]}
    script.current = ["B"]
    instance: InstanceRunner = runner(
        script,
        clock,
        ["a", "b", "c"],
        claim=True,
        run_once=True,
    )

    await instance.run()

    assert script.calls == [("check", "a")]
    assert instance.held == "b"
    assert instance.active == ["a"]


async def test_setup_is_retried_until_it_succeeds(
    script: Script, clock: FakeClock, logs: list[tuple[str, str]]
) -> None:
    script.setups = [RateLimited(30), RuntimeError("dns blip")]
    script.max_checks = 1

    await run_until_stopped(runner(script, clock, ["foo"]))

    assert script.setup_calls == 3
    assert clock.now == 30 + 10
    assert script.count("check") == 1
    assert any(
        level == "ERROR" and "failed to set up Fake; retrying in 10.0s" in message
        for level, message in logs
    )


async def test_backoff_is_not_reset_by_another_instance(
    script: Script, clock: FakeClock, logs: list[tuple[str, str]]
) -> None:
    script.checks = {"a": [RateLimited()]}
    shared: RateLimiter = make_limiter(clock)
    limited: InstanceRunner = runner(script, clock, ["a"], limiter=shared)
    healthy: InstanceRunner = runner(script, clock, ["b"], limiter=shared)
    service: Service[Any] = limited.instance.service(
        limited.instance.config, session_factory()
    )

    assert (await limited._evaluate(service, "a")).availability is X
    assert (await healthy._evaluate(service, "b")).availability is U
    assert (await limited._evaluate(service, "a")).availability is X

    pauses: list[str] = [
        message.split("pausing Fake for ")[1].split(",")[0]
        for level, message in logs
        if level == "WARNING"
    ]

    assert pauses == ["5.0s", "10.0s", "20.0s", "40.0s", "80.0s", "160.0s"][:4] + [
        "80.0s",
        "160.0s",
        "320.0s",
        "640.0s",
    ]


async def test_notifier_failure_does_not_stop_the_loop(
    script: Script, clock: FakeClock, logs: list[tuple[str, str]]
) -> None:
    script.checks = {"a": [A], "b": [A]}
    notifier = RecordingNotifier(script, fail=True)

    await runner(script, clock, ["a", "b"], run_once=True, notifier=notifier).run()

    assert script.count("check") == 2
    assert sum(level == "ERROR" for level, _ in logs) == 2


async def test_crashed_instance_does_not_stop_others(
    script: Script, clock: FakeClock, logs: list[tuple[str, str]]
) -> None:
    class Broken(FakeService):
        slug = "broken"

        async def setup(self) -> None:
            raise RuntimeError("login failed")

    healthy: InstanceRunner = runner(script, clock, ["ok"], run_once=True)
    broken: InstanceRunner = InstanceRunner(
        make_instance(["x"], service=Broken, label="broken#1"),
        make_limiter(clock),
        run_once=True,
        notifier=RecordingNotifier(script),
        session_factory=session_factory,
        sleep=clock.sleep,
    )

    async with asyncio.TaskGroup() as group:
        crashed = group.create_task(Ballista._guard(broken))
        survived = group.create_task(Ballista._guard(healthy))

    assert crashed.result() is False
    assert survived.result() is True
    assert script.calls == [("check", "ok")]
    assert any(
        level == "ERROR"
        and message.startswith("broken#1: stopped after an unexpected error")
        for level, message in logs
    )


@pytest.fixture
def tiered(script: Script) -> type[Service[FakeConfig]]:
    """A claiming service with a RELIABLE ``api`` check (its own 60s floor when given
    a check limiter) and a WEAK ``page`` check, scripted as ``api:<name>`` and
    ``page:<name>``. It claims straight away and cannot say which name it holds."""

    class Tiered(Service[FakeConfig]):
        slug = "tiered"
        name = "Tiered"
        min_interval = 0
        config_model = FakeConfig

        @check(Confidence.RELIABLE, min_interval=60)
        async def api(self, username: str) -> Availability:
            return script.check(f"api:{username}")

        @check(Confidence.WEAK)
        async def page(self, username: str) -> Availability:
            return script.check(f"page:{username}")

        async def claim(self, username: str) -> ClaimResult:
            return script.claim(username)

        async def current_username(self) -> str | None:
            return None

    return Tiered


def checked(script: Script) -> list[str]:
    """The checks the script recorded, in order."""
    return [call[1] for call in script.calls if call[0] == "check"]


async def test_reliable_available_notifies_at_once(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    script.checks = {"api:foo": [A], "page:foo": [A]}
    notifier = RecordingNotifier(script)

    await runner(
        script, clock, ["foo"], run_once=True, notifier=notifier, service=tiered
    ).run()

    assert checked(script) == ["api:foo", "page:foo"]
    assert notifier.events == [(Event.AVAILABLE, "foo", None, None)]
    assert notifier.low_confidence == []


async def test_any_unavailable_vetoes_and_stops_the_checks(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    script.checks = {"api:a": [A], "page:a": [U], "api:b": [U]}
    notifier = RecordingNotifier(script)

    await runner(
        script, clock, ["a", "b"], run_once=True, notifier=notifier, service=tiered
    ).run()

    assert checked(script) == ["api:a", "page:a", "api:b"]
    assert notifier.events == []


async def test_weak_results_need_confirmations_in_a_row(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    # Cycles: streak 1, unknown (kept), 2, unavailable (reset), 1, 2, 3 -> notify,
    # then still available.
    script.checks = {"api:foo": [X], "page:foo": [A, X, A, U, A, A, A, A]}
    script.max_checks = 16
    notifier = RecordingNotifier(script)

    await run_until_stopped(
        runner(script, clock, ["foo"], notifier=notifier, service=tiered)
    )

    assert notifier.events == [(Event.AVAILABLE, "foo", None, None)]
    assert notifier.low_confidence == ["foo"]
    assert [i // 2 for i, call in enumerate(script.calls) if call[0] == "notify"] == [7]


async def test_reliable_result_during_a_streak_notifies_unmarked(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    script.checks = {"api:foo": [X, A], "page:foo": [A]}
    script.max_checks = 6
    notifier = RecordingNotifier(script)

    await run_until_stopped(
        runner(script, clock, ["foo"], notifier=notifier, service=tiered)
    )

    assert notifier.events == [(Event.AVAILABLE, "foo", None, None)]
    assert notifier.low_confidence == []


async def test_confirmations_key(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    script.checks = {"api:foo": [X], "page:foo": [A]}
    notifier = RecordingNotifier(script)

    await runner(
        script,
        clock,
        ["foo"],
        run_once=True,
        notifier=notifier,
        service=tiered,
        confirmations=1,
    ).run()

    assert notifier.low_confidence == ["foo"]
    assert script.count("check") == 2


async def test_run_once_confirms_weak_results_by_rechecking(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    script.checks = {"api:a": [X], "page:a": [A]}
    notifier = RecordingNotifier(script)

    await runner(
        script,
        clock,
        ["a", "b"],
        run_once=True,
        delay=5,
        notifier=notifier,
        service=tiered,
    ).run()

    assert checked(script) == [
        *["api:a", "page:a"] * 3,
        "api:b",
    ]
    assert clock.sleeps == [5, 5, 5]
    assert notifier.low_confidence == ["a"]


async def test_run_once_stops_confirming_at_an_unknown_result(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    script.checks = {"api:foo": [X], "page:foo": [A, X]}
    notifier = RecordingNotifier(script)

    await runner(
        script, clock, ["foo"], run_once=True, notifier=notifier, service=tiered
    ).run()

    assert script.count("check") == 4
    assert notifier.events == []


async def test_check_with_its_own_limiter_is_skipped_without_a_free_slot(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    await runner(
        script,
        clock,
        ["a", "b"],
        run_once=True,
        service=tiered,
        check_limiters={"api": make_limiter(clock, 60)},
    ).run()

    assert checked(script) == ["api:a", "page:b"]
    assert clock.now == 0


async def test_rate_limit_on_its_own_limiter_pauses_only_that_check(
    script: Script,
    clock: FakeClock,
    tiered: type[Service[Any]],
    logs: list[tuple[str, str]],
) -> None:
    script.checks = {"api:a": [RateLimited(600)]}
    own: RateLimiter = make_limiter(clock, 0)

    await runner(
        script,
        clock,
        ["a", "b"],
        run_once=True,
        service=tiered,
        check_limiters={"api": own},
    ).run()

    assert checked(script) == ["api:a", "page:a", "page:b"]
    assert clock.now == 0
    assert own.paused_for == 600
    assert any(
        level == "WARNING"
        and "pausing Tiered's api check for 600.0s, skipping that check until then"
        in message
        for level, message in logs
    )


async def test_check_requiring_an_unset_field_does_not_run(
    script: Script, clock: FakeClock
) -> None:
    class Keyed(Service[FakeConfig]):
        slug = "keyed"
        name = "Keyed"
        min_interval = 0
        config_model = FakeConfig

        @check(Confidence.RELIABLE, requires="token")
        async def api(self, username: str) -> Availability:
            return script.check(f"api:{username}")

        @check(Confidence.WEAK)
        async def page(self, username: str) -> Availability:
            return script.check(f"page:{username}")

    await runner(script, clock, ["a"], run_once=True, service=Keyed).run()
    await runner(
        script, clock, ["b"], run_once=True, service=Keyed, token="secret"
    ).run()

    assert checked(script) == ["page:a", "api:b"]


async def test_claim_first_claims_without_checking(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    script.claims = {"a": [ClaimResult(ClaimOutcome.UNAVAILABLE)]}
    notifier = RecordingNotifier(script)
    instance: InstanceRunner = runner(
        script,
        clock,
        ["a", "b", "c"],
        claim=True,
        run_once=True,
        notifier=notifier,
        service=tiered,
    )

    await instance.run()

    assert script.calls == [
        ("claim", "a"),
        ("claim", "b"),
        ("notify", "claimed", "b"),
    ]
    assert instance.active == ["a"]
    assert instance.held == "b"


async def test_failed_claims_notify_once_per_run_of_failures(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    failed: ClaimResult = ClaimResult(ClaimOutcome.FAILED, "quota")
    script.claims = {
        "a": [failed, failed, ClaimResult(ClaimOutcome.UNAVAILABLE), failed, Stop()]
    }
    notifier = RecordingNotifier(script)

    with pytest.raises(Stop):
        await runner(
            script, clock, ["a"], claim=True, notifier=notifier, service=tiered
        ).run()

    assert notifier.events == [
        (Event.CLAIM_FAILED, "a", "quota", None),
        (Event.CLAIM_FAILED, "a", "quota", None),
    ]
    assert script.count("claim") == 5


async def test_blind_claims_are_paced_by_the_floor(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    script.claims = {
        name: [ClaimResult(ClaimOutcome.UNAVAILABLE)] for name in ("a", "b", "c")
    }

    await runner(
        script,
        clock,
        ["a", "b", "c"],
        claim=True,
        run_once=True,
        min_interval=10,
        service=tiered,
    ).run()

    # The startup account lookup takes the slot at 0; the claims follow at 10s steps.
    assert clock.now == 30


async def test_exhausted_rate_limits_on_a_claim_change_nothing(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    script.claims = {"a": [RateLimited(5)]}
    notifier = RecordingNotifier(script)
    instance: InstanceRunner = runner(
        script,
        clock,
        ["a"],
        claim=True,
        run_once=True,
        notifier=notifier,
        service=tiered,
    )

    await instance.run()

    assert script.count("claim") == MAX_RATE_LIMIT_RETRIES + 1
    assert notifier.events == []
    assert instance.active == ["a"]


async def test_instance_overrides_the_services_check_before_claim(
    script: Script, clock: FakeClock
) -> None:
    instance: InstanceRunner = runner(
        script, clock, ["a"], claim=True, run_once=True, check_before_claim=False
    )

    await instance.run()

    assert script.calls == [("claim", "a"), ("notify", "claimed", "a")]


async def test_check_first_claims_on_the_first_check_alone(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    script.checks = {"api:a": [A], "page:a": [U]}

    await runner(
        script,
        clock,
        ["a"],
        claim=True,
        run_once=True,
        service=tiered,
        check_before_claim=True,
    ).run()

    assert script.calls == [
        ("check", "api:a"),
        ("claim", "a"),
        ("notify", "claimed", "a"),
    ]


async def test_check_first_uses_the_next_check_when_the_first_is_skipped(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    script.checks = {"page:b": [A]}

    await runner(
        script,
        clock,
        ["a", "b"],
        claim=True,
        run_once=True,
        service=tiered,
        check_before_claim=True,
        check_limiters={"api": make_limiter(clock, 60)},
    ).run()

    assert script.calls == [
        ("check", "api:a"),
        ("check", "page:b"),
        ("claim", "b"),
        ("notify", "claimed", "b"),
    ]


async def test_unavailable_claim_after_an_available_check_is_a_false_positive(
    script: Script,
    clock: FakeClock,
    tiered: type[Service[Any]],
    logs: list[tuple[str, str]],
) -> None:
    script.checks = {"api:a": [A]}
    script.claims = {"a": [ClaimResult(ClaimOutcome.UNAVAILABLE)]}
    notifier = RecordingNotifier(script)

    await runner(
        script,
        clock,
        ["a"],
        claim=True,
        run_once=True,
        notifier=notifier,
        service=tiered,
        check_before_claim=True,
    ).run()

    assert notifier.events == []
    assert (
        "INFO",
        "fake#1: @a looked available on Tiered, but the claim says it is not",
    ) in logs


async def test_blocked_names_are_checked_and_notified_in_claim_first_mode(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    script.claims = {"a": [TimeoutError("read timed out")]}
    script.checks = {"api:b": [A], "page:b": [A]}
    notifier = RecordingNotifier(script)
    instance: InstanceRunner = runner(
        script,
        clock,
        ["a", "b"],
        claim=True,
        run_once=True,
        notifier=notifier,
        service=tiered,
    )

    await instance.run()

    assert script.calls == [
        ("claim", "a"),
        ("check", "api:a"),
        ("notify", "claim unconfirmed", "a"),
        ("check", "api:b"),
        ("check", "page:b"),
        ("notify", "available", "b"),
    ]
    assert instance.unconfirmed == {"a"}


async def test_names_take_turns_at_a_check_with_its_own_limiter(
    script: Script, clock: FakeClock, tiered: type[Service[Any]]
) -> None:
    # The cycle (2 x 30s) is in step with the 60s floor: without turns, the slot
    # would free up exactly when "a" comes round, every time.
    script.max_checks = 8

    await run_until_stopped(
        runner(
            script,
            clock,
            ["a", "b"],
            delay=30,
            service=tiered,
            check_limiters={"api": make_limiter(clock, 60)},
        )
    )

    assert checked(script) == [
        "api:a",
        "page:b",
        "page:a",
        "api:b",
        "page:a",
        "page:b",
        "api:a",
        "page:b",
    ]


async def test_check_disabled_in_setup_does_not_run(
    script: Script, clock: FakeClock, logs: list[tuple[str, str]]
) -> None:
    class Keyed(Service):
        slug = "keyed"
        name = "Keyed"
        min_interval = 0

        async def setup(self) -> None:
            self.disable_check("api", "key rejected")

        @check(Confidence.RELIABLE)
        async def api(self, username: str) -> Availability:
            return script.check(f"api:{username}")

        @check(Confidence.WEAK)
        async def page(self, username: str) -> Availability:
            return script.check(f"page:{username}")

    await runner(script, clock, ["a"], run_once=True, service=Keyed).run()

    assert checked(script) == ["page:a"]
    assert ("ERROR", "fake#1: Keyed's api check is disabled: key rejected") in logs


async def test_repeat_claim_settled_as_failed_unblocks_lower_names(
    script: Script, clock: FakeClock
) -> None:
    # Startup and the first settling cannot name the account's username; the
    # second settling can, and it is not "a".
    script.current = [None, None, "other"]
    script.claims = {
        "a": [TimeoutError("read timed out"), TimeoutError("read timed out"), Stop()]
    }
    notifier = RecordingNotifier(script)
    instance: InstanceRunner = runner(
        script,
        clock,
        ["a", "b"],
        claim=True,
        notifier=notifier,
        check_before_claim=False,
    )

    with pytest.raises(Stop):
        await instance.run()

    assert [(event, name) for event, name, _, _ in notifier.events] == [
        (Event.CLAIM_UNCONFIRMED, "a"),
        (Event.CLAIM_FAILED, "a"),
        (Event.CLAIMED, "b"),
    ]
    assert instance.unconfirmed == set()
    assert instance.held == "b"


async def test_startup_username_lookup_is_retried_until_it_answers(
    script: Script, clock: FakeClock, logs: list[tuple[str, str]]
) -> None:
    script.current = [RateLimited(30), ConnectionError("dns"), "b"]
    script.checks = {"c": [A]}
    instance: InstanceRunner = runner(
        script, clock, ["a", "b", "c"], claim=True, run_once=True
    )

    await instance.run()

    assert script.current_calls == 3
    assert instance.held == "b"
    assert instance.active == ["a"]
    assert script.count("claim") == 0
    assert any(
        level == "ERROR"
        and "failed to read the current username on Fake; retrying in 10.0s" in message
        for level, message in logs
    )


async def test_run_once_stops_when_the_startup_username_lookup_keeps_failing(
    script: Script, clock: FakeClock
) -> None:
    script.current = [ConnectionError("dns")]
    script.checks = {"a": [A]}
    instance: InstanceRunner = runner(script, clock, ["a"], claim=True, run_once=True)

    with pytest.raises(ConnectionError):
        await instance.run()

    assert script.current_calls == MAX_RATE_LIMIT_RETRIES + 1
    assert script.count("claim") == 0
