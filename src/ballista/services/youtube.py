"""YouTube handles, checked through public channel pages."""

import re
from urllib.parse import quote

from niquests import Response

from ballista.models import Availability
from ballista.ratelimit import RateLimited
from ballista.services.base import Service

THROTTLE_PAGE: str = "google.com/sorry/"
"""Where Google redirects clients it is throttling."""


class YouTube(Service):
    """Check YouTube handles.

    ``HEAD https://www.youtube.com/@<handle>`` answers 200 for a channel and 404
    when no channel holds the handle. Handles YouTube holds back after a rename
    or a channel's removal may answer 404 too, so they can be reported available
    before they are released. Throttling
    arrives as 429 or a redirect to Google's "sorry" page; any other redirect
    (such as a cookie-consent page) leaves the result unknown.
    """

    slug = "youtube"
    name = "YouTube"
    min_interval = 5.0  # limits are undocumented; stay slow
    color = "FF0000"
    icon_url = "https://i.imgur.com/sBcs6ct.png"
    username_pattern = re.compile(r"[\w.-]{3,30}")
    username_rule = (
        "3-30 letters, digits, underscores, hyphens or periods, without the leading @"
    )

    async def check(self, username: str) -> Availability:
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
