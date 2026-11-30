from pathlib import Path

import pytest
from pydantic import ValidationError

from stocker.config import Settings


def test_settings_from_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("STOCKER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("STOCKER_ALLOWED_HOSTS", "nas.example, stocks.example")
    s = Settings()
    assert s.data_dir == tmp_path
    assert s.allowed_hosts == ["nas.example", "stocks.example"]
    assert s.alert_interval_seconds == 120


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "DATA_DIR",
        "ALLOWED_HOSTS",
        "PROVIDER",
        "ALERT_INTERVAL_SECONDS",
        "SECRET_KEY",
        "LOCALE",
        "SCHEDULER_ENABLED",
        "HOST",
        "PORT",
        "QUOTE_BATCH_SIZE",
        "QUOTE_CACHE_SECONDS",
        "FX_LIVE_CACHE_SECONDS",
        "BACKOFF_INITIAL_SECONDS",
        "BACKOFF_MAX_SECONDS",
        "BACKOFF_CEILING_HOURS",
        "HISTORY_REFETCH_DAYS",
        "HISTORY_INTRADAY_DAYS",
        "HISTORY_RECHECK_MINUTES",
        "PAGE_REFRESH_SECONDS",
    ):
        monkeypatch.delenv(f"STOCKER_{name}", raising=False)
    s = Settings()
    assert s.data_dir == Path("data")
    assert s.allowed_hosts == []
    assert s.provider == "yfinance"
    assert s.alert_interval_seconds == 120
    assert s.secret_key is None
    assert s.locale == "en_GB"
    assert s.scheduler_enabled is True
    assert s.host == "127.0.0.1"
    assert s.port == 8080
    assert s.quote_batch_size == 50
    assert s.quote_cache_seconds == 60
    assert s.fx_live_cache_seconds == 900
    assert s.fx_max_rate_age_days == 7
    assert s.fx_final_after_days == 2
    assert s.backoff_initial_seconds == 60
    assert s.backoff_max_seconds == 3600
    assert s.backoff_ceiling_hours == 24
    assert s.history_refetch_days == 7
    assert s.history_intraday_days == 10
    assert s.history_recheck_minutes == 30
    assert s.daily_sync_hours == 24
    assert s.fundamentals_refresh_hours == 24
    assert s.page_refresh_seconds == 120
    assert s.split_guard_hold_minutes == 60
    assert s.notify_timeout_seconds == 30
    assert s.public_url is None


