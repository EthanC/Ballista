"""Result types shared by services and the runner."""

from dataclasses import dataclass
from enum import StrEnum


class Availability(StrEnum):
    """Outcome of a single username check."""

    AVAILABLE = "available"
    """The username can be registered or claimed right now."""

    UNAVAILABLE = "unavailable"
    """The username is taken, reserved, or otherwise not registrable."""

    UNKNOWN = "unknown"
    """The check could not determine availability (error, rate limit, ambiguous response)."""


class Confidence(StrEnum):
    """How far a check's ``AVAILABLE`` answer can be trusted on its own."""

    RELIABLE = "reliable"
    """A structured API answer: one ``AVAILABLE`` is enough to notify."""

    WEAK = "weak"
    """A status code or scraped page: ``AVAILABLE`` must repeat over several cycles
    before it is notified, marked low confidence."""


class ClaimOutcome(StrEnum):
    """What a claim attempt achieved."""

    CLAIMED = "claimed"
    """The configured account now holds the username."""

    UNAVAILABLE = "unavailable"
    """The service positively said the username is taken, reserved or not registrable."""

    FAILED = "failed"
    """Anything else: expired credentials, a change quota or cooldown, a lockout,
    a captcha, or a rejection the service did not explain."""


@dataclass(frozen=True, slots=True)
class ClaimResult:
    """Outcome of an attempt to claim a username."""

    outcome: ClaimOutcome
    """What the attempt achieved."""

    detail: str | None = None
    """Optional human-readable reason, shown in logs and notifications."""
