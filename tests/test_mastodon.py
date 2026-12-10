"""Mastodon checks, with HTTP stubbed."""

from datetime import UTC, datetime, timedelta

import pytest

from ballista.models import Availability
from ballista.ratelimit import RateLimited
from ballista.services.mastodon import Mastodon
from tests.conftest import Sent, stub_service, username_errors

LOOKUP: str = "https://mastodon.social/api/v1/accounts/lookup"


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (404, Availability.AVAILABLE),
        (200, Availability.UNAVAILABLE),
        (301, Availability.UNKNOWN),
        (410, Availability.UNKNOWN),
        (500, Availability.UNKNOWN),
    ],
)
async def test_lookup_status_maps_to_availability(
    monkeypatch: pytest.MonkeyPatch, status: int, expected: Availability
) -> None:
    service, sent = stub_service(Mastodon, monkeypatch, status)

    assert await service.check("Gargron") is expected
    assert sent == [Sent("GET", LOOKUP, {"acct": "Gargron"}, False)]


async def test_rate_limit_reads_iso_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    reset: datetime = datetime.now(UTC) + timedelta(seconds=60)
    service, _ = stub_service(
        Mastodon,
        monkeypatch,
        429,
        {"X-RateLimit-Reset": reset.isoformat().replace("+00:00", "Z")},
    )

    with pytest.raises(RateLimited) as caught:
        await service.check("Gargron")

    assert caught.value.retry_after is not None
    assert 55 <= caught.value.retry_after <= 61


@pytest.mark.parametrize("username", ["a", "Gargron", "foo_bar", "x" * 30])
def test_accepts_registrable_usernames(username: str) -> None:
    assert username_errors("mastodon", username) == []


@pytest.mark.parametrize(
    "username", ["foo.bar", "foo-bar", "user@example.social", "x" * 31]
)
def test_rejects_unregistrable_usernames(username: str) -> None:
    assert username_errors("mastodon", username) == [
        "services.mastodon.usernames[0]: not a valid Mastodon username; expected "
        f"1-30 letters, digits or underscores (got {username!r}); skipping it"
    ]


def test_profile_url(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(Mastodon, monkeypatch, 200)

    assert service.profile_url("Gargron") == "https://mastodon.social/@Gargron"
