"""Load and validate the service-level configuration file (config.toml)."""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, get_args, get_origin

from loguru import logger
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    Secret,
    SecretBytes,
    SecretStr,
    StringConstraints,
    ValidationError,
    field_validator,
)

if TYPE_CHECKING:
    from pydantic_core import ErrorDetails

    from ballista.services.base import Service

type NonEmptyStr = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1)
]


class ConfigError(Exception):
    """The configuration file is missing or invalid.

    Each entry in ``errors`` names the offending location, e.g. ``services.x[1].delay``.
    """

    def __init__(self, errors: list[str]) -> None:
        """Retain every problem found so they can be reported together."""
        self.errors: list[str] = errors

        super().__init__("\n".join(errors))


class InstanceConfig(BaseModel):
    """Configuration shared by every service instance.

    Services that need extra keys (credentials, regions, ...) subclass this model and
    set it as their ``config_model``; unknown keys are always rejected.
    """

    model_config = ConfigDict(
        frozen=True, extra="forbid", use_attribute_docstrings=True
    )

    usernames: Annotated[
        list[NonEmptyStr],
        Field(min_length=1, json_schema_extra={"uniqueItems": True}),
    ]
    """Usernames to check, highest claim priority first."""

    webhooks: list[HttpUrl] = []
    """Discord webhook URLs that receive this instance's notifications."""

    claim: bool = False
    """Claim usernames as soon as they are found available."""

    check_before_claim: bool | None = None
    """With claim = true: check that a name is available before claiming it (true),
    or try to claim it straight away (false). Leave unset for the service's default."""

    confirmations: Annotated[int, Field(ge=1)] = 3
    """Times in a row a name must look available before you are notified, when
    only low-confidence checks (such as a missing profile page) can see it."""

    delay: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    """Seconds to wait between username queries."""

    @field_validator("usernames")
    @classmethod
    def _reject_duplicates(cls, usernames: list[str]) -> list[str]:
        """Reject usernames listed more than once, which would make priority ambiguous."""
        seen: set[str] = set()
        duplicates: list[str] = []

        for username in usernames:
            if username in seen and username not in duplicates:
                duplicates.append(username)

            seen.add(username)

        if duplicates:
            raise ValueError(f"duplicate usernames: {', '.join(duplicates)}")

        return usernames


@dataclass(frozen=True, slots=True)
class Instance:
    """A validated service instance, ready to be run."""

    service: type[Service[Any]]
    """The service class this instance belongs to."""

    config: InstanceConfig
    """Validated configuration, an instance of the service's ``config_model``."""

    label: str
    """Display name, ``<slug>#<n>`` (``n`` counts from 1 in file order), used in logs
    and notifications."""

    location: str
    """Where the instance is defined in config.toml, e.g. ``services.x[0]``."""


def load_config(
    path: Path, registry: Mapping[str, type[Service[Any]]]
) -> list[Instance]:
    """Read config.toml and validate every instance against its service.

    Raises:
        ConfigError: The file is missing, unreadable, or invalid.
    """
    try:
        with path.open("rb") as file:
            data: dict[str, Any] = tomllib.load(file)
    except FileNotFoundError:
        raise ConfigError(["file not found"]) from None
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError([f"cannot read file: {e}"]) from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError([f"invalid TOML: {e}"]) from None

    return parse_config(data, registry)


