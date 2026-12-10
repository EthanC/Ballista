"""Mastodon usernames on mastodon.social, checked through the account lookup API."""

import re
from urllib.parse import quote

from niquests import Response

from ballista.models import Availability
from ballista.ratelimit import RateLimited
from ballista.services.base import Service

SERVER: str = "https://mastodon.social"


class Mastodon(Service):
    """Check usernames on the mastodon.social server.

    ``GET /api/v1/accounts/lookup?acct=<name>`` answers 200 with the account when
    one holds the name and 404 when none does. Names the server reserves without
    an account behind them may answer 404 too, so they can be reported available.
    Rate limits arrive as 429 with an ISO 8601 ``X-RateLimit-Reset``.
    """

    slug = "mastodon"
    name = "Mastodon"
    min_interval = 1.0  # documented: 300 unauthenticated API requests per 5 minutes
    color = "6364FF"
    icon_url = "https://i.imgur.com/Xh51yxT.png"
    username_pattern = re.compile(r"[A-Za-z0-9_]{1,30}")
    username_rule = "1-30 letters, digits or underscores"

    async def check(self, username: str) -> Availability:
        """Look the name up as a local account."""
        response: Response = await self.session.get(
            f"{SERVER}/api/v1/accounts/lookup",
            params={"acct": username},
            allow_redirects=False,
        )

        if response.status_code == 429:
            raise RateLimited(self.retry_after(response))

        if response.status_code == 404:
            return Availability.AVAILABLE

        if response.status_code == 200:
            return Availability.UNAVAILABLE

        return Availability.UNKNOWN

    def profile_url(self, username: str) -> str | None:
        """Link to the name's profile on mastodon.social."""
        return f"{SERVER}/@{quote(username, safe='')}"
