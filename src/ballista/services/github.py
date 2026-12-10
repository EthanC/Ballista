"""GitHub usernames, checked through the REST API and public profile pages."""

import re
from typing import Any
from urllib.parse import quote

from niquests import Response

from ballista.models import Availability, Confidence
from ballista.ratelimit import RateLimited
from ballista.services.base import Service, check

API: str = "https://api.github.com/users"
"""REST endpoint for one account by login; needs no token."""

API_HEADERS: dict[str, str] = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}


class GitHub(Service):
    """Check GitHub usernames, which users and organizations share.

    Both checks are blind to hidden, suspended and recently deleted accounts,
    whose names answer "not found" before GitHub releases them, so those can be
    reported available.

    * ``GET api.github.com/users/<name>`` (reliable): 200 with the account, 404
      without one. Unauthenticated callers get 60 requests an hour per IP; an
      exhausted quota answers 403 (or 429) with ``X-RateLimit-Remaining: 0`` and a
      reset time, and secondary limits answer 403 with ``Retry-After``.
    * ``HEAD github.com/<name>`` (weak): 200 for a user or organization, 404
      without one. Reserved routes answer 200 (``about``) or a redirect
      (``settings``, ``pulls``), and the API answers 404 for them, so a redirect
      counts as taken: otherwise the API alone would report them available.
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

    # Documented: 60 unauthenticated REST requests an hour per IP.
    @check(Confidence.RELIABLE, min_interval=60.0)
    async def api(self, username: str) -> Availability:
        """Look the name up as a user or organization in the REST API."""
        response: Response = await self.session.get(
            f"{API}/{quote(username, safe='')}",
            headers=API_HEADERS,
            allow_redirects=False,
        )

        if response.status_code == 429 or (
            response.status_code == 403
            and (
                response.headers.get("X-RateLimit-Remaining") == "0"
                or "Retry-After" in response.headers
            )
        ):
            raise RateLimited(self.retry_after(response))

        if response.status_code == 404:
            return Availability.AVAILABLE

        if response.status_code != 200:
            return Availability.UNKNOWN

        # A body that is not JSON raises here; the runner logs it as UNKNOWN.
        data: Any = response.json()

        match data:
            case {"login": str(login)} if login.casefold() == username.casefold():
                return Availability.UNAVAILABLE
            case _:
                return Availability.UNKNOWN

    @check(Confidence.WEAK)
    async def profile(self, username: str) -> Availability:
        """Read the status of the name's profile page, without its body."""
        response: Response = await self.session.head(
            f"https://github.com/{quote(username, safe='')}", allow_redirects=False
        )

        if response.status_code == 429:
            raise RateLimited(self.retry_after(response))

        if response.status_code == 404:
            return Availability.AVAILABLE

        # A redirect is a reserved route (to the login page or elsewhere on the site).
        if response.status_code == 200 or response.status_code in range(300, 400):
            return Availability.UNAVAILABLE

        return Availability.UNKNOWN

    def profile_url(self, username: str) -> str | None:
        """Link to the name's GitHub profile."""
        return f"https://github.com/{quote(username, safe='')}"
