"""YouTube handles, checked through the YouTube Data API (with an API key) and
public channel pages."""

import re
from typing import Any
from urllib.parse import quote

from niquests import Response
from pydantic import SecretStr

from ballista.config import InstanceConfig
from ballista.models import Availability, Confidence
from ballista.ratelimit import RateLimited
from ballista.services.base import Service, check

THROTTLE_PAGE: str = "google.com/sorry/"
"""Where Google redirects clients it is throttling."""

CHANNELS: str = "https://www.googleapis.com/youtube/v3/channels"
"""Data API v3 ``channels.list``; one quota unit per call."""

QUOTA_SPENT: frozenset[str] = frozenset({"quotaExceeded", "dailyLimitExceeded"})
"""Error reasons for a project's daily quota running out; it resets at midnight
Pacific time."""

THROTTLED: frozenset[str] = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})
"""Error reasons for short-term throttling."""

QUOTA_PAUSE: float = 3600.0
"""Pause after the daily quota runs out: the limiter's cap, so the check is tried
again hourly until the quota resets."""


class YouTubeConfig(InstanceConfig):
    """YouTube instances accept an optional Data API key."""

    api_key: SecretStr | None = None
    """YouTube Data API v3 key (optional). When set, handles are also checked
    through the API, so a free handle is reported without waiting for repeated
    results. Each check spends one of the key's 10,000 free daily quota units."""


class YouTube(Service[YouTubeConfig]):
    """Check YouTube handles.

    Both checks are blind to handles YouTube holds back after a rename or a
    channel's removal, which can be reported available before they are released.

    * ``GET /youtube/v3/channels?part=id&forHandle=@<handle>`` (reliable, only
      with ``api_key``): a channel list whose ``items`` hold the channel, or no
      items and ``totalResults`` 0 when no channel has the handle. The key is
      tried once in ``setup()``: if Google rejects it, this check is disabled for
      the instance (logged once) and the page check carries on alone. Key errors
      later count as unknown.
    * ``HEAD www.youtube.com/@<handle>`` (weak): 200 for a channel, 404 when none
      holds the handle. Throttling arrives as 429 or a redirect to Google's
      "sorry" page; any other redirect (such as a cookie-consent page) leaves the
      result unknown.
    """

    slug = "youtube"
    name = "YouTube"
    min_interval = 5.0  # page limits are undocumented; stay slow
    color = "FF0000"
    icon_url = "https://i.imgur.com/sBcs6ct.png"
    config_model = YouTubeConfig
    username_pattern = re.compile(r"[\w.-]{3,30}")
    username_rule = (
        "3-30 letters, digits, underscores, hyphens or periods, without the leading @"
    )

    async def setup(self) -> None:
        """Try the API key, when one is set, with one lookup of YouTube's own
        channel, and disable the ``api`` check if Google rejects it (invalid,
        restricted, or the API is not enabled for its project).

        Only 400, 401 and 403 are a verdict on the key; a server error or other
        surprise leaves the check on.
        """
        if self.config.api_key is None:
            return

        response: Response = await self._channels("YouTube")

        if response.status_code not in (400, 401, 403):
            return

        reasons, message = _error(response)

        # Quota and throttling errors mean Google accepted the key.
        if reasons & (QUOTA_SPENT | THROTTLED):
            return

        self.disable_check(
            "api",
            f"Google rejected api_key (HTTP {response.status_code}: "
            f"{message or ', '.join(sorted(reasons)) or 'no reason given'})",
        )

    # Documented: 10,000 free quota units a day, one per call; one every 8.64s.
    @check(Confidence.RELIABLE, min_interval=9.0, requires="api_key")
    async def api(self, username: str) -> Availability:
        """Look the handle up through the Data API."""
        response: Response = await self._channels(username)

        if response.status_code != 200:
            reasons: set[str] = _error(response)[0]

            if reasons & QUOTA_SPENT:
                raise RateLimited(QUOTA_PAUSE)

            if reasons & THROTTLED or response.status_code == 429:
                raise RateLimited(self.retry_after(response))

            return Availability.UNKNOWN

        # A body that is not JSON raises here; the runner logs it as UNKNOWN.
        data: Any = response.json()

        match data:
            case {"kind": "youtube#channelListResponse", "items": [_, *_]}:
                return Availability.UNAVAILABLE
            case {
                "kind": "youtube#channelListResponse",
                "pageInfo": {"totalResults": 0},
            } if not data.get("items"):
                return Availability.AVAILABLE
            case _:
                return Availability.UNKNOWN

    @check(Confidence.WEAK)
    async def page(self, username: str) -> Availability:
        """Read the status of the handle's channel page, without its body."""
        response: Response = await self.session.head(
            f"https://www.youtube.com/@{quote(username, safe='')}",
            allow_redirects=False,
        )

        if response.status_code == 429 or THROTTLE_PAGE in response.headers.get(
            "Location", ""
        ):
            raise RateLimited(self.retry_after(response))

        if response.status_code == 404:
            return Availability.AVAILABLE

        if response.status_code == 200:
            return Availability.UNAVAILABLE

        return Availability.UNKNOWN

    def profile_url(self, username: str) -> str | None:
        """Link to the handle's YouTube channel."""
        return f"https://www.youtube.com/@{quote(username, safe='')}"

    async def _channels(self, handle: str) -> Response:
        """Ask ``channels.list`` for the channel with ``handle``.

        The key travels in a header, not the URL, so it stays out of logged URLs.
        """
        if self.config.api_key is None:
            raise RuntimeError("the YouTube Data API needs api_key")

        return await self.session.get(
            CHANNELS,
            params={"part": "id", "forHandle": f"@{handle}"},
            headers={"X-Goog-Api-Key": self.config.api_key.get_secret_value()},
            allow_redirects=False,
        )


def _error(response: Response) -> tuple[set[str], str | None]:
    """Read the reasons and message of a Google API error body, if it has one."""
    try:
        data: Any = response.json()
    except ValueError:
        return set(), None

    match data:
        case {"error": {"errors": list(errors), **rest}}:
            message: object = rest.get("message")

            return (
                {
                    error["reason"]
                    for error in errors
                    if isinstance(error, dict) and isinstance(error.get("reason"), str)
                },
                message if isinstance(message, str) else None,
            )
        case _:
            return set(), None
