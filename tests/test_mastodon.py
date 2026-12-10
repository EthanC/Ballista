"""Mastodon checks, with HTTP stubbed."""

from datetime import UTC, datetime, timedelta

import pytest

from ballista.models import Availability, Confidence
from ballista.ratelimit import RateLimited
from ballista.services.mastodon import Mastodon
from tests.conftest import Sent, stub_service, username_errors

CHECKS: list[tuple[str, Sent]] = [
    (
        "lookup",
        Sent(
            "GET",
            "https://mastodon.social/api/v1/accounts/lookup",
            {"acct": "Gargron"},
            False,
        ),
    ),
    (
        "webfinger",
        Sent(
            "GET",
            "https://mastodon.social/.well-known/webfinger",
            {"resource": "acct:Gargron@mastodon.social"},
            False,
        ),
    ),
    ("profile", Sent("HEAD", "https://mastodon.social/@Gargron", None, False)),
]
"""Each check, with the request it sends for ``Gargron``."""


def test_checks_are_declared_most_reliable_first() -> None:
    assert [(check.name, check.confidence) for check in Mastodon.checks] == [
        ("lookup", Confidence.RELIABLE),
        ("webfinger", Confidence.RELIABLE),
        ("profile", Confidence.WEAK),
    ]


@pytest.mark.parametrize(
    ("check", "expected_request"), CHECKS, ids=[c for c, _ in CHECKS]
)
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
async def test_status_maps_to_availability(
    monkeypatch: pytest.MonkeyPatch,
    check: str,
    expected_request: Sent,
    status: int,
    expected: Availability,
) -> None:
    service, sent = stub_service(Mastodon, monkeypatch, status)

    assert await getattr(service, check)("Gargron") is expected
    assert sent == [expected_request]


@pytest.mark.parametrize("check", [c for c, _ in CHECKS])
async def test_rate_limit_reads_iso_reset(
    monkeypatch: pytest.MonkeyPatch, check: str
) -> None:
    reset: datetime = datetime.now(UTC) + timedelta(seconds=60)
    service, _ = stub_service(
        Mastodon,
        monkeypatch,
        429,
        {"X-RateLimit-Reset": reset.isoformat().replace("+00:00", "Z")},
    )

    with pytest.raises(RateLimited) as caught:
        await getattr(service, check)("Gargron")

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
