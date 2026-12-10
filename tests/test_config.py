"""config.toml loading and validation."""

import re
from pathlib import Path
from textwrap import dedent
from typing import Any

import pytest

from ballista.config import ConfigError, Instance, load_config, parse_config
from ballista.models import Availability, Confidence
from ballista.services import registry
from ballista.services.base import Service, check
from tests.conftest import FakeConfig, FakeService, NoClaimService


def write(tmp_path: Path, text: str) -> Path:
    """Write a config.toml and return its path."""
    path: Path = tmp_path / "config.toml"

    path.write_text(dedent(text), encoding="utf-8")

    return path


def errors_for(data: dict[str, Any]) -> list[str]:
    """Return the ConfigError messages raised for ``data``."""
    with pytest.raises(ConfigError) as caught:
        parse_config(data, registry())

    return caught.value.errors


def test_name_key_is_rejected() -> None:
    assert errors_for(
        {"services": {"fake": {"name": "snipe", "usernames": ["a"], "delay": 1}}}
    ) == ["services.fake.name: Extra inputs are not permitted (got 'snipe')"]


def test_valid_multi_instance_file(tmp_path: Path) -> None:
    path: Path = write(
        tmp_path,
        """
        [[services.fake]]
        usernames = ["foo", "bar"]
        webhooks = ["https://discord.com/api/webhooks/1/abc"]
        claim = true
        delay = 30

        [[services.fake]]
        usernames = ["baz"]
        delay = 120.5

        [[services.noclaim]]
        usernames = ["qux"]
        webhooks = ["https://discord.com/api/webhooks/2/def"]
        delay = 10
        """,
    )

    instances: list[Instance] = load_config(path, registry())

    assert [(i.service, i.label, i.location) for i in instances] == [
        (FakeService, "fake#1", "services.fake[0]"),
        (FakeService, "fake#2", "services.fake[1]"),
        (NoClaimService, "noclaim#1", "services.noclaim[0]"),
    ]

    first = instances[0].config

    assert first.usernames == ["foo", "bar"]
    assert [str(url) for url in first.webhooks] == [
        "https://discord.com/api/webhooks/1/abc"
    ]
    assert first.claim is True
    assert first.delay == 30
    assert instances[1].config.claim is False
    assert instances[1].config.webhooks == []
    assert instances[1].config.delay == 120.5


def test_single_table_form(tmp_path: Path) -> None:
    path: Path = write(
        tmp_path,
        """
        [services.fake]
        usernames = ["foo"]
        delay = 5
        """,
    )

    [instance] = load_config(path, registry())

    assert instance.label == "fake#1"
    assert instance.location == "services.fake"
    assert instance.config.usernames == ["foo"]


def test_empty_file_has_no_instances(tmp_path: Path) -> None:
    assert load_config(write(tmp_path, ""), registry()) == []


def test_service_specific_keys_are_typed() -> None:
    [instance] = parse_config(
        {"services": {"fake": [{"usernames": ["foo"], "delay": 1, "token": "secret"}]}},
        registry(),
    )

    assert isinstance(instance.config, FakeConfig)
    assert instance.config.token == "secret"


def test_usernames_are_stripped() -> None:
    [instance] = parse_config(
        {"services": {"fake": {"usernames": ["  foo "], "delay": 1}}}, registry()
    )

    assert instance.config.usernames == ["foo"]


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as caught:
        load_config(tmp_path / "missing.toml", registry())

    assert caught.value.errors == ["file not found"]


