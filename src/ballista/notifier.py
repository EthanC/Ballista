"""Discord notifications for availability and claim events."""

import asyncio
import re
import string
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from clyde import AllowedMentions, Markdown, RequestPolicy, Timestamp, Webhook
from clyde.components import (
    ActionRow,
    Container,
    LinkButton,
    Section,
    Seperator,
    SeperatorSpacing,
    TextDisplay,
    Thumbnail,
    UnfurledMediaItem,
)
from loguru import logger

from ballista.services.base import Service

REQUEST_POLICY: RequestPolicy = RequestPolicy(
    connect_timeout=5, read_timeout=10, max_rate_limit_retries=3, total_timeout=30
)

MAX_DETAIL_LENGTH: int = 3000
"""Longest ``detail`` shown in a notification, after markdown escaping.

Leaves room for the rest of the message within Discord's 4,000-character limit on
a message's text; longer details are cut rather than having the message rejected.
"""

_MARKDOWN: re.Pattern[str] = re.compile(f"([{re.escape(string.punctuation)}])")


class Event(StrEnum):
    """Kinds of notification an instance can send."""

    AVAILABLE = "available"
    CLAIMED = "claimed"
    CLAIM_FAILED = "claim failed"
    CLAIM_UNCONFIRMED = "claim unconfirmed"


_HEADERS: dict[Event, str] = {
    Event.AVAILABLE: "Username Available",
    Event.CLAIMED: "Username Claimed",
    Event.CLAIM_FAILED: "Claim Failed",
    Event.CLAIM_UNCONFIRMED: "Claim Unconfirmed",
}


def build_message(
    url: str,
    event: Event,
    service: Service[Any],
    username: str,
    *,
    instance: str,
    timestamp: datetime,
    detail: str | None = None,
    replaced: str | None = None,
    low_confidence: bool = False,
) -> Webhook:
    """Build a Components v2 message for one event, addressed to one webhook.

    Args:
        url: Discord webhook URL.
        event: What happened.
        service: The instance's service (name, color, icon and profile URL).
        username: The username the event is about.
        instance: Instance label, shown in the footer.
        timestamp: When the event happened.
        detail: Optional reason, e.g. why a claim failed. Shown in full unless it
            exceeds ``MAX_DETAIL_LENGTH`` characters once escaped.
        replaced: For ``CLAIMED``, the lower-priority name this claim replaces.
        low_confidence: For ``AVAILABLE``, no reliable check confirmed it.
    """
    name: str = service.name
    handle: str = Markdown.bold(f"@{escape(username)}")
    body: str

    match event:
        case Event.AVAILABLE if low_confidence:
            body = f"{handle} looks available on {escape(name)}.\n" + Markdown.subtext(
                "Low confidence: no reliable check could confirm it, so it may "
                "be reserved or held back."
            )
        case Event.AVAILABLE:
            body = f"{handle} is available on {escape(name)}."
        case Event.CLAIMED:
            body = f"Claimed {handle} on {escape(name)}."

            if replaced:
                body += f" It replaces @{escape(replaced)}."
        case Event.CLAIM_FAILED:
            body = f"Failed to claim {handle} on {escape(name)}."
        case Event.CLAIM_UNCONFIRMED:
            body = (
                f"The claim of {handle} on {escape(name)} did not complete cleanly "
                "and its outcome is unknown. Lower-priority names will not be "
                "claimed until it is settled."
            )

    if detail:
        body += f"\n{Markdown.italics(_truncate(escape(detail), MAX_DETAIL_LENGTH))}"

    text: list[TextDisplay] = [
        TextDisplay(content=Markdown.header_3(_HEADERS[event])),
        TextDisplay(content=body),
    ]
    container: Container = Container(
        components=(
            [
                Section(
                    components=text,
                    accessory=Thumbnail(media=UnfurledMediaItem(url=service.icon_url)),
                )
            ]
            if service.icon_url
            else [*text]
        )
    )

    if profile := service.profile_url(username):
        container.add_component(
            ActionRow(
                components=[LinkButton(label=f"View on {name}"[:80], url=profile)]
            )
        )

    container.add_component(
        [
            Seperator(divider=True, spacing=SeperatorSpacing.SMALL),
            TextDisplay(
                content=Markdown.subtext(
                    f"{escape(instance)} • {Timestamp.long_date_time(timestamp)}"
                )
            ),
        ]
    )

    if service.color:
        container.set_accent_color(service.color)

    webhook: Webhook = Webhook(url=url)

    webhook.set_username("Ballista")
    webhook.set_allowed_mentions(AllowedMentions(parse=[]))
    webhook.add_component(container)

    return webhook


def escape(text: str) -> str:
    """Escape Discord markdown so usernames and details render literally."""
    return _MARKDOWN.sub(r"\\\1", text)


def _truncate(escaped: str, limit: int) -> str:
    """Cut escaped markdown to ``limit`` characters without leaving a dangling backslash."""
    if len(escaped) <= limit:
        return escaped

    cut: str = escaped[: limit - 1]

    if (len(cut) - len(cut.rstrip("\\"))) % 2:
        cut = cut[:-1]

    return f"{cut}…"


class Notifier:
    """Send an instance's notifications to each of its webhooks.

    Delivery failures are logged per webhook and never raised to the caller.
    """

    def __init__(
        self,
        webhooks: Sequence[str],
        instance: str,
        *,
        request_policy: RequestPolicy = REQUEST_POLICY,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Bind the notifier to an instance's webhooks and label."""
        self.webhooks: list[str] = list(webhooks)
        self.instance: str = instance
        self.request_policy: RequestPolicy = request_policy

        self._clock: Callable[[], datetime] = clock

    async def send(
        self,
        event: Event,
        service: Service[Any],
        username: str,
        *,
        detail: str | None = None,
        replaced: str | None = None,
        low_confidence: bool = False,
    ) -> None:
        """Send one event to every webhook concurrently."""
        if not self.webhooks:
            return

        timestamp: datetime = self._clock()

        async with asyncio.TaskGroup() as group:
            for index, url in enumerate(self.webhooks, start=1):
                group.create_task(
                    self._deliver(
                        index,
                        url,
                        event,
                        service,
                        username,
                        timestamp,
                        detail,
                        replaced,
                        low_confidence,
                    )
                )

    async def _deliver(
        self,
        index: int,
        url: str,
        event: Event,
        service: Service[Any],
        username: str,
        timestamp: datetime,
        detail: str | None,
        replaced: str | None,
        low_confidence: bool,
    ) -> None:
        """Build and send one message, logging instead of raising on failure."""
        try:
            message: Webhook = build_message(
                url,
                event,
                service,
                username,
                instance=self.instance,
                timestamp=timestamp,
                detail=detail,
                replaced=replaced,
                low_confidence=low_confidence,
            )

            await message.execute_async(request_policy=self.request_policy)
        except Exception as e:
            logger.opt(exception=e).error(
                f"{self.instance}: failed to send '{event}' notification for @{username} "
                f"to webhook {index} of {len(self.webhooks)}"
            )

            return

        logger.debug(
            f"{self.instance}: sent '{event}' notification for @{username} "
            f"to webhook {index} of {len(self.webhooks)}"
        )
