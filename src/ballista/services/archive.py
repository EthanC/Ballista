"""Internet Archive usernames, checked through the Archive's public Metadata API."""

import re
from typing import Any
from urllib.parse import quote

from niquests import Response

from ballista.models import Availability, Confidence
from ballista.ratelimit import RateLimited
from ballista.services.base import Service, check

METADATA: str = "https://archive.org/metadata"
"""Metadata Read API: one item's JSON by identifier; needs no account."""


class InternetArchive(Service):
    """Check Internet Archive usernames.

    An account's username (``@name``) is the identifier of its account item. The
    Archive generates it at signup from the screen name (lowercased, other
    characters turned into underscores) and never changes it, even when the
    screen name is changed later. Usernames are always lowercase and the lookup
    is case-sensitive, so the configured name is lowercased before it is asked
    about.

    ``GET archive.org/metadata/@<name>`` (weak) answers ``{}`` when no item has
    the identifier and the item's JSON when one does. It is a structured API, yet
    only weak evidence, because it answers for the username and not for the
    screen name a signup has to pass: an account renamed to a screen name holds
    it under a different username, so ``{}`` does not prove the name can be
    registered. Nor does it show names the Archive would refuse at signup.

    The Archive's own screen-name validator
    (``/services/account/settings/?action=screenname-available``) answers 401
    without a login, and ``HEAD archive.org/details/@<name>`` answers 200 for
    every name, so neither is used.
    """

    slug = "archive"
    name = "Internet Archive"
    min_interval = 5.0  # limits are undocumented; stay slow
    color = "000000"
    icon_url = "https://i.imgur.com/X033QqU.png"
    # Observed: no username is shorter than 5; identifiers are capped at 100
    # characters, one of them the leading @.
    username_pattern = re.compile(r"[A-Za-z0-9_-]{5,99}")
    username_rule = (
        "5-99 letters, digits, hyphens or underscores, without the leading @"
    )

    @check(Confidence.WEAK)
    async def item(self, username: str) -> Availability:
        """Look the username's account item up in the Metadata API.

        Blind to screen names: one held by an account whose username differs
        still answers ``{}`` here.
        """
        response: Response = await self.session.get(
            _item_url(METADATA, username), allow_redirects=False
        )

        if response.status_code == 429:
            raise RateLimited(self.retry_after(response))

        if response.status_code != 200:
            return Availability.UNKNOWN

        # A body that is not JSON raises here; the runner logs it as UNKNOWN.
        data: Any = response.json()

        match data:
            case {"metadata": dict()} | {"dir": str()}:
                return Availability.UNAVAILABLE
            case dict() if not data:
                return Availability.AVAILABLE
            case _:
                return Availability.UNKNOWN

    def profile_url(self, username: str) -> str | None:
        """Link to the username's Internet Archive profile."""
        return _item_url("https://archive.org/details", username)


def _item_url(base: str, username: str) -> str:
    """Address the account item of ``username`` under ``base``."""
    return f"{base}/@{quote(username.lower(), safe='')}"
