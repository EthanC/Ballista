"""YouTube checks, with HTTP stubbed."""

import json
from typing import Any

import pytest

from ballista.config import ConfigError, parse_config
from ballista.models import Availability, Confidence
from ballista.ratelimit import RateLimited
from ballista.services import registry
from ballista.services.youtube import CHANNELS, QUOTA_PAUSE, YouTube
from tests.conftest import Sent, stub_service, username_errors

KEY: dict[str, Any] = {"api_key": "AIza-test-key"}
"""Instance config with an API key."""

JSON: dict[str, str] = {"Content-Type": "application/json; charset=UTF-8"}


def channels(*ids: str) -> bytes:
    """A channels.list body listing ``ids``."""
    body: dict[str, Any] = {
        "kind": "youtube#channelListResponse",
        "etag": "abc",
        "pageInfo": {"totalResults": len(ids), "resultsPerPage": 5},
    }

    if ids:
        body["items"] = [{"kind": "youtube#channel", "id": id} for id in ids]

    return json.dumps(body).encode()


def google_error(status: int, reason: str, message: str = "Denied.") -> bytes:
    """A Google API error body."""
    return json.dumps(
        {
            "error": {
                "code": status,
                "message": message,
                "errors": [{"message": message, "domain": "global", "reason": reason}],
            }
        }
    ).encode()


def test_checks_are_declared_most_reliable_first() -> None:
    assert [
        (check.name, check.confidence, check.min_interval, check.requires)
        for check in YouTube.checks
    ] == [
        ("api", Confidence.RELIABLE, 9.0, "api_key"),
        ("page", Confidence.WEAK, None, None),
    ]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, channels(), Availability.AVAILABLE),
        (200, channels("UCX6OQ3DkcsbYNE6H8uQQuVA"), Availability.UNAVAILABLE),
        (200, b'{"kind": "youtube#searchListResponse"}', Availability.UNKNOWN),
        (200, b'{"kind": "youtube#channelListResponse"}', Availability.UNKNOWN),
        (400, google_error(400, "badRequest"), Availability.UNKNOWN),
        (403, google_error(403, "forbidden"), Availability.UNKNOWN),
        (500, b"", Availability.UNKNOWN),
    ],
)
async def test_api_maps_to_availability(
    monkeypatch: pytest.MonkeyPatch, status: int, body: bytes, expected: Availability
) -> None:
    service, sent = stub_service(YouTube, monkeypatch, status, JSON, body, config=KEY)

    assert await service.api("MrBeast") is expected
    assert sent == [
        Sent("GET", CHANNELS, {"part": "id", "forHandle": "@MrBeast"}, False)
    ]


async def test_api_key_travels_in_a_header(monkeypatch: pytest.MonkeyPatch) -> None:
    service, sent = stub_service(
        YouTube, monkeypatch, 200, JSON, channels(), config=KEY
    )

    await service.api("MrBeast")

    assert sent[0].headers == {"X-Goog-Api-Key": "AIza-test-key"}
    assert "AIza" not in sent[0].url


@pytest.mark.parametrize(
    ("status", "headers", "body", "expected"),
    [
        (403, JSON, google_error(403, "quotaExceeded"), QUOTA_PAUSE),
        (
            403,
            {**JSON, "Retry-After": "30"},
            google_error(403, "rateLimitExceeded"),
            30,
        ),
        (403, JSON, google_error(403, "userRateLimitExceeded"), None),
        (429, {"Retry-After": "120"}, b"", 120),
    ],
    ids=["quota", "rate-limit", "user-rate-limit", "429"],
)
async def test_api_rate_limits(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    headers: dict[str, str],
    body: bytes,
    expected: float | None,
) -> None:
    service, _ = stub_service(YouTube, monkeypatch, status, headers, body, config=KEY)

    with pytest.raises(RateLimited) as caught:
        await service.api("MrBeast")

    assert caught.value.retry_after == expected


async def test_setup_without_a_key_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, sent = stub_service(YouTube, monkeypatch, 500)

    await service.setup()

    assert sent == []


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (200, channels("UCBR8-60-B28hp2BmDPdntcQ")),
        (403, google_error(403, "quotaExceeded")),
        (403, google_error(403, "rateLimitExceeded")),
    ],
    ids=["ok", "quota", "rate-limit"],
)
async def test_setup_accepts_a_working_key(
    monkeypatch: pytest.MonkeyPatch, status: int, body: bytes
) -> None:
    service, sent = stub_service(YouTube, monkeypatch, status, JSON, body, config=KEY)

    await service.setup()

    assert sent == [
        Sent("GET", CHANNELS, {"part": "id", "forHandle": "@YouTube"}, False)
    ]


async def test_setup_rejects_a_bad_key(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(
        YouTube,
        monkeypatch,
        400,
        JSON,
        google_error(
            400, "badRequest", "API key not valid. Please pass a valid API key."
        ),
        config=KEY,
    )

    await service.setup()

    assert service.disabled_checks == {
        "api": "Google rejected api_key (HTTP 400: API key not valid. Please pass a "
        "valid API key.)"
    }


async def test_setup_rejects_a_key_without_an_error_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = stub_service(YouTube, monkeypatch, 403, {}, b"<html>", config=KEY)

    await service.setup()

    assert service.disabled_checks == {
        "api": "Google rejected api_key (HTTP 403: no reason given)"
    }


@pytest.mark.parametrize("status", [500, 503, 302])
async def test_setup_keeps_the_check_on_other_failures(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    service, _ = stub_service(YouTube, monkeypatch, status, config=KEY)

    await service.setup()

    assert service.disabled_checks == {}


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
async def test_page_status_maps_to_availability(
    monkeypatch: pytest.MonkeyPatch, status: int, expected: Availability
) -> None:
    service, sent = stub_service(YouTube, monkeypatch, status)

    assert await service.page("MrBeast") is expected
    assert sent == [Sent("HEAD", "https://www.youtube.com/@MrBeast", None, False)]


async def test_handle_is_percent_encoded(monkeypatch: pytest.MonkeyPatch) -> None:
    service, sent = stub_service(YouTube, monkeypatch, 404)

    await service.page("café_tv")

    assert sent[0].url == "https://www.youtube.com/@caf%C3%A9_tv"


async def test_rate_limit_carries_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(YouTube, monkeypatch, 429, {"Retry-After": "120"})

    with pytest.raises(RateLimited) as caught:
        await service.page("MrBeast")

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
        await service.page("MrBeast")

    assert caught.value.retry_after is None


async def test_consent_redirect_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    service, _ = stub_service(
        YouTube,
        monkeypatch,
        302,
        {"Location": "https://consent.youtube.com/m?continue=https://youtube.com"},
    )

    assert await service.page("MrBeast") is Availability.UNKNOWN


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


def test_api_key_is_masked_in_config_errors() -> None:
    with pytest.raises(ConfigError) as caught:
        parse_config(
            {
                "services": {
                    "youtube": {"usernames": ["MrBeast"], "delay": 60, "api_key": 42}
                }
            },
            registry(),
        )

    assert caught.value.errors == [
        "services.youtube.api_key: Input should be a valid string (got **********)"
    ]
