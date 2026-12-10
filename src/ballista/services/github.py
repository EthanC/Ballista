"""GitHub usernames, checked through public profile pages."""

import re
from urllib.parse import quote

from niquests import Response

from ballista.models import Availability
from ballista.ratelimit import RateLimited
from ballista.services.base import Service


class GitHub(Service):
    """Check GitHub usernames, which users and organizations share.

    ``HEAD https://github.com/<name>`` answers 200 for a user or organization and
    404 when no account holds the name. Reserved routes answer 200 (``about``) or
    a redirect (``settings``), so they never look available. Hidden, suspended and
    recently deleted accounts also answer 404, so their names can be reported
    available before GitHub releases them.
    """

    slug = "github"
    name = "GitHub"
    min_interval = 5.0  # unauthenticated page limits are undocumented; stay slow
    color = "171515"
    icon_url = "https://i.imgur.com/C3M0uwh.png"
    username_pattern = re.compile(r"(?=.{1,39}\Z)[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")
    username_rule = (
        "1-39 letters, digits or single hyphens, not starting or ending with a hyphen"
    )

    async def check(self, username: str) -> Availability:
        """Read the status of the name's profile page, without its body."""
        response: Response = await self.session.head(
            f"https://github.com/{quote(username, safe='')}", allow_redirects=False
        )

        if response.status_code == 429:
            raise RateLimited(self.retry_after(response))

        if response.status_code == 404:
            return Availability.AVAILABLE

        if response.status_code == 200:
            return Availability.UNAVAILABLE

        return Availability.UNKNOWN

    def profile_url(self, username: str) -> str | None:
        """Link to the name's GitHub profile."""
        return f"https://github.com/{quote(username, safe='')}"
