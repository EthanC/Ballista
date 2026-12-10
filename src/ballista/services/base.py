"""The Service base class that every service module subclasses."""

import inspect
import re
import time
from abc import ABC
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from itertools import pairwise
from math import isfinite
from typing import Any, ClassVar

from niquests import AsyncSession, Response

from ballista.config import InstanceConfig
from ballista.models import Availability, ClaimResult, Confidence

type CheckFunction = Callable[[Any, str], Awaitable[Availability]]
"""A check method: ``async def name(self, username: str) -> Availability``."""


@dataclass(frozen=True, slots=True)
class Check:
    """One way a service checks a username, declared with ``@check``."""

    name: str
    """The method's name, shown in logs."""

    confidence: Confidence
    """How far an ``AVAILABLE`` answer from this check can be trusted on its own."""

    min_interval: float | None
    """The check's own rate-limit floor, in seconds, or None to share the service's.

    A check with its own floor gets its own limiter (shared by every instance of the
    service): its rate limits pause only it, and while it is paused or its slot is
    not free the runner skips it instead of waiting.
    """

    requires: str | None
    """Config field that must be set (not None) for the check to run, e.g. a
    credential; None when the check always runs."""

    function: CheckFunction
    """The method itself, called as ``function(service, username)``."""


@dataclass(frozen=True, slots=True)
class _Declaration:
    """What ``@check`` recorded about a method, until its class is created."""

    confidence: Confidence
    min_interval: float | None
    requires: str | None


_declared: dict[CheckFunction, _Declaration] = {}
_registry: dict[str, type[Service[Any]]] = {}


def check[F: CheckFunction](
    confidence: Confidence,
    *,
    min_interval: float | None = None,
    requires: str | None = None,
) -> Callable[[F], F]:
    """Declare a ``Service`` method as one of the service's availability checks.

    Declare checks most reliable first: the runner runs them in that order. The
    method stays an ordinary method.

    Args:
        confidence: ``RELIABLE`` for a structured API answer, ``WEAK`` for a status
            code or a scraped page.
        min_interval: The check's own rate-limit floor, for an endpoint limited
            far harder than the rest of the service. None shares the service's.
        requires: Name of a config field (usually a credential) that must be set
            for the check to run on an instance.

    Raises:
        TypeError: An argument is invalid.
    """
    if not isinstance(confidence, Confidence):
        raise TypeError(f"@check confidence must be a Confidence, not {confidence!r}")

    if min_interval is not None and (
        isinstance(min_interval, bool)
        or not isinstance(min_interval, int | float)
        or min_interval < 0
    ):
        raise TypeError(
            f"@check min_interval must be a non-negative number, not {min_interval!r}"
        )

    def decorate(function: F) -> F:
        # Test a copy: narrowing ``function`` itself would lose its type F.
        target: object = function

        if not inspect.iscoroutinefunction(target):
            raise TypeError(
                f"@check method {getattr(target, '__qualname__', target)!s} "
                "must be an async function"
            )

        _declared[function] = _Declaration(confidence, min_interval, requires)

        return function

    return decorate


