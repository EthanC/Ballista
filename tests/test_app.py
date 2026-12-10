"""Ballista orchestrator startup."""

import pytest

from ballista.app import Ballista


async def test_invalid_settings_name_the_key_and_value(
    monkeypatch: pytest.MonkeyPatch, logs: list[tuple[str, str]]
) -> None:
    monkeypatch.setenv("LOG_DISCORD_WEBHOOK_URL", "discord.com/api/webhooks/123/abc")

    assert await Ballista()._main() == 1

    errors: list[str] = [message for level, message in logs if level == "ERROR"]

    assert len(errors) == 1
    assert "LOG_DISCORD_WEBHOOK_URL" in errors[0]
    assert "(got 'discord.com/api/webhooks/123/abc')" in errors[0]
