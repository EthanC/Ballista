"""GitHub checks, with HTTP stubbed."""

import json

import pytest

from ballista.models import Availability, Confidence
from ballista.ratelimit import RateLimited
from ballista.services.github import API, GitHub
from tests.conftest import Sent, stub_service, username_errors

JSON: dict[str, str] = {"Content-Type": "application/json; charset=utf-8"}


def account(login: str) -> bytes:
    """A /users/<name> body."""
    return json.dumps({"login": login, "id": 583231, "type": "User"}).encode()


def test_checks_are_declared_most_reliable_first() -> None:
    assert [
        (check.name, check.confidence, check.min_interval) for check in GitHub.checks
    ] == [("api", Confidence.RELIABLE, 60.0), ("profile", Confidence.WEAK, None)]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (404, b'{"message": "Not Found"}', Availability.AVAILABLE),
        (200, account("octocat"), Availability.UNAVAILABLE),
        (200, account("OctoCat"), Availability.UNAVAILABLE),
        (200, account("someone-else"), Availability.UNKNOWN),
        (200, b"[]", Availability.UNKNOWN),
        (301, b"", Availability.UNKNOWN),
        (403, b'{"message": "Forbidden"}', Availability.UNKNOWN),
        (500, b"", Availability.UNKNOWN),
    ],
)
async def test_api_maps_to_availability(
    monkeypatch: pytest.MonkeyPatch, status: int, body: bytes, expected: Availability
) -> None:
    service, sent = stub_service(GitHub, monkeypatch, status, JSON, body)

    assert await service.api("octocat") is expected
    assert sent == [Sent("GET", f"{API}/octocat", None, False)]


async def test_api_non_json_body_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(GitHub, monkeypatch, 200, {}, b"<!DOCTYPE html>")

    with pytest.raises(ValueError):
        await service.api("octocat")


@pytest.mark.parametrize(
    ("status", "headers", "expected"),
    [
        (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1200"}, 1200),
        (429, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1200"}, 1200),
        (403, {"Retry-After": "60"}, 60),
        (429, {}, None),
    ],
    ids=["primary-403", "primary-429", "secondary", "bare-429"],
)
async def test_api_rate_limit_carries_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    headers: dict[str, str],
    expected: float | None,
) -> None:
    service, _ = stub_service(GitHub, monkeypatch, status, headers)

    with pytest.raises(RateLimited) as caught:
        await service.api("octocat")

    assert caught.value.retry_after == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (404, Availability.AVAILABLE),
        (200, Availability.UNAVAILABLE),
        (301, Availability.UNAVAILABLE),
        (302, Availability.UNAVAILABLE),
        (403, Availability.UNKNOWN),
        (500, Availability.UNKNOWN),
    ],
)
async def test_profile_status_maps_to_availability(
    monkeypatch: pytest.MonkeyPatch, status: int, expected: Availability
) -> None:
    service, sent = stub_service(GitHub, monkeypatch, status)

    assert await service.profile("octocat") is expected
    assert sent == [Sent("HEAD", "https://github.com/octocat", None, False)]


async def test_profile_rate_limit_carries_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = stub_service(GitHub, monkeypatch, 429, {"Retry-After": "60"})

    with pytest.raises(RateLimited) as caught:
        await service.profile("octocat")

    assert caught.value.retry_after == 60


@pytest.mark.parametrize("username", ["a", "octocat", "Octo-Cat-1", "x" * 39])
def test_accepts_registrable_usernames(username: str) -> None:
    assert username_errors("github", username) == []


@pytest.mark.parametrize(
    "username", ["foo_bar", "foo.bar", "-abc", "abc-", "a--b", "a/b", "x" * 40]
)
def test_rejects_unregistrable_usernames(username: str) -> None:
    assert username_errors("github", username) == [
        "services.github.usernames[0]: not a valid GitHub username; expected 1-39 "
        "letters, digits or single hyphens, not starting or ending with a hyphen "
        f"(got {username!r}); skipping it"
    ]


def test_profile_url(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(GitHub, monkeypatch, 200)

    assert service.profile_url("octocat") == "https://github.com/octocat"
