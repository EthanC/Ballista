"""Shared fixtures: a scriptable FakeService, a fake clock, log capture, a recording
notifier and stub HTTP sessions for service tests."""

import asyncio
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

import pytest
from loguru import logger
from niquests import AsyncSession, Response

from ballista.config import Instance, InstanceConfig, parse_config
from ballista.models import Availability, ClaimOutcome, ClaimResult, Confidence
from ballista.notifier import Event, Notifier
from ballista.ratelimit import RateLimiter
from ballista.services import base, discover, registry
from ballista.services.base import Service, check

# Register the shipped services before any test snapshots the registry. A module
# first imported inside a test would be unregistered after it and, being cached,
# never registered again by a later discover().
discover()


class Stop(BaseException):
    """Raised by the fake service to end a never-ending run; escapes the runner's handlers."""


type CheckStep = Availability | BaseException
type ClaimStep = ClaimResult | BaseException


@dataclass
class Script:
    """Scripted behaviour for FakeService, shared by every FakeService instance.

    Each username maps to a sequence of outcomes; the last one repeats once the
    sequence is exhausted. Usernames without a script are UNAVAILABLE and claims
    without a script succeed. ``setups`` are consumed one per ``setup()`` call
    (then it succeeds). ``current`` scripts ``current_username()``; once it is
    empty, ``account`` (a name outside every test's usernames) is returned.
    """

    checks: dict[str, list[CheckStep]] = field(default_factory=dict)
    claims: dict[str, list[ClaimStep]] = field(default_factory=dict)
    setups: list[BaseException | None] = field(default_factory=list)
    current: list[str | None | BaseException] = field(default_factory=list)
    account: str = "fake-account"
    current_calls: int = 0
    setup_calls: int = 0
    calls: list[tuple[str, ...]] = field(default_factory=list)
    max_checks: int | None = None
    clock: Callable[[], float] | None = None
    check_times: list[float] = field(default_factory=list)

    def check(self, username: str) -> Availability:
        """Record a check and return (or raise) the next scripted outcome."""
        if self.max_checks is not None and self.count("check") >= self.max_checks:
            raise Stop

        self.calls.append(("check", username))

        if self.clock is not None:
            self.check_times.append(self.clock())

        return _next(self.checks.get(username), Availability.UNAVAILABLE)

    def claim(self, username: str) -> ClaimResult:
        """Record a claim and return (or raise) the next scripted outcome."""
        self.calls.append(("claim", username))

        return _next(self.claims.get(username), ClaimResult(ClaimOutcome.CLAIMED))

    def count(self, kind: str) -> int:
        """Number of recorded calls of ``kind``."""
        return sum(1 for call in self.calls if call[0] == kind)


def _next[T](steps: list[T | BaseException] | None, default: T) -> T:
    """Pop the next step (keeping the last), raising it if it is an exception."""
    if not steps:
        return default

    step: T | BaseException = steps.pop(0) if len(steps) > 1 else steps[0]

    if isinstance(step, BaseException):
        raise step

    return step


class FakeConfig(InstanceConfig):
    """Config model with a service-specific key."""

    token: str | None = None


class FakeService(Service[FakeConfig]):
    """Scriptable service with claim support and one RELIABLE check.

    Checks before claiming by default, so a claim follows an ``AVAILABLE`` check;
    instances override that with ``check_before_claim = false``.
    """

    slug = "fake"
    name = "Fake"
    min_interval = 1.0
    color = "5865F2"
    config_model = FakeConfig
    check_before_claim = True

    script: ClassVar[Script] = Script()

    async def setup(self) -> None:
        """Raise the next scripted setup failure, if any."""
        self.script.setup_calls += 1

        if self.script.setups and (step := self.script.setups.pop(0)) is not None:
            raise step

    @check(Confidence.RELIABLE)
    async def lookup(self, username: str) -> Availability:
        """Return the next scripted availability."""
        return self.script.check(username)

    async def claim(self, username: str) -> ClaimResult:
        """Return the next scripted claim result."""
        return self.script.claim(username)

    async def current_username(self) -> str | None:
        """Return the next scripted current username, or the account's own name."""
        self.script.current_calls += 1

        return _next(self.script.current, self.script.account)

    def profile_url(self, username: str) -> str | None:
        """Link to a fake profile page."""
        return f"https://fake.example/{username}"


class NoClaimService(Service):
    """Service without claim support."""

    slug = "noclaim"
    name = "No Claim"
    min_interval = 10.0

    @check(Confidence.WEAK)
    async def profile(self, username: str) -> Availability:
        """Everything is taken."""
        return Availability.UNAVAILABLE


class FakeClock:
    """Virtual monotonic clock; ``sleep`` advances it instantly."""

    def __init__(self) -> None:
        """Start at t=0 with no recorded sleeps."""
        self.now: float = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        """Return the current virtual time."""
        return self.now

    async def sleep(self, seconds: float) -> None:
        """Advance virtual time and yield to the event loop."""
        self.sleeps.append(seconds)
        self.now += max(0.0, seconds)

        await asyncio.sleep(0)


