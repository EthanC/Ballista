"""Discord notification building and delivery."""

from datetime import UTC, datetime
from typing import Any

import pytest
from clyde import AllowedMentions, Webhook
from clyde.components import (
    ActionRow,
    Container,
    LinkButton,
    Section,
    TextDisplay,
    Thumbnail,
)
from niquests import AsyncSession

from ballista.notifier import Event, Notifier, build_message, escape
from tests.conftest import FakeConfig, FakeService

URL: str = "https://discord.com/api/webhooks/1/abc"
WHEN: datetime = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


@pytest.fixture
def service() -> FakeService:
    """A FakeService instance (its session is never used)."""
    return FakeService(FakeConfig(usernames=["foo"], delay=0), AsyncSession())


def texts(container: Container) -> list[str]:
    """Every TextDisplay string in the container, including those inside sections."""
    found: list[str] = []

    for component in container.components:
        if isinstance(component, TextDisplay):
            found.append(component.content)
        elif isinstance(component, Section):
            found.extend(text.content for text in component.components)

    return found


def container_of(message: Webhook) -> Container:
    """The single container a notification carries."""
    assert isinstance(message.components, list)

    [container] = message.components

    assert isinstance(container, Container)

    return container


@pytest.mark.parametrize(
    ("event", "header", "body"),
    [
        (
            Event.AVAILABLE,
            "### Username Available",
            "**@foo\\_bar** is available on Fake.",
        ),
        (Event.CLAIMED, "### Username Claimed", "Claimed **@foo\\_bar** on Fake."),
        (
            Event.CLAIM_FAILED,
            "### Claim Failed",
            "Failed to claim **@foo\\_bar** on Fake.",
        ),
        (
            Event.CLAIM_UNCONFIRMED,
            "### Claim Unconfirmed",
            "The claim of **@foo\\_bar** on Fake did not complete cleanly and its "
            "outcome is unknown. Lower-priority names will not be claimed until it "
            "is settled.",
        ),
    ],
)
def test_message_per_event(
    service: FakeService, event: Event, header: str, body: str
) -> None:
    message: Webhook = build_message(
        URL, event, service, "foo_bar", instance="fake#1", timestamp=WHEN
    )
    container: Container = container_of(message)
    content: list[str] = texts(container)

    assert message.url == URL
    assert message.username == "Ballista"
    assert isinstance(message.allowed_mentions, AllowedMentions)
    assert message.allowed_mentions.parse == []
    assert container.accent_color == "5865F2"
    assert content[0] == header
    assert content[1] == body
    assert content[-1] == f"-# fake\\#1 • <t:{int(WHEN.timestamp())}:F>"

    [button] = [
        button
        for row in container.components
        if isinstance(row, ActionRow)
        for button in row.components
    ]

    assert isinstance(button, LinkButton)
    assert button.url == "https://fake.example/foo_bar"
    assert button.label == "View on Fake"


def test_claimed_message_mentions_replaced_name_and_detail(
    service: FakeService,
) -> None:
    message: Webhook = build_message(
        URL,
        Event.CLAIMED,
        service,
        "foo",
        instance="fake#1",
        timestamp=WHEN,
        detail="renamed",
        replaced="bar",
    )

    assert (
        texts(container_of(message))[1]
        == "Claimed **@foo** on Fake. It replaces @bar.\n*renamed*"
    )


def test_long_detail_is_truncated(service: FakeService) -> None:
    message: Webhook = build_message(
        URL,
        Event.CLAIM_FAILED,
        service,
        "foo",
        instance="fake#1",
        timestamp=WHEN,
        detail="*" * 5000,
    )
    body: str = texts(container_of(message))[1]

    assert len(body) < 4000
    assert body.endswith("\\*…*")


def test_short_detail_is_shown_in_full(service: FakeService) -> None:
    detail: str = "ConnectionError: " + "x" * 2000
    message: Webhook = build_message(
        URL,
        Event.CLAIM_FAILED,
        service,
        "foo",
        instance="fake#1",
        timestamp=WHEN,
        detail=detail,
    )

    assert texts(container_of(message))[1].endswith(f"*{escape(detail)}*")


def test_low_confidence_availability_is_marked(service: FakeService) -> None:
    message: Webhook = build_message(
        URL,
        Event.AVAILABLE,
        service,
        "foo_bar",
        instance="fake#1",
        timestamp=WHEN,
        low_confidence=True,
    )

    assert texts(container_of(message))[1] == (
        "**@foo\\_bar** looks available on Fake.\n"
        "-# Low confidence: no reliable check could confirm it, so it may be "
        "reserved or held back."
    )


def test_icon_becomes_a_thumbnail(
    service: FakeService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(FakeService, "icon_url", "https://fake.example/icon.png")

    container: Container = container_of(
        build_message(
            URL, Event.AVAILABLE, service, "foo", instance="fake#1", timestamp=WHEN
        )
    )
    section = container.components[0]

    assert isinstance(section, Section)
    assert isinstance(section.accessory, Thumbnail)
    assert section.accessory.media.url == "https://fake.example/icon.png"


def test_no_button_without_profile_url(
    service: FakeService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(FakeService, "profile_url", lambda self, username: None)

    container: Container = container_of(
        build_message(
            URL, Event.AVAILABLE, service, "foo", instance="fake#1", timestamp=WHEN
        )
    )

    assert not any(
        isinstance(component, ActionRow) for component in container.components
    )


def test_escape() -> None:
    assert escape("a_b*c~d`e|f>g") == "a\\_b\\*c\\~d\\`e\\|f\\>g"
    assert escape("plain") == "plain"


async def test_send_reaches_every_webhook_despite_failures(
    service: FakeService, monkeypatch: pytest.MonkeyPatch, logs: list[tuple[str, str]]
) -> None:
    sent: list[str] = []

    async def execute_async(self: Webhook, *, request_policy: Any = None) -> None:
        if self.url.endswith("/2/bad"):
            raise RuntimeError(f"cannot reach {self.url}")

        sent.append(self.url)

    monkeypatch.setattr(Webhook, "execute_async", execute_async)

    urls: list[str] = [
        "https://discord.com/api/webhooks/1/a",
        "https://discord.com/api/webhooks/2/bad",
        "https://discord.com/api/webhooks/3/c",
    ]

    await Notifier(urls, "fake#1", clock=lambda: WHEN).send(
        Event.AVAILABLE, service, "foo"
    )

    assert sorted(sent) == [urls[0], urls[2]]

    errors: list[str] = [message for level, message in logs if level == "ERROR"]

    assert errors == [
        "fake#1: failed to send 'available' notification for @foo to webhook 2 of 3"
    ]


async def test_send_without_webhooks_does_nothing(
    service: FakeService, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def execute_async(self: Webhook, *, request_policy: Any = None) -> None:
        raise AssertionError("must not send")

    monkeypatch.setattr(Webhook, "execute_async", execute_async)

    await Notifier([], "fake#1").send(Event.AVAILABLE, service, "foo")
