"""Venmo checks, with HTTP stubbed."""

import json

import pytest

from ballista.models import Availability, Confidence
from ballista.ratelimit import RateLimited
from ballista.services.venmo import API, Venmo
from tests.conftest import Sent, stub_service, username_errors

JSON: dict[str, str] = {"Content-Type": "application/json"}


def profile(username: str) -> bytes:
    """A /v1/users/<name> body for an existing account."""
    return json.dumps(
        {"data": {"username": username, "id": "1290060955648000288"}}
    ).encode()


def error(code: int) -> bytes:
    """A Venmo error body."""
    return json.dumps(
        {"error": {"message": "Resource not found.", "code": code, "links": None}}
    ).encode()


def test_checks_are_declared_most_reliable_first() -> None:
    assert [(check.name, check.confidence) for check in Venmo.checks] == [
        ("api", Confidence.RELIABLE),
        ("profile", Confidence.WEAK),
    ]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (400, error(283), Availability.AVAILABLE),
        (200, profile("john-smith"), Availability.UNAVAILABLE),
        (200, profile("John-Smith"), Availability.UNAVAILABLE),
        (200, profile("someone-else"), Availability.UNKNOWN),
        (200, b"{}", Availability.UNKNOWN),
        (400, error(1), Availability.UNKNOWN),
        (400, b"[]", Availability.UNKNOWN),
        (401, error(283), Availability.UNKNOWN),
        (500, b"", Availability.UNKNOWN),
    ],
)
async def test_api_maps_to_availability(
    monkeypatch: pytest.MonkeyPatch, status: int, body: bytes, expected: Availability
) -> None:
    service, sent = stub_service(Venmo, monkeypatch, status, JSON, body)

    assert await service.api("john-smith") is expected
    assert sent == [Sent("GET", f"{API}/john-smith", None, False)]


async def test_api_non_json_body_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(Venmo, monkeypatch, 200, {}, b"<!DOCTYPE html>")

    with pytest.raises(ValueError):
        await service.api("john-smith")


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

    assert await service.profile("john-smith") is expected
    assert sent == [Sent("HEAD", "https://venmo.com/u/john-smith", None, False)]


@pytest.mark.parametrize("check", ["api", "profile"])
async def test_rate_limit_carries_retry_after(
    monkeypatch: pytest.MonkeyPatch, check: str
) -> None:
    service, _ = stub_service(Venmo, monkeypatch, 429, {"Retry-After": "30"})

    with pytest.raises(RateLimited) as caught:
        await getattr(service, check)("john-smith")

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
