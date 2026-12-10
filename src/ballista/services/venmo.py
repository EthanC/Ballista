"""Venmo usernames, checked through Venmo's public user API and profile pages."""

import re
from typing import Any
from urllib.parse import quote

from niquests import Response

from ballista.models import Availability, Confidence
from ballista.ratelimit import RateLimited
from ballista.services.base import Service, check

API: str = "https://api.venmo.com/v1/users"
"""Public profile endpoint, by username or numeric user ID; needs no account."""

NOT_FOUND: int = 283
"""Venmo's error code for "Resource not found."."""


class Venmo(Service):
    """Check Venmo usernames.

    * ``GET api.venmo.com/v1/users/<name>`` (reliable): 200 with the public
      profile (``{"data": {"username": ...}}``) when an account holds the name,
      400 with error code 283 when none does. It also accepts numeric user IDs,
      so a profile whose ``username`` differs from the name asked about leaves
      the result unknown. The endpoint is undocumented and may change without
      notice.
    * ``HEAD venmo.com/u/<name>`` (weak): 200 when an account holds the name, 404
      when none does.
    """

    slug = "venmo"
    name = "Venmo"
    min_interval = 5.0  # limits are undocumented; stay slow
    color = "008CFF"
    icon_url = "https://i.imgur.com/F2Vsv73.png"
    username_pattern = re.compile(r"[A-Za-z0-9_-]{5,30}")
    username_rule = "5-30 letters, digits, hyphens or underscores"

    @check(Confidence.RELIABLE)
    async def api(self, username: str) -> Availability:
        """Look the name up in Venmo's public user API."""
        response: Response = await self.session.get(
            f"{API}/{quote(username, safe='')}", allow_redirects=False
        )

        if response.status_code == 429:
            raise RateLimited(self.retry_after(response))

        if response.status_code not in (200, 400):
            return Availability.UNKNOWN

        # A body that is not JSON raises here; the runner logs it as UNKNOWN.
        data: Any = response.json()

        match response.status_code, data:
            case 200, {"data": {"username": str(found)}} if (
                found.casefold() == username.casefold()
            ):
                return Availability.UNAVAILABLE
            case 400, {"error": {"code": code}} if code == NOT_FOUND:
                return Availability.AVAILABLE
            case _:
                return Availability.UNKNOWN

    @check(Confidence.WEAK)
    async def profile(self, username: str) -> Availability:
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
