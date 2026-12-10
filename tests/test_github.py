"""GitHub checks, with HTTP stubbed."""

import pytest

from ballista.models import Availability
from ballista.ratelimit import RateLimited
from ballista.services.github import GitHub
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
    service, sent = stub_service(GitHub, monkeypatch, status)

    assert await service.check("octocat") is expected
    assert sent == [Sent("HEAD", "https://github.com/octocat", None, False)]


async def test_rate_limit_carries_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(GitHub, monkeypatch, 429, {"Retry-After": "60"})

    with pytest.raises(RateLimited) as caught:
        await service.check("octocat")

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
