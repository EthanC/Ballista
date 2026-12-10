"""Application-wide settings, read from environment variables and an optional .env file."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BeforeValidator, HttpUrl
from pydantic_settings import BaseSettings, SettingsConfigDict


def _uppercase(value: object) -> object:
    """Accept log levels in any case."""
    return value.upper() if isinstance(value, str) else value


type LogLevel = Annotated[
    Literal["TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"],
    BeforeValidator(_uppercase),
]


class Settings(BaseSettings):
    """App-wide configuration. Per-instance configuration lives in config.toml."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
    )

    log_level: LogLevel = "INFO"
    """Minimum level written to the console."""

    log_discord_webhook_url: HttpUrl | None = None
    """Discord webhook that receives log records, if set."""

    log_discord_webhook_level: LogLevel = "WARNING"
    """Minimum level forwarded to the Discord log webhook."""

    config_path: Path = Path("config.toml")
    """Location of the service configuration file."""

    run_once: bool = False
    """Make one pass over every instance, then exit, instead of looping forever."""
