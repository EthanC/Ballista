"""Venmo checks, with HTTP stubbed."""

import pytest

from ballista.models import Availability
from ballista.ratelimit import RateLimited
from ballista.services.venmo import Venmo
from tests.conftest import Sent, stub_service, username_errors


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (404, Availability.AVAILABLE),
        (200, Availability.UNAVAILABLE),
        (302, Availability.UNKNOWN),
        (403, Availability.UNKNOWN),
        (500, Availability.UNKNOWN),
    ],
)
async def test_profile_status_maps_to_availability(
    monkeypatch: pytest.MonkeyPatch, status: int, expected: Availability
) -> None:
    service, sent = stub_service(Venmo, monkeypatch, status)

    assert await service.check("john-smith") is expected
    assert sent == [Sent("HEAD", "https://venmo.com/u/john-smith", None, False)]


async def test_rate_limit_carries_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(Venmo, monkeypatch, 429, {"Retry-After": "30"})

    with pytest.raises(RateLimited) as caught:
        await service.check("john-smith")

    assert caught.value.retry_after == 30


@pytest.mark.parametrize("username", ["venmo", "john-smith_1", "x" * 30])
def test_accepts_registrable_usernames(username: str) -> None:
    assert username_errors("venmo", username) == []


@pytest.mark.parametrize("username", ["abcd", "john.smith", "a b c d", "x" * 31])
def test_rejects_unregistrable_usernames(username: str) -> None:
    assert username_errors("venmo", username) == [
        "services.venmo.usernames[0]: not a valid Venmo username; expected 5-30 "
        f"letters, digits, hyphens or underscores (got {username!r}); skipping it"
    ]


def test_profile_url(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(Venmo, monkeypatch, 200)

    assert service.profile_url("john-smith") == "https://venmo.com/u/john-smith"
