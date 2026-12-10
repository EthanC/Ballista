"""Snapchat usernames, checked through public profile pages."""

import re
from urllib.parse import quote

from niquests import Response

from ballista.models import Availability, Confidence
from ballista.ratelimit import RateLimited
from ballista.services.base import Service, check


class Snapchat(Service):
    """Check Snapchat usernames.

    ``HEAD https://www.snapchat.com/@<name>`` (weak) answers 200 when an account
    holds the name and 404 when none does. Snapchat does not release the names of
    deleted accounts and reserves some names (``snapchat``), yet those answer 404
    too, so they can be reported available. Snapchat has no public API Ballista
    uses to check a name, so every result waits for the instance's
    ``confirmations``.
    """

    slug = "snapchat"
    name = "Snapchat"
    min_interval = 5.0  # limits are undocumented; stay slow
    color = "FFFC00"
    icon_url = "https://i.imgur.com/NARmOty.png"
    username_pattern = re.compile(r"[A-Za-z][A-Za-z0-9._-]{1,13}[A-Za-z0-9]")
    username_rule = (
        "3-15 letters, digits, hyphens, underscores or periods, starting with a "
        "letter and ending with a letter or digit"
    )

    @check(Confidence.WEAK)
    async def profile(self, username: str) -> Availability:
        """Read the status of the name's profile page, without its body."""
        response: Response = await self.session.head(
            f"https://www.snapchat.com/@{quote(username, safe='')}",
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
        """Link to the name's Snapchat profile."""
        return f"https://www.snapchat.com/@{quote(username, safe='')}"