def test_invalid_toml(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(write(tmp_path, "[services.fake\n"), registry())


def test_unknown_service_lists_known_slugs() -> None:
    known: str = ", ".join(sorted(registry()))

    assert "fake, " in known
    assert errors_for({"services": {"nope": {"usernames": ["a"], "delay": 1}}}) == [
        f"services.nope: unknown service 'nope' (known services: {known})"
    ]


def test_invalid_values_name_their_location() -> None:
    errors: list[str] = errors_for(
        {
            "services": {
                "fake": [
                    {"usernames": ["a"], "delay": 1},
                    {"usernames": ["a", ""], "delay": -1, "webhooks": ["not a url"]},
                ]
            }
        }
    )

    assert any(e.startswith("services.fake[1].delay: ") for e in errors)
    assert any(e.startswith("services.fake[1].usernames[1]: ") for e in errors)
    assert any(e.startswith("services.fake[1].webhooks[0]: ") for e in errors)
    assert not any(e.startswith("services.fake[0]") for e in errors)


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"delay": 1}, "services.fake.usernames: Field required"),
        (
            {"usernames": [], "delay": 1},
            "services.fake.usernames: List should have at least 1 item",
        ),
        ({"usernames": ["a"]}, "services.fake.delay: Field required"),
        ({"usernames": ["a"], "delay": float("inf")}, "services.fake.delay: "),
        ({"usernames": ["a", "b", "a"], "delay": 1}, "duplicate usernames: a"),
        (
            {"usernames": ["a"], "delay": 1, "typo": True},
            "services.fake.typo: Extra inputs",
        ),
    ],
)
def test_instance_validation(entry: dict[str, Any], expected: str) -> None:
    errors: list[str] = errors_for({"services": {"fake": entry}})

    assert len(errors) == 1
    assert expected in errors[0]


def test_claim_on_service_without_claim_support() -> None:
    assert errors_for(
        {"services": {"noclaim": {"usernames": ["a"], "delay": 10, "claim": True}}}
    ) == ["services.noclaim.claim: No Claim does not support claiming"]


@pytest.fixture
def patterned() -> type[Service]:
    """Register a service whose usernames must be lowercase letters."""

    class Patterned(Service):
        slug = "patterned"
        name = "Patterned"
        min_interval = 1
        username_pattern = re.compile(r"[a-z]+")
        username_rule = "lowercase letters"

        @check(Confidence.WEAK)
        async def profile(self, username: str) -> Availability:
            return Availability.UNKNOWN

    return Patterned


def logged_errors(logs: list[tuple[str, str]]) -> list[str]:
    """Messages logged at ERROR level."""
    return [message for level, message in logs if level == "ERROR"]


@pytest.mark.usefixtures("patterned")
def test_invalid_usernames_are_logged_and_left_out(
    logs: list[tuple[str, str]],
) -> None:
    [instance] = parse_config(
        {
            "services": {
                "patterned": {
                    "usernames": ["fine", "Bad", "ok", "no_way"],
                    "delay": 3,
                    "webhooks": ["https://discord.com/api/webhooks/1/abc"],
                }
            }
        },
        registry(),
    )

    assert instance.label == "patterned#1"
    assert instance.config.usernames == ["fine", "ok"]
    assert instance.config.delay == 3
    assert logged_errors(logs) == [
        "services.patterned.usernames[1]: not a valid Patterned username; "
        "expected lowercase letters (got 'Bad'); skipping it",
        "services.patterned.usernames[3]: not a valid Patterned username; "
        "expected lowercase letters (got 'no_way'); skipping it",
    ]


@pytest.mark.usefixtures("patterned")
def test_instance_without_valid_usernames_is_skipped(
    logs: list[tuple[str, str]],
) -> None:
    instances: list[Instance] = parse_config(
        {
            "services": {
                "patterned": [
                    {"usernames": ["ok"], "delay": 1},
                    {"usernames": ["Bad", "no_way"], "delay": 1},
                    {"usernames": ["fine"], "delay": 1},
                ]
            }
        },
        registry(),
    )

    assert [instance.label for instance in instances] == ["patterned#1", "patterned#3"]
    assert logged_errors(logs) == [
        "services.patterned[1].usernames[0]: not a valid Patterned username; "
        "expected lowercase letters (got 'Bad'); skipping it",
        "services.patterned[1].usernames[1]: not a valid Patterned username; "
        "expected lowercase letters (got 'no_way'); skipping it",
        "services.patterned[1]: no valid usernames left; skipping patterned#2",
    ]


