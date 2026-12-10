"""Venmo usernames, checked through public profile pages."""

import re
from urllib.parse import quote

from niquests import Response

from ballista.models import Availability
from ballista.ratelimit import RateLimited
from ballista.services.base import Service


class Venmo(Service):
    """Check Venmo usernames.

    ``HEAD https://venmo.com/u/<name>`` answers 200 when an account holds the name
    and 404 when none does.
    """

    slug = "venmo"
    name = "Venmo"
    min_interval = 5.0  # limits are undocumented; stay slow
    color = "008CFF"
    icon_url = "https://i.imgur.com/F2Vsv73.png"
    username_pattern = re.compile(r"[A-Za-z0-9_-]{5,30}")
    username_rule = "5-30 letters, digits, hyphens or underscores"

    async def check(self, username: str) -> Availability:
        """Read the status of the name's profile page, without its body."""
        response: Response = await self.session.head(
            f"https://venmo.com/u/{quote(username, safe='')}", allow_redirects=False
        )

        if response.status_code == 429:
            raise RateLimited(self.retry_after(response))

        if response.status_code == 404:
            return Availability.AVAILABLE

        if response.status_code == 200:
            return Availability.UNAVAILABLE

        return Availability.UNKNOWN

    def profile_url(self, username: str) -> str | None:
        """Link to the name's Venmo profile."""
        return f"https://venmo.com/u/{quote(username, safe='')}"
