"""Internet Archive checks, with HTTP stubbed."""

import json

import pytest

from ballista.models import Availability, Confidence
from ballista.ratelimit import RateLimited
from ballista.services.archive import InternetArchive
from tests.conftest import Sent, stub_service, username_errors

JSON: dict[str, str] = {"Content-Type": "application/json"}

ITEM: bytes = json.dumps(
    {
        "created": 1796659262,
        "dir": "/1/items/@jason_scott",
        "files": [],
        "metadata": {"identifier": "@jason_scott", "mediatype": "account"},
    }
).encode()
"""A Metadata API body for an account item, cut down to the keys that matter."""


def test_account_item_is_its_only_check() -> None:
    assert [(check.name, check.confidence) for check in InternetArchive.checks] == [
        ("item", Confidence.WEAK)
    ]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b"{}", Availability.AVAILABLE),
        (ITEM, Availability.UNAVAILABLE),
        (b'{"metadata": {"identifier": "@jason_scott"}}', Availability.UNAVAILABLE),
        (b'{"dir": "/1/items/@jason_scott"}', Availability.UNAVAILABLE),
        (b'{"error": "Couldn\'t locate item"}', Availability.UNKNOWN),
        (b'{"metadata": []}', Availability.UNKNOWN),
        (b"[]", Availability.UNKNOWN),
        (b"null", Availability.UNKNOWN),
    ],
)
async def test_item_maps_to_availability(
    monkeypatch: pytest.MonkeyPatch, body: bytes, expected: Availability
) -> None:
    service, sent = stub_service(InternetArchive, monkeypatch, 200, JSON, body)

    assert await service.item("jason_scott") is expected
    assert sent == [
        Sent("GET", "https://archive.org/metadata/@jason_scott", None, False)
    ]


async def test_item_is_looked_up_in_lowercase(monkeypatch: pytest.MonkeyPatch) -> None:
    service, sent = stub_service(InternetArchive, monkeypatch, 200, JSON, ITEM)

    assert await service.item("Jason_Scott") is Availability.UNAVAILABLE
    assert sent == [
        Sent("GET", "https://archive.org/metadata/@jason_scott", None, False)
    ]


@pytest.mark.parametrize("status", [301, 403, 404, 500, 503])
async def test_other_statuses_are_unknown(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    service, _ = stub_service(InternetArchive, monkeypatch, status, JSON, b"{}")

    assert await service.item("jason_scott") is Availability.UNKNOWN


async def test_non_json_body_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(InternetArchive, monkeypatch, 200, {}, b"<!DOCTYPE html>")

    with pytest.raises(ValueError):
        await service.item("jason_scott")


async def test_rate_limit_carries_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(InternetArchive, monkeypatch, 429, {"Retry-After": "30"})

    with pytest.raises(RateLimited) as caught:
        await service.item("jason_scott")

    assert caught.value.retry_after == 30


@pytest.mark.parametrize(
    "username", ["007br", "jason_scott", "Darth-Cheney", "_katelyn", "a" * 99]
)
def test_accepts_registrable_usernames(username: str) -> None:
    assert username_errors("archive", username) == []


@pytest.mark.parametrize(
    "username", ["john", "@jason_scott", "jason scott", "mr.greve", "a" * 100]
)
def test_rejects_unregistrable_usernames(username: str) -> None:
    assert username_errors("archive", username) == [
        "services.archive.usernames[0]: not a valid Internet Archive username; "
        "expected 5-99 letters, digits, hyphens or underscores, without the "
        f"leading @ (got {username!r}); skipping it"
    ]


def test_profile_url(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(InternetArchive, monkeypatch, 200)

    assert (
        service.profile_url("Jason_Scott") == "https://archive.org/details/@jason_scott"
    )
