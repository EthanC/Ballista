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


@dataclass(frozen=True, slots=True)
class ClaimResult:
    """Outcome of an attempt to claim a username."""

    success: bool
    """True if the username is now held by the configured account."""

    detail: str | None = None
    """Optional human-readable reason, shown in logs and notifications."""
