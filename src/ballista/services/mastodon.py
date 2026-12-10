"""Mastodon usernames on mastodon.social, checked through its account APIs and
profile pages."""

import re
from urllib.parse import quote

from niquests import Response

from ballista.models import Availability, Confidence
from ballista.ratelimit import RateLimited
from ballista.services.base import Service, check

SERVER: str = "https://mastodon.social"
HOST: str = "mastodon.social"


class Mastodon(Service):
    """Check usernames on the mastodon.social server.

    Each check answers 200 when a local account holds the name and 404 when none
    does; names the server reserves without an account behind them may answer 404
    too, so they can be reported available. Rate limits arrive as 429 with an
    ISO 8601 ``X-RateLimit-Reset``.

    * ``GET /api/v1/accounts/lookup?acct=<name>`` (reliable): the account as JSON.
    * ``GET /.well-known/webfinger?resource=acct:<name>@mastodon.social``
      (reliable): the account's WebFinger record, served by a separate endpoint.
    * ``HEAD /@<name>`` (weak): the profile page.
    """

    slug = "mastodon"
    name = "Mastodon"
    min_interval = 1.0  # documented: 300 unauthenticated API requests per 5 minutes
    color = "6364FF"
    icon_url = "https://i.imgur.com/Xh51yxT.png"
    username_pattern = re.compile(r"[A-Za-z0-9_]{1,30}")
    username_rule = "1-30 letters, digits or underscores"

    @check(Confidence.RELIABLE)
    async def lookup(self, username: str) -> Availability:
        """Look the name up as a local account in the REST API."""
        return _status(
            await self.session.get(
                f"{SERVER}/api/v1/accounts/lookup",
                params={"acct": username},
                allow_redirects=False,
            )
        )

    @check(Confidence.RELIABLE)
    async def webfinger(self, username: str) -> Availability:
        """Resolve the name's WebFinger address on the server."""
        return _status(
            await self.session.get(
                f"{SERVER}/.well-known/webfinger",
                params={"resource": f"acct:{username}@{HOST}"},
                allow_redirects=False,
            )
        )

    @check(Confidence.WEAK)
    async def profile(self, username: str) -> Availability:
        """Read the status of the name's profile page, without its body."""
        return _status(
            await self.session.head(
                f"{SERVER}/@{quote(username, safe='')}", allow_redirects=False
            )
        )

    def profile_url(self, username: str) -> str | None:
        """Link to the name's profile on mastodon.social."""
        return f"{SERVER}/@{quote(username, safe='')}"


def _status(response: Response) -> Availability:
    """Map a mastodon.social response: 404 free, 200 taken, 429 rate limited.

    Raises:
        RateLimited: The server answered 429.
    """
    if response.status_code == 429:
        raise RateLimited(Service.retry_after(response))

    if response.status_code == 404:
        return Availability.AVAILABLE

    if response.status_code == 200:
        return Availability.UNAVAILABLE

    return Availability.UNKNOWN