class RecordingNotifier(Notifier):
    """Notifier that records events into the script's call log instead of sending."""

    def __init__(self, script: Script, *, fail: bool = False) -> None:
        """Record into ``script.calls``; raise on every send when ``fail`` is set."""
        super().__init__([], "test")

        self.script: Script = script
        self.fail: bool = fail
        self.events: list[tuple[Event, str, str | None, str | None]] = []
        self.low_confidence: list[str] = []
        """Usernames of the AVAILABLE events sent marked low confidence, in order."""

    async def send(
        self,
        event: Event,
        service: Service[Any],
        username: str,
        *,
        detail: str | None = None,
        replaced: str | None = None,
        low_confidence: bool = False,
    ) -> None:
        """Record the event (and optionally fail)."""
        self.script.calls.append(("notify", str(event), username))
        self.events.append((event, username, detail, replaced))

        if low_confidence:
            self.low_confidence.append(username)

        if self.fail:
            raise RuntimeError("notifier down")


@pytest.fixture(autouse=True)
def isolated_registry() -> Iterator[None]:
    """Undo service registrations made by a test."""
    snapshot: dict[str, type[Service[Any]]] = dict(base._registry)

    yield

    base._registry.clear()
    base._registry.update(snapshot)


@pytest.fixture
def script() -> Script:
    """A fresh FakeService script."""
    FakeService.script = Script()

    return FakeService.script


@pytest.fixture
def clock() -> FakeClock:
    """A virtual clock starting at t=0."""
    return FakeClock()


@pytest.fixture
def logs() -> Iterator[list[tuple[str, str]]]:
    """Capture Loguru records as (level, message) pairs."""
    records: list[tuple[str, str]] = []
    handler: int = logger.add(
        lambda message: records.append(
            (message.record["level"].name, message.record["message"])
        ),
        level="TRACE",
    )

    yield records

    logger.remove(handler)


def make_instance(
    usernames: Sequence[str],
    *,
    claim: bool = False,
    delay: float = 0,
    service: type[Service[Any]] = FakeService,
    label: str = "fake#1",
    **extra: Any,
) -> Instance:
    """Build a validated instance for ``service``."""
    config: InstanceConfig = service.config_model.model_validate(
        {"usernames": list(usernames), "claim": claim, "delay": delay, **extra}
    )

    return Instance(service, config, label, "services.fake[0]")


def make_limiter(clock: FakeClock, min_interval: float = 0.0) -> RateLimiter:
    """A limiter on the virtual clock with deterministic (maximum) jitter."""
    return RateLimiter(min_interval, clock=clock, sleep=clock.sleep, jitter=lambda: 1.0)


def session_factory() -> AsyncSession:
    """A real but unused session; FakeService makes no requests."""
    return AsyncSession()


@dataclass(frozen=True, slots=True)
class Sent:
    """One request a service made through a stub session."""

    method: str
    url: str
    params: object
    allow_redirects: object
    headers: object = field(default=None, compare=False)
    """Request headers passed by the service (not compared, so most tests omit them)."""


def http_response(
    status: int, headers: Mapping[str, str] | None = None, body: bytes = b""
) -> Response:
    """A response with ``status``, ``headers`` and ``body``, already read."""
    response: Response = Response()

    response.status_code = status
    response.headers.update(headers or {})
    response._content = body

    return response


def stub_service[S: Service[Any]](
    service: type[S],
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
    *,
    config: Mapping[str, Any] | None = None,
) -> tuple[S, list[Sent]]:
    """An instance of ``service`` whose session answers every request with
    ``status``, ``headers`` and ``body`` instead of touching the network, and the
    requests it sent. ``config`` adds service-specific config keys."""
    session: AsyncSession = AsyncSession()
    sent: list[Sent] = []

    async def request(method: str, url: str, **kwargs: Any) -> Response:
        sent.append(
            Sent(
                method,
                url,
                kwargs.get("params"),
                kwargs.get("allow_redirects"),
                kwargs.get("headers"),
            )
        )

        return http_response(status, headers, body)

    monkeypatch.setattr(session, "request", request)

    validated: InstanceConfig = service.config_model.model_validate(
        {"usernames": ["placeholder"], "delay": 0, **(config or {})}
    )

    return service(validated, session), sent


def username_errors(slug: str, username: str) -> list[str]:
    """Errors logged at startup about ``username``, in one ``slug`` instance that
    watches only it (an invalid name is logged and left out)."""
    logged: list[str] = []
    handler: int = logger.add(
        lambda message: logged.append(message.record["message"]), level="ERROR"
    )

    try:
        parse_config(
            {"services": {slug: {"usernames": [username], "delay": 60}}}, registry()
        )
    finally:
        logger.remove(handler)

    return [line for line in logged if line.startswith(f"services.{slug}.usernames[")]
