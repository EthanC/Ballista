"""X checks, with HTTP stubbed."""

import json

import pytest

from ballista.models import Availability, Confidence
from ballista.ratelimit import RateLimited
from ballista.services.x import ENDPOINT, X
from tests.conftest import Sent, stub_service, username_errors

JSON: dict[str, str] = {"Content-Type": "application/json;charset=utf-8"}


def verdict(valid: object, reason: str) -> bytes:
    """A username_available.json body."""
    return json.dumps(
        {"valid": valid, "reason": reason, "msg": "", "desc": ""}
    ).encode()


def test_checks_are_declared_most_reliable_first() -> None:
    assert [(check.name, check.confidence) for check in X.checks] == [
        ("validator", Confidence.RELIABLE),
        ("profile", Confidence.WEAK),
    ]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (verdict(True, "available"), Availability.AVAILABLE),
        (verdict(False, "taken"), Availability.UNAVAILABLE),
        (verdict(False, "contains_banned_word"), Availability.UNAVAILABLE),
        (verdict(False, "invalid_username"), Availability.UNAVAILABLE),
        (verdict(1, "available"), Availability.UNKNOWN),
        (b'{"errors": [{"code": 131}]}', Availability.UNKNOWN),
        (b"[]", Availability.UNKNOWN),
    ],
)
async def test_verdict_maps_to_availability(
    monkeypatch: pytest.MonkeyPatch, body: bytes, expected: Availability
) -> None:
    service, sent = stub_service(X, monkeypatch, 200, JSON, body)

    assert await service.validator("jack_dorsey") is expected
    assert sent == [Sent("GET", ENDPOINT, {"username": "jack_dorsey"}, False)]


@pytest.mark.parametrize("status", [301, 401, 403, 500])
async def test_other_statuses_are_unknown(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    service, _ = stub_service(X, monkeypatch, status, JSON, verdict(True, "available"))

    assert await service.validator("jack_dorsey") is Availability.UNKNOWN


async def test_non_json_body_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(X, monkeypatch, 200, {}, b"<!DOCTYPE html>")

    with pytest.raises(ValueError):
        await service.validator("jack_dorsey")


@pytest.mark.parametrize(
    "headers",
    [{"Retry-After": "900"}, {"x-rate-limit-reset": "900"}],
    ids=["retry-after", "x-rate-limit-reset"],
)
async def test_rate_limit_carries_retry_after(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    service, _ = stub_service(X, monkeypatch, 429, headers)

    with pytest.raises(RateLimited) as caught:
        await service.validator("jack_dorsey")

    assert caught.value.retry_after == 900


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (404, Availability.AVAILABLE),
        (200, Availability.UNAVAILABLE),
        (307, Availability.UNKNOWN),
        (403, Availability.UNKNOWN),
        (500, Availability.UNKNOWN),
    ],
)
async def test_profile_status_maps_to_availability(
    monkeypatch: pytest.MonkeyPatch, status: int, expected: Availability
) -> None:
    service, sent = stub_service(X, monkeypatch, status)

    assert await service.profile("jack_dorsey") is expected
    assert sent == [Sent("HEAD", "https://x.com/jack_dorsey", None, False)]


async def test_profile_rate_limit_carries_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = stub_service(X, monkeypatch, 429, {"Retry-After": "900"})

    with pytest.raises(RateLimited) as caught:
        await service.profile("jack_dorsey")

    assert caught.value.retry_after == 900


@pytest.mark.parametrize("username", ["abcde", "jack_dorsey", "A" * 15])
def test_accepts_registrable_usernames(username: str) -> None:
    assert username_errors("x", username) == []


@pytest.mark.parametrize("username", ["abcd", "foo-bar", "foo.bar", "@jack", "a" * 16])
def test_rejects_unregistrable_usernames(username: str) -> None:
    assert username_errors("x", username) == [
        "services.x.usernames[0]: not a valid X username; expected 5-15 letters, "
        f"digits or underscores (got {username!r}); skipping it"
    ]


def test_profile_url(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(X, monkeypatch, 200)

    assert service.profile_url("jack_dorsey") == "https://x.com/jack_dorsey"