@pytest.mark.parametrize("raw", ["", "   ", " , "])
def test_empty_allowed_hosts_gives_empty_list(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("STOCKER_ALLOWED_HOSTS", raw)
    assert Settings().allowed_hosts == []


def test_allowed_hosts_accepts_a_list() -> None:
    assert Settings(allowed_hosts=["nas.example"]).allowed_hosts == ["nas.example"]


@pytest.mark.parametrize("raw", ["en_GB", "en-GB", "en_gb"])
def test_locale_is_normalised_to_the_underscore_form(raw: str) -> None:
    assert Settings(locale=raw).locale == "en_GB"


def test_locale_from_environment_is_normalised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STOCKER_LOCALE", "de-DE")
    assert Settings().locale == "de_DE"


def test_locale_without_a_territory_is_accepted() -> None:
    assert Settings(locale="fr").locale == "fr"


@pytest.mark.parametrize("raw", ["xx_YY", "not a locale", "", "en_GB_extra_bits_here"])
def test_unknown_locale_is_refused(raw: str) -> None:
    with pytest.raises(ValidationError, match="is not a locale Stocker knows"):
        Settings(locale=raw)


def test_host_and_port_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STOCKER_HOST", "0.0.0.0")
    monkeypatch.setenv("STOCKER_PORT", "9000")
    s = Settings()
    assert (s.host, s.port) == ("0.0.0.0", 9000)


@pytest.mark.parametrize("port", [0, -1, 65536])
def test_port_outside_the_valid_range_is_refused(port: int) -> None:
    with pytest.raises(ValidationError):
        Settings(port=port)


@pytest.mark.parametrize("seconds", [29, 1, 0, -120])
def test_alert_interval_below_thirty_seconds_is_refused(seconds: int) -> None:
    with pytest.raises(ValidationError):
        Settings(alert_interval_seconds=seconds)


def test_alert_interval_below_thirty_seconds_is_refused_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STOCKER_ALERT_INTERVAL_SECONDS", "5")
    with pytest.raises(ValidationError):
        Settings()


def test_alert_interval_of_thirty_seconds_is_accepted() -> None:
    assert Settings(alert_interval_seconds=30).alert_interval_seconds == 30


def test_settings_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STOCKER_QUOTE_BATCH_SIZE", "0")
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("quote_batch_size", 0),
        ("quote_batch_size", 201),
        ("quote_cache_seconds", -1),
        ("fx_live_cache_seconds", -1),
        ("fx_max_rate_age_days", -1),
        ("fx_final_after_days", 0),
        ("backoff_initial_seconds", 0),
        ("backoff_max_seconds", 0),
        ("backoff_ceiling_hours", 0),
        ("history_refetch_days", 0),
        ("history_intraday_days", 0),
        ("history_recheck_minutes", -1),
        ("daily_sync_hours", 0),
        ("fundamentals_refresh_hours", 0),
        ("page_refresh_seconds", 29),
        ("split_guard_hold_minutes", 0),
        ("notify_timeout_seconds", 0),
        # The first retry of a notification is a minute after the try: a send still
        # running by then would be made a second time.
        ("notify_timeout_seconds", 51),
    ],
)
def test_data_layer_setting_outside_its_bounds_is_refused(field: str, value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(**{field: value})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("quote_batch_size", 1),
        ("quote_batch_size", 200),
        ("quote_cache_seconds", 0),
        ("fx_live_cache_seconds", 0),
        ("fx_max_rate_age_days", 0),
        ("fx_final_after_days", 1),
        ("backoff_initial_seconds", 1),
        ("backoff_max_seconds", 1),
        ("backoff_ceiling_hours", 1),
        ("history_refetch_days", 1),
        ("history_intraday_days", 1),
        ("history_recheck_minutes", 0),
        ("daily_sync_hours", 1),
        ("fundamentals_refresh_hours", 1),
        ("page_refresh_seconds", 30),
        ("split_guard_hold_minutes", 1),
        ("notify_timeout_seconds", 1),
        ("notify_timeout_seconds", 50),
    ],
)
def test_data_layer_setting_at_its_bound_is_accepted(field: str, value: int) -> None:
    assert getattr(Settings(**{field: value}), field) == value


def test_data_layer_settings_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STOCKER_QUOTE_BATCH_SIZE", "20")
    monkeypatch.setenv("STOCKER_QUOTE_CACHE_SECONDS", "30")
    monkeypatch.setenv("STOCKER_FX_LIVE_CACHE_SECONDS", "600")
    monkeypatch.setenv("STOCKER_BACKOFF_INITIAL_SECONDS", "90")
    monkeypatch.setenv("STOCKER_BACKOFF_MAX_SECONDS", "7200")
    monkeypatch.setenv("STOCKER_HISTORY_REFETCH_DAYS", "3")
    monkeypatch.setenv("STOCKER_HISTORY_INTRADAY_DAYS", "5")
    monkeypatch.setenv("STOCKER_HISTORY_RECHECK_MINUTES", "15")
    s = Settings()
    assert (
        s.quote_batch_size,
        s.quote_cache_seconds,
        s.fx_live_cache_seconds,
        s.backoff_initial_seconds,
        s.backoff_max_seconds,
        s.history_refetch_days,
        s.history_intraday_days,
        s.history_recheck_minutes,
    ) == (20, 30, 600, 90, 7200, 3, 5, 15)


def test_exchange_rate_day_settings_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STOCKER_FX_MAX_RATE_AGE_DAYS", "10")
    monkeypatch.setenv("STOCKER_FX_FINAL_AFTER_DAYS", "3")
    s = Settings()
    assert (s.fx_max_rate_age_days, s.fx_final_after_days) == (10, 3)