class Service[C: InstanceConfig = InstanceConfig](ABC):
    """Check (and optionally claim) usernames on one external service.

    Concrete subclasses register themselves by ``slug`` when their module is imported.
    One instance is created per configured instance, each with its own HTTP session.

    Subclasses must define ``slug``, ``name``, ``min_interval`` and at least one
    ``@check`` method. Override ``claim()`` to support claiming, together with
    ``current_username()``; ``supports_claim`` is derived from that override.
    Raise ``RateLimited`` from a check or ``claim()`` when the service pushes back;
    never sleep and retry inside a service.
    """

    slug: ClassVar[str]
    """Key under ``[services]`` in config.toml, e.g. ``"x"``."""

    name: ClassVar[str]
    """Display name, e.g. ``"X"``."""

    min_interval: ClassVar[float]
    """Rate-limit floor: minimum seconds between queries, shared by all instances.

    Applies to every check without its own ``min_interval``, and to claims and
    account lookups.
    """

    color: ClassVar[str | None] = None
    """Notification accent color as a hex string, e.g. ``"1D9BF0"``."""

    icon_url: ClassVar[str | None] = None
    """Service icon shown in notifications."""

    config_model: ClassVar[type[InstanceConfig]] = InstanceConfig
    """Pydantic model each instance's config.toml entry is validated against."""

    username_pattern: ClassVar[re.Pattern[str] | None] = None
    """Format a registrable username must fully match, or None to accept any.

    Configured usernames that do not match are logged as errors at startup and left
    out until the next start, so a name the service could never register is not
    reported available when it answers "not found".
    """

    username_rule: ClassVar[str | None] = None
    """``username_pattern`` in words, shown in the startup error log, e.g.
    ``"1-39 letters, digits or single hyphens"``."""

    check_before_claim: ClassVar[bool] = False
    """Check a name before claiming it, instead of claiming blindly.

    Set it only when a blind claim is costly (a rejected attempt counts against a
    change quota, repeated rejections lock the account, or the claim endpoint is
    limited far harder than the checks), with a comment saying why. Instances can
    override it with their ``check_before_claim`` key.
    """

    checks: ClassVar[tuple[Check, ...]] = ()
    """The service's ``@check`` methods, most reliable first. Set automatically."""

    supports_claim: ClassVar[bool] = False
    """True when the subclass overrides ``claim()``. Set automatically."""

    def __init__(self, config: C, session: AsyncSession) -> None:
        """Bind the service to one instance's configuration and HTTP session."""
        self.config: C = config
        self.session: AsyncSession = session
        self.disabled_checks: dict[str, str] = {}
        """Checks this instance turned off in ``setup()``, with the reason for each."""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Validate and register concrete subclasses by slug."""
        super().__init_subclass__(**kwargs)

        checks: tuple[Check, ...] = _collect_checks(cls)

        # An intermediate base (shared checks or helpers) defines none of these.
        if _is_abstract(cls) or not any(
            hasattr(cls, attribute) for attribute in ("slug", "name", "min_interval")
        ):
            return

        missing: list[str] = [
            attribute
            for attribute in ("slug", "name", "min_interval")
            if not hasattr(cls, attribute)
        ]

        if missing:
            raise TypeError(
                f"Service {cls.__qualname__} must define: {', '.join(missing)}"
            )

        if not isinstance(cls.slug, str) or not cls.slug:
            raise TypeError(
                f"Service {cls.__qualname__}.slug must be a non-empty string"
            )

        if isinstance(cls.min_interval, bool) or not isinstance(
            cls.min_interval, int | float
        ):
            raise TypeError(f"Service {cls.__qualname__}.min_interval must be a number")

        if cls.min_interval < 0:
            raise TypeError(
                f"Service {cls.__qualname__}.min_interval must not be negative"
            )

        if not (
            isinstance(cls.config_model, type)
            and issubclass(cls.config_model, InstanceConfig)
        ):
            raise TypeError(
                f"Service {cls.__qualname__}.config_model must subclass InstanceConfig"
            )

        if cls.username_pattern is not None and not isinstance(
            cls.username_pattern, re.Pattern
        ):
            raise TypeError(
                f"Service {cls.__qualname__}.username_pattern must be a compiled "
                "regular expression"
            )

        if not isinstance(cls.check_before_claim, bool):
            raise TypeError(
                f"Service {cls.__qualname__}.check_before_claim must be a bool"
            )

        _validate_checks(cls, checks)

        if (existing := _registry.get(cls.slug)) is not None:
            raise TypeError(
                f"Service slug '{cls.slug}' is used by both "
                f"{existing.__module__}.{existing.__qualname__} and {cls.__module__}.{cls.__qualname__}"
            )

        cls.checks = checks
        cls.supports_claim = cls.claim is not Service.claim

        if cls.supports_claim and cls.current_username is Service.current_username:
            raise TypeError(
                f"Service {cls.__qualname__} overrides claim() and must also "
                "override current_username()"
            )

        _registry[cls.slug] = cls

    async def claim(self, username: str) -> ClaimResult:
        """Claim ``username`` for the configured account.

        Override to support claiming. Return ``CLAIMED``, ``UNAVAILABLE`` only when
        the service positively said the name is taken or not registrable, or
        ``FAILED`` for any other rejection. Raise ``RateLimited`` on a rate-limit
        signal; let unexpected errors raise, so the runner settles the outcome.
        """
        raise NotImplementedError(f"{self.name} does not support claiming")

    async def current_username(self) -> str | None:
        """Return the username the configured account holds now, or None if unknown.

        Required for services that support claiming. The runner uses it at startup
        to resume from a name claimed before a restart, and to settle a claim that
        raised: whether it went through, or someone else took the name. Raise
        ``RateLimited`` on a rate-limit signal.
        """
        return None

    def profile_url(self, username: str) -> str | None:
        """Return a public URL for ``username``, linked from notifications."""
        return None

    async def setup(self) -> None:
        """Prepare the instance before its first query (log in, fetch tokens, ...).

        Raise ``RateLimited`` on a rate-limit signal. A failed call is retried by the
        runner with backoff, so this must be safe to call more than once. For a
        permanent problem that only affects one check (a rejected API key), call
        ``disable_check()`` instead of raising, so the other checks still run.
        """

    def disable_check(self, name: str, reason: str) -> None:
        """Turn one of this instance's checks off; the runner logs ``reason`` once.

        Call it from ``setup()``. ``reason`` must not contain credentials.
        """
        self.disabled_checks[name] = reason

    async def close(self) -> None:
        """Release instance resources. The HTTP session is closed by the runner."""

    @staticmethod
    def retry_after(response: Response) -> float | None:
        """Read the wait, in seconds, requested by a rate-limited response.

        Understands ``Retry-After`` (seconds or HTTP date) and ``X-RateLimit-Reset``
        or ``X-Rate-Limit-Reset`` (X's spelling): Unix time in seconds or
        milliseconds, seconds remaining, or an ISO 8601 time, as Mastodon sends.
        Returns None when no such header is present or parseable.
        """
        now: float = time.time()

        if (value := response.headers.get("Retry-After")) is not None:
            if (seconds := _parse_number(value)) is not None:
                return max(0.0, seconds)

            try:
                return max(0.0, parsedate_to_datetime(value).timestamp() - now)
            except TypeError, ValueError:
                pass

        if (
            value := response.headers.get("X-RateLimit-Reset")
            or response.headers.get("X-Rate-Limit-Reset")
        ) is not None:
            if (reset := _parse_number(value)) is None:
                return _parse_iso_wait(value, now)

            if reset > 1e12:  # Unix time in milliseconds
                return max(0.0, reset / 1000 - now)

            if reset > 1e9:  # Unix time in seconds
                return max(0.0, reset - now)

            return max(0.0, reset)

        return None


def registry() -> dict[str, type[Service[Any]]]:
    """Return a copy of the registered services, keyed by slug."""
    return dict(_registry)


def _parse_number(value: str) -> float | None:
    """Parse a finite number from a header value, or return None."""
    try:
        number: float = float(value)
    except ValueError:
        return None

    return number if isfinite(number) else None


def _parse_iso_wait(value: str, now: float) -> float | None:
    """Seconds from ``now`` until an ISO 8601 time (UTC when it has no offset)."""
    try:
        when: datetime = datetime.fromisoformat(value.strip())
    except ValueError:
        return None

    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)

    return max(0.0, when.timestamp() - now)


def _collect_checks(cls: type) -> tuple[Check, ...]:
    """Find the ``@check`` methods of ``cls`` and its bases, in declaration order.

    A subclass that redefines a check's method without ``@check`` removes it.
    """
    found: dict[str, Check] = {}

    for klass in reversed(cls.__mro__):
        for attribute, value in vars(klass).items():
            if not inspect.isfunction(value):
                continue

            if (declaration := _declared.get(value)) is None:
                found.pop(attribute, None)

                continue

            found[attribute] = Check(
                attribute,
                declaration.confidence,
                declaration.min_interval,
                declaration.requires,
                value,
            )

    return tuple(found.values())


def _validate_checks(cls: type[Service[Any]], checks: tuple[Check, ...]) -> None:
    """Enforce the rules for a concrete service's checks.

    Raises:
        TypeError: No checks, checks out of order, a ``requires`` field the config
            model lacks, or no check that runs without credentials.
    """
    if not checks:
        raise TypeError(
            f"Service {cls.__qualname__} must declare at least one @check method"
        )

    for earlier, later in pairwise(checks):
        if (
            earlier.confidence is Confidence.WEAK
            and later.confidence is Confidence.RELIABLE
        ):
            raise TypeError(
                f"Service {cls.__qualname__} must declare its checks most reliable "
                f"first: {later.name} ({later.confidence}) follows {earlier.name} "
                f"({earlier.confidence})"
            )

    for declared in checks:
        if (
            declared.requires is not None
            and declared.requires not in cls.config_model.model_fields
        ):
            raise TypeError(
                f"Service {cls.__qualname__}.{declared.name} requires "
                f"'{declared.requires}', which {cls.config_model.__qualname__} "
                "does not define"
            )

    if all(declared.requires is not None for declared in checks):
        raise TypeError(
            f"Service {cls.__qualname__} needs a check that runs without "
            "credentials (one without requires)"
        )


def _is_abstract(cls: type) -> bool:
    """Tell whether ``cls`` still has abstract methods.

    ``inspect.isabstract`` is not usable inside ``__init_subclass__`` because ABCMeta
    computes ``__abstractmethods__`` after the hook runs, so mirror its rule here.
    """
    if any(
        getattr(value, "__isabstractmethod__", False) for value in vars(cls).values()
    ):
        return True

    return any(
        getattr(getattr(cls, name, None), "__isabstractmethod__", False)
        for base in cls.__bases__
        for name in getattr(base, "__abstractmethods__", ())
    )