@pytest.mark.usefixtures("patterned")
def test_invalid_usernames_are_not_logged_when_the_file_is_invalid(
    logs: list[tuple[str, str]],
) -> None:
    assert errors_for(
        {
            "services": {
                "patterned": [
                    {"usernames": ["Bad"], "delay": 1},
                    {"usernames": ["ok"], "delay": 1, "claim": True},
                ]
            }
        }
    ) == ["services.patterned[1].claim: Patterned does not support claiming"]
    assert logged_errors(logs) == []


def test_username_pattern_without_rule(
    patterned: type[Service],
    monkeypatch: pytest.MonkeyPatch,
    logs: list[tuple[str, str]],
) -> None:
    monkeypatch.setattr(patterned, "username_rule", None)

    parse_config(
        {"services": {"patterned": {"usernames": ["ok", "Bad"], "delay": 1}}},
        registry(),
    )

    assert logged_errors(logs) == [
        "services.patterned.usernames[1]: not a valid Patterned username "
        "(got 'Bad'); skipping it"
    ]


@pytest.mark.usefixtures("patterned")
def test_matching_usernames_are_accepted() -> None:
    [instance] = parse_config(
        {"services": {"patterned": {"usernames": [" ok "], "delay": 1}}}, registry()
    )

    assert instance.config.usernames == ["ok"]


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"services": []}, "services: must be a table"),
        (
            {"services": {"fake": 3}},
            "services.fake: must be a table or an array of tables",
        ),
        ({"services": {"fake": [3]}}, "services.fake[0]: must be a table"),
        ({"service": {}}, "service: unknown top-level key"),
    ],
)
def test_structural_errors(data: dict[str, Any], expected: str) -> None:
    errors: list[str] = errors_for(data)

    assert any(error.startswith(expected) for error in errors), errors


def test_all_errors_are_reported_together() -> None:
    errors: list[str] = errors_for(
        {
            "services": {
                "nope": {},
                "fake": [{"usernames": ["a"], "delay": -1}, {"delay": 1}],
            }
        }
    )

    assert len(errors) == 3


def test_warnings_for_low_delay_and_missing_webhooks(
    logs: list[tuple[str, str]],
) -> None:
    parse_config(
        {
            "services": {
                "fake": [
                    {"usernames": ["a"], "delay": 0.5},
                    {
                        "usernames": ["b"],
                        "delay": 5,
                        "webhooks": ["https://discord.com/api/webhooks/1/abc"],
                    },
                ]
            }
        },
        registry(),
    )

    warnings: list[str] = [message for level, message in logs if level == "WARNING"]

    assert len(warnings) == 2
    assert warnings[0].startswith(
        "services.fake[0].delay: 0.5s is below Fake's rate limit"
    )
    assert warnings[1].startswith("services.fake[0]: no webhooks configured")


def test_claim_mode_and_confirmations_defaults() -> None:
    instance: Instance = parse_config(
        {"services": {"fake": {"usernames": ["a"], "delay": 1}}}, registry()
    )[0]

    assert instance.config.check_before_claim is None
    assert instance.config.confirmations == 3


def test_confirmations_must_be_positive() -> None:
    errors: list[str] = errors_for(
        {"services": {"fake": {"usernames": ["a"], "delay": 1, "confirmations": 0}}}
    )

    assert errors == [
        "services.fake.confirmations: Input should be greater than or equal to 1 "
        "(got 0)"
    ]


def test_warning_for_check_before_claim_without_claim(
    logs: list[tuple[str, str]],
) -> None:
    parse_config(
        {
            "services": {
                "fake": {
                    "usernames": ["a"],
                    "delay": 5,
                    "webhooks": ["https://discord.com/api/webhooks/1/abc"],
                    "check_before_claim": False,
                }
            }
        },
        registry(),
    )

    assert [message for level, message in logs if level == "WARNING"] == [
        "services.fake.check_before_claim: has no effect without claim = true"
    ]
