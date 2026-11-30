"""Runtime settings, read from ``STOCKER_``-prefixed environment variables."""

from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from babel import Locale, UnknownLocaleError
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="STOCKER_")

    data_dir: Path = Path("data")
    # NoDecode: the environment value is a comma-separated string, not JSON.
    allowed_hosts: Annotated[list[str], NoDecode] = []
    # ``yfinance`` means the real providers, of which Yahoo is the first; ``fake`` means
    # made-up stocks at made-up prices, with nothing asked of anyone.
    provider: Literal["yfinance", "fake"] = "yfinance"
    # Never more often than every 30 seconds: each check asks the provider for every symbol.
    alert_interval_seconds: int = Field(default=120, ge=30)
    # repr=False: never in what the settings print of themselves.
    secret_key: str | None = Field(default=None, repr=False)
    locale: str = "en_GB"
    scheduler_enabled: bool = True
    # The address and port ``stocker serve`` listens on. This machine only, unless told
    # otherwise: there is no login. The container image sets the host to 0.0.0.0.
    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    # How many symbols go into one request to a provider.
    quote_batch_size: int = Field(default=50, ge=1, le=200)
    # A quote younger than this is not fetched again.
    quote_cache_seconds: int = Field(default=60, ge=0)
    # A live exchange rate younger than this is not fetched again.
    fx_live_cache_seconds: int = Field(default=900, ge=0)
    # An exchange rate dated more than this many days before the day it is wanted for is
    # not used: neither an earlier day's rate for a trade date, nor a daily or stored
    # rate in place of a current one.
    fx_max_rate_age_days: int = Field(default=7, ge=0)
    # The exchange rate for a past day is stored for good only once that day is at least
    # this many days past, in UTC: by then the day is over everywhere and its rates
    # have been published in full. Never less than 1, so today's rate is never stored so.
    fx_final_after_days: int = Field(default=2, ge=1)
    # How long a provider is left alone after it refuses a request. The time doubles with
    # each refusal in a row, up to the maximum, and starts again after an answer.
    backoff_initial_seconds: int = Field(default=60, ge=1)
    backoff_max_seconds: int = Field(default=3600, ge=1)
    # A provider that says how long to stay away is believed, beyond the maximum above, but
    # never for longer than this.
    backoff_ceiling_hours: int = Field(default=24, ge=1)
    # A stored price series, daily or within the day, that was last fetched whole more
    # than this many days ago is fetched whole again instead of being added to.
    history_refetch_days: int = Field(default=7, ge=1)
    # How many days of 30-minute and 5-minute prices are fetched and kept.
    history_intraday_days: int = Field(default=10, ge=1)
    # Stored 30-minute and 5-minute prices whose newest bar is older than this are brought
    # up to date before they are used, and no stored series is asked for more often.
    history_recheck_minutes: int = Field(default=30, ge=0)
    # Before an alert fires on a price that has moved far from the previous close, or
    # on one whose previous close is not known, the stock's splits are fetched again if
    # they were last fetched more than this many minutes ago. Whatever this is, they are
    # fetched before the first alert of each day at the stock's exchange fires.
    split_guard_minutes: int = Field(default=30, ge=1)
    # An alert held back because its stock's splits could not be fetched is held for no
    # longer than this many minutes, counted from the first time it was held. After that
    # it fires on the price alone, and says its splits could not be checked.
    split_guard_hold_minutes: int = Field(default=60, ge=1)
    # How often the splits and dividends of every instrument that is held, watched,
    # pinned or has an alert are fetched, and the stored daily prices of each brought up to date.
    daily_sync_hours: int = Field(default=24, ge=1)
    # How often an open page asks for its prices again. The quote cache still decides
    # whether a source is asked. Never more often than every 30 seconds.
    page_refresh_seconds: int = Field(default=120, ge=30)
    # A stock's market value and price to earnings are asked of their source when its
    # page is opened and what is stored is older than this many hours, and no sooner.
    fundamentals_refresh_hours: int = Field(default=24, ge=1)
    # How long one try at sending a notification may take before it counts as failed.
    # Never more than 50: a failed notification is first sent again a minute after the
    # try, and a try still running by then would be made a second time.
    notify_timeout_seconds: int = Field(default=30, ge=1, le=50)
    # Where a browser reaches stocker from outside, as ``https://stocks.example.net`` or
    # ``http://192.168.1.20:8080``: a scheme and a host, a port if it needs one, and no
    # slash at the end. It is what a link in a notification starts with. Unset, a
    # webhook's link is a path and a push has no link.
    public_url: str | None = None
    # The one password that guards the pages, or what `stocker password hash` printed for
    # it: one or the other, never both. Neither set, or set to nothing but spaces: no
    # password, and no login. What is wrong with either is said when stocker starts, by
    # ``stocker.services.access.configured_hash``, and never by a validator here: a
    # validator's error repeats what it was given.
    password: str | None = Field(default=None, repr=False)
    password_hash: str | None = Field(default=None, repr=False)
    # How many days a browser stays signed in.
    session_days: int = Field(default=30, ge=1, le=365)

    @field_validator("allowed_hosts", mode="before")
    @classmethod
    def _split_comma_separated(cls, value: object) -> object:
        if isinstance(value, str):
            return [host.strip() for host in value.split(",") if host.strip()]
        return value

    @field_validator("public_url", mode="before")
    @classmethod
    def _scheme_and_host(cls, value: object) -> object:
        """Drop one slash at the end; read nothing as unset; refuse what is not an address."""
        if not isinstance(value, str):
            return value
        address = value.strip().removesuffix("/")
        if not address:
            return None
        try:
            parts = urlsplit(address)
            # Reading the port is what finds one that is not a number.
            _ = parts.port
        except ValueError:
            parts = None
        if (
            parts is None
            or parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.path
            or any(mark in address for mark in "?#")
            or any(letter.isspace() for letter in address)
        ):
            raise ValueError(
                "The public address is a scheme and a host, with a port if it needs one "
                "and nothing after it, like https://stocks.example.net or "
                "http://192.168.1.20:8080."
            )
        return address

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