def test_backoff_ceiling_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STOCKER_BACKOFF_CEILING_HOURS", "6")
    assert Settings().backoff_ceiling_hours == 6


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("https://stocks.example.net", "https://stocks.example.net"),
        ("http://192.168.1.20:8080", "http://192.168.1.20:8080"),
        ("http://[fd00::20]:8080", "http://[fd00::20]:8080"),
        # A slash at the end is dropped: a link is this and then a path.
        ("https://stocks.example.net/", "https://stocks.example.net"),
        (" https://stocks.example.net ", "https://stocks.example.net"),
        ("", None),
        ("  ", None),
    ],
)
def test_the_public_address_is_a_scheme_and_a_host(
    monkeypatch: pytest.MonkeyPatch, written: str, read: str | None
) -> None:
    monkeypatch.setenv("STOCKER_PUBLIC_URL", written)
    assert Settings().public_url == read


@pytest.mark.parametrize(
    "written",
    [
        "stocks.example.net",
        "ftp://stocks.example.net",
        "https://",
        "https://stocks.example.net/stocker",
        "https://stocks.example.net?a=1",
        "https://stocks.example.net/#top",
        "https://stocks.example.net?",
        "https://stocks.example.net//",
        "https://someone:made-up-password@stocks.example.net",
        "https://stocks.example.net:port",
        "https://stocks example.net",
    ],
)
def test_a_public_address_that_is_anything_else_is_refused(written: str) -> None:
    with pytest.raises(ValidationError):
        Settings(public_url=written)


def test_no_password_and_thirty_days_until_told_otherwise(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PASSWORD", "PASSWORD_HASH", "SESSION_DAYS"):
        monkeypatch.delenv(f"STOCKER_{name}", raising=False)
    s = Settings()
    assert s.password is None
    assert s.password_hash is None
    assert s.session_days == 30


def test_the_password_settings_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STOCKER_PASSWORD", " hunter22 with spaces ")
    monkeypatch.setenv("STOCKER_PASSWORD_HASH", "scrypt:16384:8:1:bWFkZS11cA==:bWFkZS11cA==")
    monkeypatch.setenv("STOCKER_SESSION_DAYS", "7")
    s = Settings()
    # Each exactly as it was set. Whether the two may stand together, and whether either
    # is any good, is judged when stocker starts, where the refusal can keep them unsaid.
    assert s.password == " hunter22 with spaces "
    assert s.password_hash == "scrypt:16384:8:1:bWFkZS11cA==:bWFkZS11cA=="
    assert s.session_days == 7


@pytest.mark.parametrize("days", [0, -1, 366])
def test_a_sign_in_lasts_from_one_day_to_a_year(days: int) -> None:
    with pytest.raises(ValidationError):
        Settings(session_days=days)


@pytest.mark.parametrize("days", [1, 30, 365])
def test_a_sign_in_of_one_day_or_a_year_is_accepted(days: int) -> None:
    assert Settings(session_days=days).session_days == days


def test_a_password_is_never_in_what_the_settings_print_of_themselves() -> None:
    s = Settings(password="hunter22", password_hash="scrypt:16384:8:1:bWFkZS11cA==:bWFkZS1=")
    for printed in (repr(s), str(s), f"{s}", f"{s!r}"):
        assert "hunter22" not in printed
        assert "bWFkZS11cA" not in printed and "password" not in printed
        assert "session_days=30" in printed


def test_the_secret_key_is_never_in_what_the_settings_print_of_themselves() -> None:
    s = Settings(secret_key="a-made-up-secret-key")
    assert s.secret_key == "a-made-up-secret-key"
    for printed in (repr(s), str(s), f"{s}", f"{s!r}"):
        assert "a-made-up-secret-key" not in printed and "secret_key" not in printed
        assert "session_days=30" in printed


def test_a_setting_refused_beside_a_password_does_not_repeat_the_password() -> None:
    with pytest.raises(ValidationError) as refused:
        Settings(password="hunter22", password_hash="made-up-hash", session_days=0)
    for printed in (str(refused.value), repr(refused.value), repr(refused.value.errors())):
        assert "hunter22" not in printed and "made-up-hash" not in printed
