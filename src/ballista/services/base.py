"""The Service base class that every service module subclasses."""

import re
import time
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import isfinite
from typing import Any, ClassVar

from niquests import AsyncSession, Response

from ballista.config import InstanceConfig
from ballista.models import Availability, ClaimResult

_registry: dict[str, type[Service[Any]]] = {}


class Service[C: InstanceConfig = InstanceConfig](ABC):
    """Check (and optionally claim) usernames on one external service.

    Concrete subclasses register themselves by ``slug`` when their module is imported.
    One instance is created per configured instance, each with its own HTTP session.

    Subclasses must define ``slug``, ``name``, ``min_interval`` and ``check()``. Override
    ``claim()`` to support claiming, together with ``current_username()``;
    ``supports_claim`` is derived from that override.
    Raise ``RateLimited`` from ``check()``/``claim()`` when the service pushes back;
    never sleep and retry inside a service.
    """

    slug: ClassVar[str]
    """Key under ``[services]`` in config.toml, e.g. ``"x"``."""

    name: ClassVar[str]
    """Display name, e.g. ``"X"``."""

    min_interval: ClassVar[float]
    """Rate-limit floor: minimum seconds between queries, shared by all instances."""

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

    supports_claim: ClassVar[bool] = False
    """True when the subclass overrides ``claim()``. Set automatically."""

    def __init__(self, config: C, session: AsyncSession) -> None:
        """Bind the service to one instance's configuration and HTTP session."""
        self.config: C = config
        self.session: AsyncSession = session

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Validate and register concrete subclasses by slug."""
        super().__init_subclass__(**kwargs)

        if _is_abstract(cls):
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

        if (existing := _registry.get(cls.slug)) is not None:
            raise TypeError(
                f"Service slug '{cls.slug}' is used by both "
                f"{existing.__module__}.{existing.__qualname__} and {cls.__module__}.{cls.__qualname__}"
            )

        cls.supports_claim = cls.claim is not Service.claim

        if cls.supports_claim and cls.current_username is Service.current_username:
            raise TypeError(
                f"Service {cls.__qualname__} overrides claim() and must also "
                "override current_username()"
            )
        _registry[cls.slug] = cls

    @abstractmethod
    async def check(self, username: str) -> Availability:
        """Report whether ``username`` is available.

        Return ``UNKNOWN`` when the response is ambiguous. Raise ``RateLimited`` on a
        rate-limit signal. Any other exception is logged and treated as ``UNKNOWN``.
        """

    async def claim(self, username: str) -> ClaimResult:
        """Claim ``username`` for the configured account.

        Override to support claiming. Raise ``RateLimited`` on a rate-limit signal.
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
        runner with backoff, so this must be safe to call more than once.
        """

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