def parse_config(
    data: Mapping[str, Any], registry: Mapping[str, type[Service[Any]]]
) -> list[Instance]:
    """Validate parsed TOML data, collecting every error before raising.

    Accepts both ``[[services.<slug>]]`` (array of tables, one per instance) and a
    single ``[services.<slug>]`` table. Logs warnings for valid but suspect settings.
    Usernames that break the service's ``username_pattern`` are not fatal: each is
    logged as an error and left out of its instance, and an instance left with no
    usernames is skipped.

    Raises:
        ConfigError: One or more instances are invalid.
    """
    errors: list[str] = [
        f"{key}: unknown top-level key; expected [services.<slug>] tables"
        for key in data
        if key != "services"
    ]
    instances: list[Instance] = []
    skipped: list[str] = []
    services: object = data.get("services", {})

    if not isinstance(services, dict):
        raise ConfigError([*errors, "services: must be a table"])

    for slug, value in services.items():
        location: str = f"services.{slug}"
        service: type[Service[Any]] | None = registry.get(slug)

        if service is None:
            known: str = ", ".join(sorted(registry)) or "none installed"
            errors.append(
                f"{location}: unknown service '{slug}' (known services: {known})"
            )

            continue

        entries: list[tuple[str, object]]

        if isinstance(value, dict):
            entries = [(location, value)]
        elif isinstance(value, list):
            entries = [(f"{location}[{i}]", entry) for i, entry in enumerate(value)]
        else:
            errors.append(f"{location}: must be a table or an array of tables")

            continue

        for index, (entry_location, entry) in enumerate(entries):
            if not isinstance(entry, dict):
                errors.append(f"{entry_location}: must be a table")

                continue

            try:
                config: InstanceConfig = service.config_model.model_validate(entry)
            except ValidationError as e:
                errors.extend(
                    f"{_format_location(entry_location, error['loc'])}: {error['msg']}"
                    f"{describe_input(service.config_model, error)}"
                    for error in e.errors()
                )

                continue

            if config.claim and not service.supports_claim:
                errors.append(
                    f"{entry_location}.claim: {service.name} does not support claiming"
                )

                continue

            label: str = f"{slug}#{index + 1}"
            valid: InstanceConfig | None = _drop_invalid_usernames(
                service, config, entry_location, label, skipped
            )

            if valid is not None:
                instances.append(Instance(service, valid, label, entry_location))

    if errors:
        raise ConfigError(errors)

    for message in skipped:
        logger.error(message)

    for instance in instances:
        _warn(instance)

    return instances


def _drop_invalid_usernames(
    service: type[Service[Any]],
    config: InstanceConfig,
    location: str,
    label: str,
    skipped: list[str],
) -> InstanceConfig | None:
    """Remove usernames that do not match the service's ``username_pattern``.

    A name the service could never register would otherwise be reported available,
    because the service answers "not found" for it. Each removal is described in
    ``skipped`` (logged once the file is known to be valid); config.toml is left
    as is, so the names come back at the next start. Returns the config without
    them, in the same priority order, or None when no username is left.
    """
    if (pattern := service.username_pattern) is None:
        return config

    rule: str = f"; expected {service.username_rule}" if service.username_rule else ""
    usernames: list[str] = []

    for index, username in enumerate(config.usernames):
        if pattern.fullmatch(username) is not None:
            usernames.append(username)

            continue

        skipped.append(
            f"{location}.usernames[{index}]: not a valid {service.name} username{rule} "
            f"(got {username!r}); skipping it"
        )

    if not usernames:
        skipped.append(f"{location}: no valid usernames left; skipping {label}")

        return None

    if len(usernames) == len(config.usernames):
        return config

    return config.model_copy(update={"usernames": usernames})


def _warn(instance: Instance) -> None:
    """Log valid but probably unintended settings."""
    service: type[Service[Any]] = instance.service
    config: InstanceConfig = instance.config

    if config.delay < service.min_interval:
        logger.warning(
            f"{instance.location}.delay: {config.delay:g}s is below {service.name}'s rate limit; "
            f"queries will be spaced at least {service.min_interval:g}s apart"
        )

    if config.check_before_claim is not None and not config.claim:
        logger.warning(
            f"{instance.location}.check_before_claim: has no effect without claim = true"
        )

    if not config.webhooks:
        logger.warning(
            f"{instance.location}: no webhooks configured; results for {instance.label} will only be logged"
        )


def describe_input(model: type[BaseModel], error: ErrorDetails) -> str:
    """Describe the rejected value of a validation error, e.g. `` (got 'abc')``.

    Returns an empty string when the input is a whole table (a missing key reports
    its parent table, which may hold credentials). Values of fields typed as a
    pydantic secret (``SecretStr`` and friends) are masked.
    """
    value: object = error.get("input")

    if error["type"] == "missing" or isinstance(value, dict):
        return ""

    field: object = error["loc"][0] if error["loc"] else None
    info = model.model_fields.get(field) if isinstance(field, str) else None

    if info is not None and _is_secret(info.annotation):
        return " (got **********)"

    return f" (got {value!r})"


def _is_secret(annotation: object) -> bool:
    """Tell whether a field annotation is, or contains, a pydantic secret type."""
    if isinstance(annotation, type) and issubclass(annotation, SecretStr | SecretBytes):
        return True

    origin: object = get_origin(annotation)

    if isinstance(origin, type) and issubclass(origin, Secret):
        return True

    return any(_is_secret(argument) for argument in get_args(annotation))


def _format_location(base: str, loc: tuple[int | str, ...]) -> str:
    """Render a pydantic error location as a TOML-style path, e.g. ``services.x[0].usernames[2]``."""
    path: str = base

    for part in loc:
        path += f"[{part}]" if isinstance(part, int) else f".{part}"

    return path
