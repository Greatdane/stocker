"""Runtime settings, read from ``STOCKER_``-prefixed environment variables."""

from pathlib import Path
from typing import Annotated, Literal

from babel import Locale, UnknownLocaleError
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="STOCKER_")

    data_dir: Path = Path("data")
    # NoDecode: the environment value is a comma-separated string, not JSON.
    allowed_hosts: Annotated[list[str], NoDecode] = []
    provider: Literal["yfinance", "fake"] = "yfinance"
    # Never more often than every 30 seconds: each check asks the provider for every symbol.
    alert_interval_seconds: int = Field(default=120, ge=30)
    secret_key: str | None = None
    locale: str = "en_GB"
    scheduler_enabled: bool = True
    # The address and port ``stocker serve`` listens on. This machine only, unless told
    # otherwise: there is no login. The container image sets the host to 0.0.0.0.
    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)

    @field_validator("allowed_hosts", mode="before")
    @classmethod
    def _split_comma_separated(cls, value: object) -> object:
        if isinstance(value, str):
            return [host.strip() for host in value.split(",") if host.strip()]
        return value

    @field_validator("locale")
    @classmethod
    def _known_locale(cls, value: str) -> str:
        """Accept ``en_GB`` or ``en-GB`` and return the underscore form Babel uses."""
        try:
            return str(Locale.parse(value.replace("-", "_")))
        except (UnknownLocaleError, ValueError):
            raise ValueError(
                f"{value!r} is not a locale Stocker knows. Use a form like en_GB or de_DE."
            ) from None
