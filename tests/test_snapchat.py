"""Snapchat checks, with HTTP stubbed."""

import pytest

from ballista.models import Availability
from ballista.ratelimit import RateLimited
from ballista.services.snapchat import Snapchat
from tests.conftest import Sent, stub_service, username_errors


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (404, Availability.AVAILABLE),
        (200, Availability.UNAVAILABLE),
        (308, Availability.UNKNOWN),
        (403, Availability.UNKNOWN),
        (500, Availability.UNKNOWN),
    ],
)
async def test_profile_status_maps_to_availability(
    monkeypatch: pytest.MonkeyPatch, status: int, expected: Availability
) -> None:
    service, sent = stub_service(Snapchat, monkeypatch, status)

    assert await service.check("kyliejenner") is expected
    assert sent == [Sent("HEAD", "https://www.snapchat.com/@kyliejenner", None, False)]


async def test_rate_limit_carries_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(Snapchat, monkeypatch, 429, {"Retry-After": "30"})

    with pytest.raises(RateLimited) as caught:
        await service.check("kyliejenner")

    assert caught.value.retry_after == 30


@pytest.mark.parametrize("username", ["abc", "kyliejenner", "a.b-c_d", "a" * 15])
def test_accepts_registrable_usernames(username: str) -> None:
    assert username_errors("snapchat", username) == []


@pytest.mark.parametrize(
    "username", ["ab", "1abc", "_abc", "abc.", "abc-", "a b c", "a" * 16]
)
def test_rejects_unregistrable_usernames(username: str) -> None:
    [error] = username_errors("snapchat", username)

    assert error.startswith(
        "services.snapchat.usernames[0]: not a valid Snapchat username; expected "
    )
    assert error.endswith(f"(got {username!r}); skipping it")


def test_profile_url(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(Snapchat, monkeypatch, 200)

    assert service.profile_url("kyliejenner") == "https://www.snapchat.com/@kyliejenner"
