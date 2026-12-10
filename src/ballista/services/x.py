"""X usernames, checked through the endpoint X's own signup form uses and profile
pages."""

import re
from typing import Any
from urllib.parse import quote

from niquests import Response

from ballista.models import Availability, Confidence
from ballista.ratelimit import RateLimited
from ballista.services.base import Service, check

ENDPOINT: str = "https://api.x.com/i/users/username_available.json"


class X(Service):
    """Check X usernames.

    * ``GET api.x.com/i/users/username_available.json?username=<name>``
      (reliable) needs no account and answers JSON such as
      ``{"valid": true, "reason": "available"}``. ``valid`` is false for a taken
      name (``taken``, including suspended accounts), a name containing a word X
      bans (``contains_banned_word``, e.g. ``twitter`` or ``admin``) and a
      malformed one, so names that can never be registered are never reported
      available. The endpoint is undocumented and may change without notice.
    * ``HEAD x.com/<name>`` (weak): 200 when an account holds the name, 404 when
      none does. App routes answer 200 (``settings``) or a redirect (``home``),
      so they never look available.
    """

    slug = "x"
    name = "X"
    min_interval = 5.0  # limits are undocumented; stay slow
    color = "1D9BF0"
    icon_url = "https://i.imgur.com/hZbC8my.png"
    username_pattern = re.compile(r"[A-Za-z0-9_]{5,15}")
    username_rule = "5-15 letters, digits or underscores"

    @check(Confidence.RELIABLE)
    async def validator(self, username: str) -> Availability:
        """Ask X's signup validator whether the name can be registered."""
        response: Response = await self.session.get(
            ENDPOINT, params={"username": username}, allow_redirects=False
        )

        if response.status_code == 429:
            raise RateLimited(self.retry_after(response))

        if response.status_code != 200:
            return Availability.UNKNOWN

        # A body that is not JSON raises here; the runner logs it as UNKNOWN.
        data: Any = response.json()

        match data:
            case {"valid": True}:
                return Availability.AVAILABLE
            case {"valid": False}:
                return Availability.UNAVAILABLE
            case _:
                return Availability.UNKNOWN

    @check(Confidence.WEAK)
    async def profile(self, username: str) -> Availability:
        """Read the status of the name's profile page, without its body."""
        response: Response = await self.session.head(
            f"https://x.com/{quote(username, safe='')}", allow_redirects=False
        )

        if response.status_code == 429:
            raise RateLimited(self.retry_after(response))

        if response.status_code == 404:
            return Availability.AVAILABLE

        if response.status_code == 200:
            return Availability.UNAVAILABLE

        return Availability.UNKNOWN

    def profile_url(self, username: str) -> str | None:
        """Link to the name's X profile."""
        return f"https://x.com/{quote(username, safe='')}"
