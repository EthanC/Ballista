"""YouTube checks, with HTTP stubbed."""

import pytest

from ballista.models import Availability
from ballista.ratelimit import RateLimited
from ballista.services.youtube import YouTube
from tests.conftest import Sent, stub_service, username_errors


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (404, Availability.AVAILABLE),
        (200, Availability.UNAVAILABLE),
        (301, Availability.UNKNOWN),
        (403, Availability.UNKNOWN),
        (500, Availability.UNKNOWN),
    ],
)
async def test_channel_status_maps_to_availability(
    monkeypatch: pytest.MonkeyPatch, status: int, expected: Availability
) -> None:
    service, sent = stub_service(YouTube, monkeypatch, status)

    assert await service.check("MrBeast") is expected
    assert sent == [Sent("HEAD", "https://www.youtube.com/@MrBeast", None, False)]


async def test_handle_is_percent_encoded(monkeypatch: pytest.MonkeyPatch) -> None:
    service, sent = stub_service(YouTube, monkeypatch, 404)

    await service.check("café_tv")

    assert sent[0].url == "https://www.youtube.com/@caf%C3%A9_tv"


async def test_rate_limit_carries_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(YouTube, monkeypatch, 429, {"Retry-After": "120"})

    with pytest.raises(RateLimited) as caught:
        await service.check("MrBeast")

    assert caught.value.retry_after == 120


async def test_sorry_page_redirect_is_a_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = stub_service(
        YouTube,
        monkeypatch,
        302,
        {"Location": "https://www.google.com/sorry/index?continue=https://youtube.com"},
    )

    with pytest.raises(RateLimited) as caught:
        await service.check("MrBeast")

    assert caught.value.retry_after is None


async def test_consent_redirect_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(
        YouTube,
        monkeypatch,
        302,
        {"Location": "https://consent.youtube.com/m?continue=https://youtube.com"},
    )

    assert await service.check("MrBeast") is Availability.UNKNOWN


@pytest.mark.parametrize("username", ["abc", "MrBeast", "my.handle-1_x", "café_tv"])
def test_accepts_registrable_handles(username: str) -> None:
    assert username_errors("youtube", username) == []


@pytest.mark.parametrize("username", ["ab", "@MrBeast", "a b c", "a/b/c", "x" * 31])
def test_rejects_unregistrable_handles(username: str) -> None:
    assert username_errors("youtube", username) == [
        "services.youtube.usernames[0]: not a valid YouTube username; expected 3-30 "
        "letters, digits, underscores, hyphens or periods, without the leading @ "
        f"(got {username!r}); skipping it"
    ]


def test_profile_url(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(YouTube, monkeypatch, 200)

    assert service.profile_url("MrBeast") == "https://www.youtube.com/@MrBeast"
