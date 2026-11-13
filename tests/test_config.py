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
