"""The commands that change settings: providers, instruments, exchanges."""

import argparse
import io
import json
import re
import sqlite3
import stat
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import time_machine
from sqlalchemy import select

from cli_runner import CliRunner
from stocker import cli, cli_admin
from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.models import ApiToken, InstrumentSymbol, Notifier, ProviderSetting
from stocker.db.session import ensure_local_user, make_engine, make_session_factory
from stocker.domain.errors import RateLimited
from stocker.domain.exchanges import load_exchange_table
from stocker.domain.types import SymbolInfo
from stocker.providers.health import Health
from stocker.scheduler.runner import SchedulerLock
from stocker.secrets import seal
from stocker.services import access
from stocker.services.calendars import ExchangeStatus
from stocker.services.instruments import ensure_instrument
from stocker.services.provider_config import write_health

# Made up, and plainly so: nothing a service would issue.
FINNHUB_KEY = "madeupmadeup5678"
COINGECKO_KEY = "upmadeupmade4321"


@pytest.fixture
def real(run: CliRunner, monkeypatch: pytest.MonkeyPatch) -> CliRunner:
    """The registered providers instead of the fake one. Nothing here asks Yahoo anything."""
    monkeypatch.setenv("STOCKER_PROVIDER", "yfinance")
    return run


def in_database(tmp_path: Path):  # type: ignore[no-untyped-def]
    return make_engine(Settings(data_dir=tmp_path / "data"))


def finnhub_answers(request: httpx.Request) -> httpx.Response:
    """Made-up answers of the shape each of Finnhub's paths gives."""
    path = request.url.path.removeprefix("/api/v1")
    if path == "/stock/symbol":
        listed = {"symbol": "ZZZT", "description": "MADE-UP ZZZT", "displaySymbol": "ZZZT"}
        return httpx.Response(
            200, json=[{**listed, "currency": "USD", "mic": "XMAD", "type": "Common Stock"}]
        )
    if path == "/quote":
        return httpx.Response(200, json={"c": 12.34, "pc": 12.0, "t": 1770000000})
    if path == "/search":
        return httpx.Response(200, json={"count": 0, "result": []})
    if path == "/stock/candle":
        return httpx.Response(200, json={"s": "no_data"})
    return httpx.Response(200, json=[])


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("made-up outage", request=request)


def saved_capabilities(tmp_path: Path, provider_id: str) -> list[str] | None:
    engine = in_database(tmp_path)
    try:
        with make_session_factory(engine)() as session:
            row = session.get(ProviderSetting, provider_id)
            return None if row is None else row.capabilities
    finally:
        engine.dispose()


def line_of(out: str, provider_id: str) -> str:
    (line,) = [line for line in out.splitlines() if line.startswith(provider_id + "  ")]
    return line


# --- providers ---------------------------------------------------------------------------


def test_providers_lists_state_and_masks_keys(real: CliRunner) -> None:
    real.respond = finnhub_answers
    code, out, err = real(["providers", "key", "finnhub"], stdin=FINNHUB_KEY + "\n")
    assert code == 0 and FINNHUB_KEY not in out + err
    assert out == (
        "Saved the key for Finnhub. It can do: describe, history_daily, quote, search, splits.\n"
    )
    # The key was tried, against the stand-in service and nowhere else.
    assert real.requests
    assert all(request.url.host == "finnhub.io" for request in real.requests)
    assert {request.headers["X-Finnhub-Token"] for request in real.requests} == {FINNHUB_KEY}

    real(["providers", "enable", "open_er_api"])
    real(["providers", "key", "coingecko"], stdin=COINGECKO_KEY + "\n")
    code, out, err = real(["providers"])
    assert code == 0
    assert "finnhub" in out and "…5678" in out and "madeupmadeup" not in out + err
    assert "…4321" in out and "upmadeupmade" not in out + err
    assert "Price data by CoinGecko" in out and "Rates By Exchange Rate API" in out
    assert "key not needed" in line_of(out, "yfinance") and "  ok  " in line_of(out, "yfinance")
    assert "fx_live" in line_of(out, "frankfurter")


def test_providers_credits_only_a_source_that_is_in_use(real: CliRunner) -> None:
    code, out, _err = real(["providers"])
    assert code == 0
    assert "Price data by CoinGecko" not in out and "Rates By Exchange Rate API" not in out
    assert "needs a key" in line_of(out, "coingecko") and "key none" in line_of(out, "coingecko")
    assert "switched off" in line_of(out, "open_er_api")


def test_a_key_is_stored_sealed_and_can_be_forgotten(
    real: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("STOCKER_SECRET_KEY", "a passphrase for this test")
    real(["providers", "key", "coingecko"], stdin=COINGECKO_KEY + "\n")
    engine = in_database(tmp_path)
    try:
        with make_session_factory(engine)() as session:
            sealed = session.scalars(select(ProviderSetting.api_key_sealed)).one()
    finally:
        engine.dispose()
    assert sealed is not None and COINGECKO_KEY not in sealed
    code, out, _err = real(["providers", "key", "coingecko", "--clear"])
    assert code == 0 and "CoinGecko" in out
    _code, out, _err = real(["providers"])
    assert "key none" in line_of(out, "coingecko")


def test_a_key_given_as_an_argument_is_refused(real: CliRunner) -> None:
    for argv in (
        ["providers", "key", "finnhub", FINNHUB_KEY],
        ["providers", "key", "finnhub", "--key", FINNHUB_KEY],
        ["providers", "key", "finnhub", f"--key={FINNHUB_KEY}"],
    ):
        code, out, err = real(argv)
        assert code == 2 and out == ""
        assert FINNHUB_KEY not in err and "standard input" in err
    assert real.requests == []
    _code, out, _err = real(["providers"])
    assert "key none" in line_of(out, "finnhub")


def test_a_key_the_service_refuses_is_reported_and_no_key_is_shown(real: CliRunner) -> None:
    real.respond = lambda _request: httpx.Response(401, json={"error": "Invalid API key"})
    code, out, err = real(["providers", "key", "finnhub"], stdin=FINNHUB_KEY + "\n")
    assert code == 1 and "refused" in err and FINNHUB_KEY not in out + err


def test_providers_says_a_refused_key_can_do_nothing(real: CliRunner) -> None:
    real(["providers", "key", "finnhub"], stdin=FINNHUB_KEY + "\n")
    _code, out, _err = real(["providers"])
    assert "  ok  " in line_of(out, "finnhub")
    real.respond = lambda _request: httpx.Response(401, json={"error": "Invalid API key"})
    code, _out, _err = real(["providers", "key", "finnhub"], stdin=FINNHUB_KEY + "\n")
    assert code == 1
    _code, out, _err = real(["providers"])
    line = line_of(out, "finnhub")
    assert "  can do nothing with this key  " in line and "  ok  " not in line


def test_key_refuses_no_key_an_unknown_provider_and_one_that_needs_none(real: CliRunner) -> None:
    code, _out, err = real(["providers", "key", "finnhub"], stdin="\n")
    assert code == 1 and "standard input" in err
    code, _out, err = real(["providers", "key", "nosuch"], stdin="x\n")
    assert code == 1 and "no such provider" in err and "finnhub, coingecko" in err
    code, _out, err = real(["providers", "key", "yfinance"], stdin="x\n")
    assert code == 1 and "Yahoo" in err


def test_enable_and_disable(real: CliRunner) -> None:
    code, out, _err = real(["providers", "disable", "frankfurter"])
    assert code == 0 and "Frankfurter" in out and "off" in out
    assert "switched off" in line_of(real(["providers"])[1], "frankfurter")
    code, out, _err = real(["providers", "enable", "frankfurter"])
    assert code == 0 and "Frankfurter" in out and " on" in out
    assert "  ok  " in line_of(real(["providers"])[1], "frankfurter")
    code, _out, err = real(["providers", "enable", "nosuch"])
    assert code == 1 and "nosuch" in err


def test_chain_and_limits_are_saved_and_shown(real: CliRunner) -> None:
    code, out, _err = real(["providers", "chain", "fx_live", "frankfurter", "yfinance"])
    assert code == 0 and out == "fx_live: frankfurter, yfinance\n"
    assert real(["providers", "chain", "fx_live"])[1] == "fx_live: frankfurter, yfinance\n"
    code, out, _err = real(["providers", "chain", "quote", "yfinance", "--exchange", "xlon"])
    assert code == 0 and out == "quote on XLON: yfinance\n"
    code, out, _err = real(["providers", "chain", "quote", "yfinance", "--kind", "crypto"])
    assert code == 0 and out == "quote for crypto: yfinance\n"

    code, out, _err = real(["providers", "limits", "yfinance"])
    assert code == 0 and out == "Yahoo: 30 requests a minute, bursts of 10\n"
    code, out, _err = real(["providers", "limits", "yfinance", "--per-minute", "12"])
    assert code == 0 and out == "Yahoo: 12 requests a minute, bursts of 10\n"
    code, out, _err = real(["providers", "limits", "yfinance", "--burst", "3"])
    assert out == "Yahoo: 12 requests a minute, bursts of 3\n"
    assert real(["providers", "limits", "yfinance"])[1] == out
    assert real(["providers", "limits", "yfinance", "--burst", "0"])[0] == 2


def test_a_saved_chain_can_be_put_back_to_the_default(real: CliRunner) -> None:
    real(["providers", "chain", "fx_live", "frankfurter"])
    real(["providers", "chain", "fx_live", "fawazahmed0", "--kind", "fx"])
    code, out, _err = real(["providers", "chain", "fx_live", "--reset"])
    assert code == 0 and out == "fx_live: yfinance, frankfurter, fawazahmed0\n"
    # The chain for the kind is another one, and is still there.
    assert real(["providers", "chain", "fx_live", "--kind", "fx"])[1] == (
        "fx_live for fx: fawazahmed0\n"
    )
    real(["providers", "chain", "fx_live", "--kind", "fx", "--reset"])
    assert real(["providers", "chain", "fx_live", "--kind", "fx"])[1] == (
        "fx_live for fx: yfinance, frankfurter, fawazahmed0\n"
    )
    assert real(["providers", "chain", "fx_live", "frankfurter", "--reset"])[0] == 2


def test_chain_with_an_unknown_provider_is_refused(real: CliRunner) -> None:
    code, out, err = real(["providers", "chain", "quote", "yfinance", "nosuch"])
    assert code == 1 and out == "" and "nosuch" in err
    assert real(["providers", "chain", "quote"])[1] == "quote: yfinance\n"
    code, out, err = real(["providers", "chain", "quote", "frankfurter"])
    assert code == 1 and "Frankfurter" in err and "quote" in err
    code, out, err = real(["providers", "chain", "quote", "yfinance", "yfinance"])
    assert code == 1 and "twice" in err
    code, out, err = real(["providers", "chain", "quote", "yfinance", "--exchange", "XQQQ"])
    assert code == 1 and "doesn't know the exchange XQQQ" in err
    assert real(["providers", "chain", "prices", "yfinance"])[0] == 2
    assert real(["providers", "limits", "nosuch"])[0] == 1


def test_a_provider_rested_after_a_refusal_shows_until_when_and_no_longer(
    run: CliRunner, tmp_path: Path
) -> None:
    def health(until: datetime) -> Health:
        return Health(
            state="backing_off",
            consecutive_failures=0,
            last_success_at=None,
            last_failure_at=None,
            last_error="RateLimited",
            blocked_until=until,
        )

    def store_health(until: datetime) -> None:
        engine = in_database(tmp_path)
        try:
            with make_session_factory(engine).begin() as session:
                write_health(session, "fake", health(until))
        finally:
            engine.dispose()

    run(["providers"])
    now = datetime.now(UTC)
    store_health(now + timedelta(hours=2))
    assert "resting until" in line_of(run(["providers"])[1], "fake")
    store_health(now - timedelta(hours=2))
    assert "  ok  " in line_of(run(["providers"])[1], "fake")


def test_providers_test_reports_by_capability(real: CliRunner) -> None:
    real.respond = finnhub_answers
    real(["providers", "key", "finnhub"], stdin=FINNHUB_KEY + "\n")

    def some(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stock/candle"):
            return httpx.Response(403, json={})
        if request.url.path.endswith("/search"):
            return httpx.Response(500, json={})
        return finnhub_answers(request)

    real.respond = some
    code, out, err = real(["providers", "test", "finnhub"])
    assert code == 0 and err == "" and FINNHUB_KEY not in out
    assert out.splitlines() == [
        "describe: works",
        "history_daily: not allowed with this key",
        "quote: works",
        "search: could not be checked just now",
        "splits: works",
    ]
    code, _out, err = real(["providers", "test", "coingecko"])
    assert code == 1 and "CoinGecko" in err and "not in use" in err


def test_providers_test_during_an_outage_calls_nothing_working(real: CliRunner) -> None:
    real.respond = finnhub_answers
    real(["providers", "key", "finnhub"], stdin=FINNHUB_KEY + "\n")
    real.respond = unreachable
    code, out, err = real(["providers", "test", "finnhub"])
    assert code == 1 and "works" not in out and FINNHUB_KEY not in out + err
    assert out.count("could not be checked just now") == 5

    real.respond = lambda _request: httpx.Response(401, json={"error": "made-up refusal"})
    code, out, err = real(["providers", "test", "finnhub"])
    assert code == 1 and out == "" and "refused the key" in err


def test_a_key_saved_during_an_outage_is_kept_and_nothing_is_called_working(
    real: CliRunner, tmp_path: Path
) -> None:
    real.respond = unreachable
    code, out, err = real(["providers", "key", "finnhub"], stdin=FINNHUB_KEY + "\n")
    assert code == 0 and FINNHUB_KEY not in out + err
    assert "Saved the key for Finnhub. Nothing could be checked just now" in out
    assert "It can do" not in out
    # A try that learnt nothing stores nothing, and so nothing is held against the key:
    # with nothing stored, it is taken to do all that Finnhub says a key can.
    assert saved_capabilities(tmp_path, "finnhub") is None
    line = line_of(real(["providers"])[1], "finnhub")
    assert "…5678" in line and "  ok  " in line and "can do nothing" not in line


def _no_history(request: httpx.Request) -> httpx.Response:
    """Finnhub's made-up answers, with the daily history refused for this key."""
    if request.url.path.endswith("/stock/candle"):
        return httpx.Response(403, json={})
    return finnhub_answers(request)


def test_saving_the_same_key_while_the_source_is_down_keeps_what_was_refused(
    real: CliRunner, tmp_path: Path
) -> None:
    real.respond = _no_history
    assert real(["providers", "key", "finnhub"], stdin=FINNHUB_KEY + "\n")[0] == 0
    found = ["describe", "quote", "search", "splits"]
    assert saved_capabilities(tmp_path, "finnhub") == found

    real.respond = unreachable
    code, out, err = real(["providers", "key", "finnhub"], stdin=FINNHUB_KEY + "\n")

    assert code == 0 and FINNHUB_KEY not in out + err
    assert "Saved the key for Finnhub. Nothing could be checked just now" in out
    # J7: the try confirmed nothing and refused nothing, so the history is still refused.
    assert saved_capabilities(tmp_path, "finnhub") == found


def test_a_try_that_found_a_refusal_is_still_stored(real: CliRunner, tmp_path: Path) -> None:
    real.respond = finnhub_answers
    assert real(["providers", "key", "finnhub"], stdin=FINNHUB_KEY + "\n")[0] == 0
    everything = ["describe", "history_daily", "quote", "search", "splits"]
    assert saved_capabilities(tmp_path, "finnhub") == everything

    def only_a_refusal(request: httpx.Request) -> httpx.Response:
        # Nothing answers but the history, and that with a refusal: nothing is confirmed.
        if request.url.path.endswith("/stock/candle"):
            return httpx.Response(403, json={})
        return unreachable(request)

    real.respond = only_a_refusal
    code, out, _err = real(["providers", "key", "finnhub"], stdin=FINNHUB_KEY + "\n")

    assert code == 0
    assert out.splitlines()[:2] == [
        "Saved the key for Finnhub.",
        "Not allowed with this key: history_daily.",
    ]
    assert saved_capabilities(tmp_path, "finnhub") == ["describe", "quote", "search", "splits"]

    # And a key the source refuses outright is stored as able to do nothing.
    real.respond = lambda _request: httpx.Response(401, json={"error": "made-up refusal"})
    assert real(["providers", "key", "finnhub"], stdin=FINNHUB_KEY + "\n")[0] == 1
    assert saved_capabilities(tmp_path, "finnhub") == []


def test_a_key_is_saved_with_what_was_confirmed_and_what_could_not_be_checked(
    real: CliRunner, tmp_path: Path
) -> None:
    def some(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stock/candle"):
            return httpx.Response(403, json={})
        if request.url.path.endswith("/search"):
            return httpx.Response(500, json={})
        return finnhub_answers(request)

    real.respond = some
    code, out, _err = real(["providers", "key", "finnhub"], stdin=FINNHUB_KEY + "\n")
    assert code == 0
    assert out.splitlines() == [
        "Saved the key for Finnhub. It can do: describe, quote, splits.",
        "Not allowed with this key: history_daily.",
        "Could not be checked just now: search.",
    ]
    assert saved_capabilities(tmp_path, "finnhub") == ["describe", "quote", "search", "splits"]


def test_a_key_for_a_provider_that_cannot_check_itself_is_tried_on_one_describe(
    real: CliRunner,
) -> None:
    real.respond = lambda _request: httpx.Response(200, json={"name": "Made-up", "symbol": "zzz"})
    code, out, err = real(["providers", "key", "coingecko"], stdin=COINGECKO_KEY + "\n")
    assert code == 0 and COINGECKO_KEY not in out + err
    assert out.splitlines() == [
        "Saved the key for CoinGecko. It can do: describe.",
        "Could not be checked just now: quote, search.",
    ]
    (request,) = real.requests
    assert request.url.host == "api.coingecko.com" and request.url.path.endswith("/coins/bitcoin")
    code, out, _err = real(["providers", "test", "coingecko"])
    assert code == 0 and out == "describe: works (bitcoin:usd is Made-up)\n"

    real.respond = unreachable
    code, out, _err = real(["providers", "key", "coingecko"], stdin=COINGECKO_KEY + "\n")
    assert code == 0 and "Nothing could be checked just now" in out and "It can do" not in out

    real.respond = lambda _request: httpx.Response(401, json={})
    code, out, err = real(["providers", "key", "coingecko"], stdin=COINGECKO_KEY + "\n")
    assert code == 1 and out == "" and "refused it" in err and COINGECKO_KEY not in err


@pytest.mark.parametrize(
    "argv",
    [
        # The id left out, so the key stands where the id belongs.
        ["providers", "key", FINNHUB_KEY],
        ["providers", f"--key={FINNHUB_KEY}"],
        ["providers", "--key", FINNHUB_KEY],
        ["providers", FINNHUB_KEY],
        ["providers", "key", "finnhub", "--clear", FINNHUB_KEY],
        ["providers", "enable", "finnhub", f"--key={FINNHUB_KEY}"],
        ["providers", "limits", "finnhub", "--burst", FINNHUB_KEY],
        ["providers", "chain", FINNHUB_KEY],
        ["providers", "test", "finnhub", "ZZZT", FINNHUB_KEY],
    ],
)
def test_nothing_typed_by_mistake_under_providers_is_ever_repeated(
    real: CliRunner, argv: list[str]
) -> None:
    code, out, err = real(argv, stdin="\n")
    assert code in (1, 2) and out == ""
    assert FINNHUB_KEY not in out + err and "5678" not in out + err
    assert err.strip()


def test_providers_test_without_a_probe_describes_the_symbol_given(run: CliRunner) -> None:
    code, out, _err = run(["providers", "test", "fake", "DEMO.A"])
    assert code == 0 and "describe: works" in out and "Made-up Company A" in out
    code, out, err = run(["providers", "test", "fake", "NOSUCH"])
    assert code == 1 and out == "" and "NOSUCH" in err
    code, out, err = run(["providers", "test", "fake"])
    assert code == 2 and "SYMBOL" in err

    def refuse(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.fail_all(RateLimited("x"))

    run.on_build.append(refuse)
    code, out, err = run(["providers", "test", "fake", "DEMO.A"])
    assert code == 1 and "Try again later" in err


# --- instruments -------------------------------------------------------------------------


def store(tmp_path: Path, symbol: str, kind: str, currency: str) -> None:
    info = SymbolInfo(
        symbol=symbol,
        name="Stored",
        kind=kind,  # type: ignore[arg-type]
        currency=currency,
        unit_scale=1,
        exchange_code=None,
        base_asset=None,
    )
    settings = Settings(data_dir=tmp_path / "data")
    engine = make_engine(settings)
    try:
        with make_session_factory(engine).begin() as session:
            exchanges = load_exchange_table(settings.data_dir)
            ensure_instrument(session, info, "fake", exchanges, datetime.now(UTC))
    finally:
        engine.dispose()


def test_instruments_repair_reports_counts(run: CliRunner, tmp_path: Path) -> None:
    code, out, _err = run(["instruments", "repair"])
    assert code == 0 and out == "Repaired 0, could not repair 0.\n"
    store(tmp_path, "DEMO-USD", "crypto", "USD")
    store(tmp_path, "GONE", "crypto", "USD")
    code, out, _err = run(["instruments", "repair", "--all"])
    assert code == 1 and out == "Repaired 1, could not repair 1.\n"


def test_link_refuses_a_symbol_of_another_kind(run: CliRunner, tmp_path: Path) -> None:
    run(["exchanges"])
    store(tmp_path, "DEMO.A", "share", "EUR")
    code, out, err = run(["instruments", "link", "FAKE:DEMO.A", "fake", "DEMO-USD"])
    assert code == 1 and out == "" and "crypto" in err and "share" in err
    code, out, err = run(["instruments", "link", "FAKE:DEMO.A", "fake", "DEMO.B"])
    assert code == 1 and out == "" and "GBP" in err and "EUR" in err
    code, out, err = run(["instruments", "link", "FAKE:DEMO.A", "fake", "NOSUCH"])
    assert code == 1 and "NOSUCH" in err
    code, out, err = run(["instruments", "link", "FAKE:DEMO.B", "fake", "DEMO.B"])
    assert code == 1 and "FAKE:DEMO.B" in err and "not stored" in err
    code, out, err = run(["instruments", "link", "FAKE:DEMO.A", "nosuch", "DEMO.A"])
    assert code == 1 and "nosuch" in err

    engine = in_database(tmp_path)
    try:
        with make_session_factory(engine)() as session:
            assert session.scalars(select(InstrumentSymbol.symbol)).all() == ["DEMO.A"]
    finally:
        engine.dispose()


def test_link_gives_a_stored_instrument_the_symbol(run: CliRunner, tmp_path: Path) -> None:
    run(["exchanges"])
    store(tmp_path, "OLD.A", "share", "EUR")
    code, out, err = run(["instruments", "link", "FAKE:OLD.A", "fake", "DEMO.A"])
    assert code == 0 and err == "" and "FAKE:OLD.A" in out and "DEMO.A" in out
    # The stored instrument is now priced under the new symbol.
    code, out, _err = run(["quote", "FAKE:OLD.A"])
    assert code == 0 and "€100.00" in out


# --- exchanges ---------------------------------------------------------------------------


def test_exchanges_lists_the_table(run: CliRunner) -> None:
    code, out, err = run(["exchanges"])
    assert code == 0 and err == ""
    (tokyo,) = [line for line in out.splitlines() if line.startswith("XTKS  ")]
    assert "Asia/Tokyo" in tokyo and "JPY" in tokyo and "unknown" not in tokyo
    (munich,) = [line for line in out.splitlines() if line.startswith("XMUN  ")]
    assert munich.endswith("opening hours unknown (stocker has no calendar for this exchange)")
    assert len(out.splitlines()) == len(load_exchange_table().all())


def state_of(out: str, mic: str) -> str:
    """What ``stocker exchanges`` says after the currency on the line of ``mic``."""
    (line,) = [line for line in out.splitlines() if line.startswith(f"{mic}  ")]
    return line.rsplit("  ", 1)[1]


def test_exchanges_shows_each_exchanges_state_and_next_change(run: CliRunner) -> None:
    # A Monday. Each time is in the exchange's own zone.
    with time_machine.travel(datetime(2026, 3, 2, 3, 0, tzinfo=UTC), tick=False):
        code, out, err = run(["exchanges"])
    assert code == 0 and err == ""
    assert state_of(out, "XTKS") == "on its lunch break until 2 Mar 2026, 12:30 +0900"
    assert state_of(out, "XHKG") == "open until 2 Mar 2026, 12:00 +0800"
    assert state_of(out, "XLON") == "closed until 2 Mar 2026, 08:00 GMT"
    # Sunday evening in New York.
    assert state_of(out, "XNYS") == "closed until 2 Mar 2026, 09:30 Eastern Standard Time"
    assert state_of(out, "XASX") == "open until 2 Mar 2026, 16:00 +1100"
    # The 2nd of March is a holiday in Seoul, in place of the 1st, a Sunday.
    assert state_of(out, "XKRX") == "closed for a holiday until 3 Mar 2026, 09:00 +0900"
    assert state_of(out, "ASEX") == "closed until 2 Mar 2026, 10:00 EET"
    assert state_of(out, "XMUN") == (
        "opening hours unknown (stocker has no calendar for this exchange)"
    )


def test_exchanges_says_when_a_calendar_could_not_be_read(
    run: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The library builds every calendar the table names, so the fault is made up.
    import exchange_calendars

    real = exchange_calendars.get_calendar

    def get_calendar(name: str, **more: Any) -> Any:
        if name == "ASEX":
            raise RuntimeError("made-up fault")
        return real(name, **more)

    monkeypatch.setattr(exchange_calendars, "get_calendar", get_calendar)
    with time_machine.travel(datetime(2026, 3, 2, 3, 0, tzinfo=UTC), tick=False):
        code, out, _err = run(["exchanges"])
    assert code == 0
    assert state_of(out, "ASEX") == (
        "opening hours unknown (the calendar of this exchange could not be read)"
    )
    assert state_of(out, "XLON") == "closed until 2 Mar 2026, 08:00 GMT"


def test_exchanges_says_when_a_day_ends_early(run: CliRunner) -> None:
    # The day after Thanksgiving, when New York closes at 13:00.
    with time_machine.travel(datetime(2025, 11, 28, 17, 0, tzinfo=UTC), tick=False):
        code, out, _err = run(["exchanges"])
    assert code == 0
    assert (
        state_of(out, "XNYS")
        == "open until 28 Nov 2025, 13:00 Eastern Standard Time, earlier than usual"
    )


def test_exchanges_says_when_the_calendar_has_run_out(run: CliRunner) -> None:
    def a_year_on(data: DataLayer) -> None:
        # The calendars were built for the day the app started, and it is left running.
        late = data.calendars.status

        def status(mic: str, at: datetime | None = None) -> ExchangeStatus:
            return late(mic, datetime(2031, 1, 6, 15, 0, tzinfo=UTC))

        data.calendars.status = status  # type: ignore[method-assign]

    run.on_build.append(a_year_on)
    code, out, _err = run(["exchanges"])
    assert code == 0
    assert state_of(out, "XNYS") == (
        "opening hours unknown (the calendar of this exchange ends before now)"
    )


# --- stocker password hash ------------------------------------------------------------------

# Made up, and plainly so.
PASSWORD = "hunter22 made-up"


def test_password_hash_from_a_pipe_prints_a_hash_that_matches(
    run: CliRunner, tmp_path: Path
) -> None:
    code, out, err = run(["password", "hash"], stdin=PASSWORD + "\n")

    assert code == 0 and err == ""
    hashed, says = out.splitlines()
    assert access.is_readable_hash(hashed)
    assert access.password_matches(PASSWORD, hashed)
    assert not access.password_matches(PASSWORD + "\n", hashed)
    # One line saying which variable takes it.
    assert "STOCKER_PASSWORD_HASH" in says
    # The password is printed nowhere, nor any part of it.
    assert PASSWORD not in out + err and "hunter22" not in out + err
    # What stocker would store for it from the environment is this very hash.
    assert access.configured_hash(Settings(password_hash=hashed)) == hashed
    # Nothing was opened or made for it: no data folder, no database.
    assert not (tmp_path / "data").exists()

    # Asked again, the salt is another one.
    _code, again, _err = run(["password", "hash"], stdin=PASSWORD + "\n")
    assert again.splitlines()[0] != hashed
    assert access.password_matches(PASSWORD, again.splitlines()[0])


@pytest.mark.parametrize("ending", ["", "\n", "\r\n", "\nsomething on a second line\n"])
def test_password_hash_takes_the_first_line_exactly_spaces_and_all(
    run: CliRunner, ending: str
) -> None:
    code, out, _err = run(["password", "hash"], stdin="  two spaces before, one after " + ending)

    assert code == 0
    hashed = out.splitlines()[0]
    assert access.password_matches("  two spaces before, one after ", hashed)
    assert not access.password_matches("two spaces before, one after", hashed)


@pytest.mark.parametrize(
    "argv",
    [
        ["password", "hash", PASSWORD],
        ["password", "hash", "--password", PASSWORD],
        ["password", "hash", f"--password={PASSWORD}"],
        ["password", "hash", "-p", PASSWORD],
        ["password", "hash", "hunter22", "made-up"],
    ],
)
def test_a_password_given_as_an_argument_is_refused_and_not_repeated(
    run: CliRunner, argv: list[str]
) -> None:
    code, out, err = run(argv, stdin=PASSWORD + "\n")

    assert code == 2 and out == ""
    assert "A password is never given on the command line" in err and "standard input" in err
    assert PASSWORD not in err and "hunter22" not in err and "made-up" not in err
    assert "scrypt" not in out + err


@pytest.mark.parametrize(
    "argv",
    [
        ["password"],
        ["password", PASSWORD],
        ["password", "hunter22"],
        ["password", f"--password={PASSWORD}"],
        ["password", "--password", PASSWORD],
        ["password", "hash", "--help-me", PASSWORD],
    ],
)
def test_nothing_typed_by_mistake_under_password_is_ever_repeated(
    run: CliRunner, argv: list[str]
) -> None:
    code, out, err = run(argv, stdin="\n")

    assert code == 2 and out == ""
    assert PASSWORD not in err and "hunter22" not in err and "made-up" not in err
    assert err.strip()


@pytest.mark.parametrize("typed", ["", "\n", "   \n", "\t\n"])
def test_password_hash_refuses_no_password(run: CliRunner, typed: str) -> None:
    code, out, err = run(["password", "hash"], stdin=typed)

    assert code == 1 and out == ""
    assert "standard input" in err


def test_password_hash_refuses_a_password_stocker_would_not_start_with(run: CliRunner) -> None:
    code, out, err = run(["password", "hash"], stdin="seven77\n")

    assert code == 1 and out == ""
    assert "8" in err and "seven77" not in err

    code, out, err = run(["password", "hash"], stdin="eight888\n")
    assert code == 0 and access.password_matches("eight888", out.splitlines()[0])


def test_password_hash_needs_nothing_of_the_environment_to_be_right(
    run: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A stocker that would not start as it is set up can still make a hash.
    monkeypatch.setenv("STOCKER_PASSWORD", "x")
    monkeypatch.setenv("STOCKER_PASSWORD_HASH", "not a hash")
    monkeypatch.setenv("STOCKER_PORT", "not a port")

    code, out, _err = run(["password", "hash"], stdin=PASSWORD + "\n")

    assert code == 0 and access.password_matches(PASSWORD, out.splitlines()[0])


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def at_a_terminal(
    monkeypatch: pytest.MonkeyPatch, typed: list[str]
) -> tuple[list[str], io.StringIO]:
    """Run the command as at a terminal where ``typed`` is typed, unseen, in turn."""
    asked: list[str] = []

    def unseen(prompt: str = "") -> str:
        asked.append(prompt)
        return typed.pop(0)

    monkeypatch.setattr(sys, "stdin", _Terminal("never read\n"))
    monkeypatch.setattr(cli_admin.getpass, "getpass", unseen)
    return asked, io.StringIO()


def test_password_hash_at_a_terminal_asks_twice_unseen(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked, out = at_a_terminal(monkeypatch, [PASSWORD, PASSWORD])

    assert cli_admin.run_password_hash(argparse.Namespace(), out) == 0

    assert len(asked) == 2 and asked[0] != asked[1]
    hashed = out.getvalue().splitlines()[0]
    assert access.password_matches(PASSWORD, hashed)
    printed = capsys.readouterr()
    assert PASSWORD not in out.getvalue() + printed.out + printed.err + "".join(asked)


def test_password_hash_at_a_terminal_refuses_two_that_differ(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked, out = at_a_terminal(monkeypatch, [PASSWORD, PASSWORD + "x"])

    assert cli_admin.run_password_hash(argparse.Namespace(), out) == 1

    assert len(asked) == 2 and out.getvalue() == ""
    printed = capsys.readouterr()
    assert printed.err.strip() and PASSWORD not in printed.out + printed.err

    # One too short is refused before it is asked for again.
    asked, out = at_a_terminal(monkeypatch, ["seven77"])
    assert cli_admin.run_password_hash(argparse.Namespace(), out) == 1
    assert len(asked) == 1 and out.getvalue() == ""
    assert "seven77" not in capsys.readouterr().err


# --- stocker backup --------------------------------------------------------------------------

# Made up, and plainly so.
PLACE = "https://hooks.example.net/T0ken"


def _with_a_place_and_a_key(run: CliRunner, tmp_path: Path) -> None:
    """Store a saved place, a provider's key and a token in the command line's database."""
    assert run(["providers"])[0] == 0
    settings = Settings(data_dir=tmp_path / "data")
    engine = make_engine(settings)
    try:
        with make_session_factory(engine).begin() as session:
            ensure_local_user(session)
            session.add(
                Notifier(
                    user_id=1, kind="webhook", name="Home", address_sealed=seal(PLACE, settings)
                )
            )
            session.add(
                ProviderSetting(
                    provider="made_up",
                    api_key_sealed=seal(FINNHUB_KEY, settings),
                    updated_at=datetime(2026, 3, 4, tzinfo=UTC),
                )
            )
            access.create_token(session, "Home script", datetime(2026, 3, 4, tzinfo=UTC))
    finally:
        engine.dispose()


def _count(path: Path, table: str) -> int:
    connection = sqlite3.connect(path)
    try:
        count: int = connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        return count
    finally:
        connection.close()


def test_backup_writes_a_file_without_the_secrets(run: CliRunner, tmp_path: Path) -> None:
    _with_a_place_and_a_key(run, tmp_path)
    out_dir = tmp_path / "usb"
    out_dir.mkdir()
    dest = out_dir / "mine.db"

    code, out, err = run(["backup", str(dest)])

    assert code == 0 and err == ""
    assert f"A backup was written to {dest}." in out
    assert "1 saved place was left out." in out
    assert "1 key of a data source was left out." in out
    assert "1 access token was left out." in out
    assert "--with-secrets" in out
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert _count(dest, "notifiers") == 0 and _count(dest, "api_tokens") == 0
    assert b"hooks.example.net/T0ken" not in dest.read_bytes()
    assert FINNHUB_KEY.encode() not in dest.read_bytes()
    # Alone where it was asked for: the journal that held what was left out was never there.
    assert [one.name for one in out_dir.iterdir()] == ["mine.db"]
    # And nothing is left where it was made.
    assert list((tmp_path / "data" / "backups").iterdir()) == []
    assert PLACE not in out + err and FINNHUB_KEY not in out + err


def test_backup_with_secrets_keeps_them_and_says_so(run: CliRunner, tmp_path: Path) -> None:
    _with_a_place_and_a_key(run, tmp_path)
    dest = tmp_path / "mine.db"

    code, out, err = run(["backup", str(dest), "--with-secrets"])

    assert code == 0 and err == ""
    assert f"A backup was written to {dest}." in out
    assert "left out" not in out
    assert "Keep it where only you can read it." in out
    assert _count(dest, "notifiers") == 1 and _count(dest, "api_tokens") == 1
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert PLACE not in out + err and FINNHUB_KEY not in out + err


def test_backup_of_a_stocker_with_no_secrets_says_nothing_was_left_out(
    run: CliRunner, tmp_path: Path
) -> None:
    code, out, err = run(["backup", str(tmp_path / "mine.db")])
    assert code == 0 and err == ""
    assert "left out" not in out
    assert _count(tmp_path / "mine.db", "alembic_version") == 1


def test_backup_never_writes_over_a_file(run: CliRunner, tmp_path: Path) -> None:
    dest = tmp_path / "mine.db"
    dest.write_bytes(b"mine")

    code, out, err = run(["backup", str(dest)])

    assert code == 1 and out == ""
    assert f"There is already a file at {dest}. Nothing was written." in err
    assert dest.read_bytes() == b"mine"
    assert not (tmp_path / "data" / "backups").exists()


def test_backup_into_a_folder_that_is_not_there_is_refused(run: CliRunner, tmp_path: Path) -> None:
    dest = tmp_path / "nowhere" / "mine.db"

    code, out, err = run(["backup", str(dest)])

    assert code == 1 and out == ""
    assert f"There is no folder {dest.parent}. Nothing was written." in err
    assert not dest.parent.exists()


def test_backup_needs_a_file(run: CliRunner) -> None:
    code, _out, err = run(["backup"])
    assert code == 2
    assert "FILE" in err


def test_backup_into_the_folder_stocker_clears_is_refused(run: CliRunner, tmp_path: Path) -> None:
    assert run(["providers"])[0] == 0
    scratch = tmp_path / "data" / "backups"
    scratch.mkdir()

    code, out, err = run(["backup", str(scratch / "mine.db")])

    assert code == 1 and out == ""
    assert "stocker clears that folder out" in err and "Nothing was written." in err
    assert list(scratch.iterdir()) == []


# --- stocker restore -------------------------------------------------------------------------


def _kept(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "data").glob("stocker.db.before-restore-*"))


def test_restore_puts_the_backup_back_and_says_where_the_old_database_is(
    run: CliRunner, tmp_path: Path
) -> None:
    _with_a_place_and_a_key(run, tmp_path)
    dest = tmp_path / "mine.db"
    assert run(["backup", str(dest), "--with-secrets"])[0] == 0
    engine = in_database(tmp_path)
    try:
        with make_session_factory(engine).begin() as session:
            session.query(Notifier).delete()
    finally:
        engine.dispose()
    live = tmp_path / "data" / "stocker.db"
    assert _count(live, "notifiers") == 0

    code, out, err = run(["restore", str(dest)])

    assert (code, err) == (0, "")
    (kept,) = _kept(tmp_path)
    assert re.fullmatch(r"stocker\.db\.before-restore-\d{8}-\d{6}", kept.name)
    assert f"The backup {dest} was restored." in out
    assert f"The database that was there before is kept at {kept}." in out
    assert "Start stocker again." in out
    assert PLACE not in out and FINNHUB_KEY not in out
    assert _count(live, "notifiers") == 1 and _count(kept, "notifiers") == 0
    # And the commands go on from the restored database.
    assert run(["providers"])[0] == 0
    assert _count(live, "notifiers") == 1


# Made up: what a stored token's SHA-256 looks like, and no more.
FIRST_STORED = "a" * 64
SECOND_STORED = "b" * 64
ONLY_WITH_THEM = "access tokens are there only if the backup was made with them"


def _with_tokens(run: CliRunner, tmp_path: Path, *named: tuple[str, str, str]) -> None:
    """A stocker whose only access tokens are these: each a name, what is stored of it
    and its last four characters, oldest first."""
    assert run(["providers"])[0] == 0
    engine = in_database(tmp_path)
    try:
        with make_session_factory(engine).begin() as session:
            ensure_local_user(session)
            session.query(ApiToken).delete()
            for day, (name, stored, ending) in enumerate(named, start=1):
                session.add(
                    ApiToken(
                        user_id=1,
                        name=name,
                        token_hash=stored,
                        hint=ending,
                        created_at=datetime(2026, 3, day, tzinfo=UTC),
                        last_used_at=None,
                    )
                )
    finally:
        engine.dispose()


def _delete_token(tmp_path: Path, name: str) -> None:
    engine = in_database(tmp_path)
    try:
        with make_session_factory(engine).begin() as session:
            session.query(ApiToken).filter(ApiToken.name == name).delete()
    finally:
        engine.dispose()


def test_a_restore_names_each_token_it_brought_back(run: CliRunner, tmp_path: Path) -> None:
    _with_tokens(run, tmp_path, ("phone", FIRST_STORED, "AAAA"), ("script", SECOND_STORED, "BBBB"))
    dest = tmp_path / "mine.db"
    assert run(["backup", str(dest), "--with-secrets"])[0] == 0
    _delete_token(tmp_path, "script")
    live = tmp_path / "data" / "stocker.db"
    assert _count(live, "api_tokens") == 1

    code, out, err = run(["restore", str(dest)])

    assert (code, err) == (0, "")
    assert _count(live, "api_tokens") == 2
    # J5, and ruling 203's words.
    assert (
        "This backup brought back 2 access tokens, and each works again, also any you "
        "deleted after the backup was made: phone (…AAAA), script (…BBBB)."
    ) in out
    assert "Delete any you no longer use, under Access in Settings." in out
    assert ONLY_WITH_THEM not in out
    assert "Saved places and keys of data sources are there only if" in out
    assert "Start stocker again. Nobody is signed in any more." in out


def test_a_restore_that_brought_one_token_back_says_so_of_one(
    run: CliRunner, tmp_path: Path
) -> None:
    _with_tokens(run, tmp_path, ("phone", FIRST_STORED, "AAAA"))
    dest = tmp_path / "mine.db"
    assert run(["backup", str(dest), "--with-secrets"])[0] == 0

    code, out, _err = run(["restore", str(dest)])

    assert code == 0
    assert (
        "This backup brought back 1 access token, and it works again, even if you "
        "deleted it after the backup was made: phone (…AAAA)."
    ) in out


def test_a_restore_that_brought_none_back_says_nothing_of_tokens_coming_back(
    run: CliRunner, tmp_path: Path
) -> None:
    _with_tokens(run, tmp_path, ("phone", FIRST_STORED, "AAAA"), ("script", SECOND_STORED, "BBBB"))
    dest = tmp_path / "mine.db"
    assert run(["backup", str(dest)])[0] == 0

    code, out, err = run(["restore", str(dest)])

    assert (code, err) == (0, "")
    assert _count(tmp_path / "data" / "stocker.db", "api_tokens") == 0
    assert "brought back" not in out and "works again" not in out
    assert "Delete any you no longer use" not in out
    assert "phone" not in out and "AAAA" not in out
    assert ONLY_WITH_THEM in out


def test_a_token_name_is_printed_without_control_characters(run: CliRunner, tmp_path: Path) -> None:
    # An escape that clears a terminal, a bell, a new line that would start a made-up
    # sentence, and a mark that turns the reading order round.
    _with_tokens(
        run,
        tmp_path,
        ("a\x1b[2Jb", FIRST_STORED, "AAAA"),
        ("c\x07\nd\u202ee\x9b", SECOND_STORED, "B\x1bBB"),
    )
    dest = tmp_path / "mine.db"
    assert run(["backup", str(dest), "--with-secrets"])[0] == 0

    code, out, err = run(["restore", str(dest)])

    assert (code, err) == (0, "")
    assert "a[2Jb (…AAAA), cde (…BBB)." in out
    for character in ("\x1b", "\x07", "\u202e", "\x9b"):
        assert character not in out
    assert out.count("\n") == 5


def test_a_token_name_is_printed_without_what_some_terminals_take_for_a_new_line(
    run: CliRunner, tmp_path: Path
) -> None:
    # T2-M2: a line separator and a paragraph separator.
    _with_tokens(
        run,
        tmp_path,
        ("a\u2028b\u2029c", FIRST_STORED, "A\u2028AA"),
    )
    dest = tmp_path / "mine.db"
    assert run(["backup", str(dest), "--with-secrets"])[0] == 0

    code, out, err = run(["restore", str(dest)])

    assert (code, err) == (0, "")
    assert "abc (…AAA)." in out
    assert "\u2028" not in out and "\u2029" not in out
    assert len(out.splitlines()) == 5


def test_a_long_token_name_is_printed_cut_short(run: CliRunner, tmp_path: Path) -> None:
    # T2-M3. Cut after what a terminal would act on is taken out, so none of the 80 is lost.
    long = "\x1b" * 50 + "n" * 80 + "tail" * 500
    _with_tokens(run, tmp_path, (long, FIRST_STORED, "AAAA"), ("m" * 80, SECOND_STORED, "BBBB"))
    dest = tmp_path / "mine.db"
    assert run(["backup", str(dest), "--with-secrets"])[0] == 0

    code, out, err = run(["restore", str(dest)])

    assert (code, err) == (0, "")
    assert f": {'n' * 80}… (…AAAA), {'m' * 80} (…BBBB)." in out
    assert "tail" not in out


def _spoil_tokens(path: Path, statement: str) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(statement)
    connection.close()


def test_a_restore_reads_a_token_name_that_is_not_utf8(run: CliRunner, tmp_path: Path) -> None:
    # T2-M1: such a name is in no file stocker wrote, and its token works all the same.
    _with_tokens(run, tmp_path, ("phone", FIRST_STORED, "AAAA"), ("script", SECOND_STORED, "BBBB"))
    dest = tmp_path / "mine.db"
    assert run(["backup", str(dest), "--with-secrets"])[0] == 0
    _spoil_tokens(
        dest, "UPDATE api_tokens SET name = CAST(X'70ff6f6e65' AS TEXT) WHERE name = 'phone'"
    )

    code, out, err = run(["restore", str(dest)])

    assert (code, err) == (0, "")
    assert (
        "This backup brought back 2 access tokens, and each works again, also any you "
        "deleted after the backup was made: p\ufffdone (…AAAA), script (…BBBB)."
    ) in out


def test_a_restore_whose_tokens_cannot_be_listed_says_so(
    run: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_tokens(run, tmp_path, ("phone", FIRST_STORED, "AAAA"))
    dest = tmp_path / "mine.db"
    assert run(["backup", str(dest), "--with-secrets"])[0] == 0
    monkeypatch.setattr(cli_admin.backup, "tokens_in", lambda _data_dir: None)

    code, out, err = run(["restore", str(dest)])

    assert (code, err) == (0, "")
    assert f"The backup {dest} was restored." in out
    assert "Start stocker again. Nobody is signed in any more." in out
    assert (
        "The access tokens in the restored database could not be listed. Any it holds "
        "works again, even if you deleted it after the backup was made: look under "
        "Access in Settings, and delete any you no longer use."
    ) in out
    assert "brought back" not in out and ONLY_WITH_THEM not in out
    assert "phone" not in out and "AAAA" not in out and FIRST_STORED not in out


def test_a_token_itself_is_never_printed(run: CliRunner, tmp_path: Path) -> None:
    # A real token, made as the page makes one, and a file that holds far more than
    # four characters where the last four belong.
    assert run(["providers"])[0] == 0
    engine = in_database(tmp_path)
    try:
        with make_session_factory(engine).begin() as session:
            row, plain = access.create_token(session, "phone", datetime(2026, 3, 4, tzinfo=UTC))
            stored = session.get(ApiToken, row.id).token_hash  # type: ignore[union-attr]
            session.add(
                ApiToken(
                    user_id=1,
                    name="script",
                    token_hash=SECOND_STORED,
                    hint=SECOND_STORED,
                    created_at=datetime(2026, 3, 5, tzinfo=UTC),
                    last_used_at=None,
                )
            )
    finally:
        engine.dispose()
    dest = tmp_path / "mine.db"
    assert run(["backup", str(dest), "--with-secrets"])[0] == 0

    code, out, err = run(["restore", str(dest)])

    said = out + err
    # Compared apart from the assertion, so a failure prints no part of either.
    told = {
        "the token": plain in said,
        "five of its characters": plain[-5:] in said,
        "what is stored of it": stored in said or stored[:16] in said,
        "more than four characters of an ending": "bbbbb" in said,
    }
    assert code == 0 and told == dict.fromkeys(told, False)
    shown = plain[-4:] in said
    assert shown and "script (…bbbb)" in said


def test_restore_into_an_empty_data_folder_says_there_was_no_database(
    run: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_a_place_and_a_key(run, tmp_path)
    dest = tmp_path / "mine.db"
    assert run(["backup", str(dest)])[0] == 0
    monkeypatch.setenv("STOCKER_DATA_DIR", str(tmp_path / "third"))

    code, out, err = run(["restore", str(dest)])

    assert (code, err) == (0, "")
    assert "There was no database before it." in out
    assert _count(tmp_path / "third" / "stocker.db", "provider_settings") == 1
    assert list((tmp_path / "third").glob("stocker.db.before-restore-*")) == []


def test_restore_does_not_open_the_database_before_it_replaces_it(
    run: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_a_place_and_a_key(run, tmp_path)
    dest = tmp_path / "mine.db"
    assert run(["backup", str(dest)])[0] == 0
    opened: list[str] = []
    monkeypatch.setattr(cli, "make_engine", lambda *_a, **_k: opened.append("engine"))
    monkeypatch.setattr(cli, "run_migrations", lambda *_a, **_k: opened.append("migrations"))

    assert run(["restore", str(dest)])[0] == 0
    assert opened == []


def test_restore_of_what_is_no_backup_is_refused_in_a_sentence(
    run: CliRunner, tmp_path: Path
) -> None:
    _with_a_place_and_a_key(run, tmp_path)
    live = tmp_path / "data" / "stocker.db"
    before = live.read_bytes()
    notes = tmp_path / "notes.txt"
    notes.write_text("not a database at all\n" * 200)

    code, out, err = run(["restore", str(notes)])

    assert code == 1 and out == ""
    assert "is not a backup stocker can restore" in err and "Nothing was changed." in err
    assert "Traceback" not in err
    assert live.read_bytes() == before and _kept(tmp_path) == []

    code, out, err = run(["restore", str(tmp_path / "not-there.db")])
    assert code == 1 and out == "" and "There is no file at" in err
    assert live.read_bytes() == before


def test_restore_while_stocker_runs_is_refused(run: CliRunner, tmp_path: Path) -> None:
    _with_a_place_and_a_key(run, tmp_path)
    dest = tmp_path / "mine.db"
    assert run(["backup", str(dest)])[0] == 0
    running = SchedulerLock(tmp_path / "data")
    running.acquire()
    try:
        code, out, err = run(["restore", str(dest)])
    finally:
        running.release()
    assert code == 1 and out == ""
    assert "Stop stocker first." in err
    assert _kept(tmp_path) == []


def test_restore_needs_a_file(run: CliRunner) -> None:
    code, _out, err = run(["restore"])
    assert code == 2 and "FILE" in err


# --- stocker import --------------------------------------------------------------------------


def _an_export(with_an_alert: bool = True) -> dict[str, object]:
    """A file as stocker writes one: H12 in a portfolio called ISA, and an alert that
    follows its cost (H13)."""
    trades = [
        {
            "instrument": 1,
            "side": side,
            "trade_date": day,
            "quantity": quantity,
            "price": price,
            "fees": "0",
            "fee_currency": "EUR",
            "paid_currency": "EUR",
            "paid_total": None,
            "fx_rate": None,
            "note": "",
        }
        for side, day, quantity, price in (
            ("buy", "2026-01-05", "20", "50"),
            ("buy", "2026-02-02", "20", "70"),
            ("sell", "2026-03-02", "10", "80"),
        )
    ]
    alert = {
        "instrument": 1,
        "kind": "pct_cost",
        "direction": "rises_to",
        "threshold": "1",
        "original_threshold": "1",
        "target_typed_at": "2026-03-03T10:00:00+00:00",
        "follow_pct": "20",
        "portfolio": None,
        "after_fire": "spend",
        "rearm_margin_pct": "2",
        "cooldown_minutes": 60,
        "note": "",
        "status": "active",
        "armed": True,
        "last_fired_at": None,
    }
    return {
        "stocker_export": 1,
        "exported_at": "2026-03-04T14:40:00+00:00",
        "revision": "0008",
        "settings": {
            "display_currency": "EUR",
            "count_dividends_in_gains": False,
            "theme": "dark",
            "up_is_red": False,
            "time_zone": "Europe/Berlin",
            "hidden_exchanges": [],
            "hide_sold_line": False,
            "hidden_sections": [],
            "show_paid_gain": False,
            "alert_defaults": {
                "after_fire": "spend",
                "rearm_margin_pct": "2",
                "cooldown_minutes": 60,
            },
            "provider_chains": None,
            "provider_switches": {},
        },
        "instruments": [
            {
                "ref": 1,
                "canonical_id": "XETR:ZZZE",
                "kind": "share",
                "mic": "XETR",
                "ticker": "ZZZE",
                "name": "Made-up plc",
                "quote_currency": "EUR",
                "quote_unit_scale": 1,
                "base_asset": None,
                "symbols": {"fake": {"symbol": "ZZZE", "exchange_code": None}},
            }
        ],
        "portfolios": [
            {
                "name": "ISA",
                "cost_method": "fifo",
                "note": "",
                "sort_order": 0,
                "trades": trades,
                "dividends": [],
            }
        ],
        "splits": [],
        "watchlists": [],
        "pins": [],
        "alerts": [alert] if with_an_alert else [],
        "notifiers": [{"kind": "webhook", "name": "Home", "enabled": True, "address": PLACE}],
        "provider_keys": {},
    }


def _written(tmp_path: Path, data: object, name: str = "mine.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_import_brings_a_file_in_and_says_what_came_in(run: CliRunner, tmp_path: Path) -> None:
    file = _written(tmp_path, _an_export())
    code, out, err = run(["import", str(file)])
    assert code == 0 and err == ""
    for sentence in (
        "The file was brought in. Your settings are now the ones in it.",
        "1 portfolio came in.",
        "3 trades came in.",
        "1 alert came in.",
        "Your alerts came in paused. Switch on the ones you still want.",
        "1 saved place for notifications came in.",
    ):
        assert sentence in out, sentence
    # The address of the place is in the file, and is never printed.
    assert PLACE not in out
    database = tmp_path / "data" / "stocker.db"
    assert _count(database, "transactions") == 3
    connection = sqlite3.connect(database)
    try:
        # Paused, and H13's target worked out from the trades once the file was in.
        assert connection.execute("SELECT status, threshold, armed FROM alerts").fetchall() == [
            ("paused", "76", 1)
        ]
        assert connection.execute(
            "SELECT value FROM settings WHERE key = 'display_currency'"
        ).fetchall() == [('"EUR"',)]
    finally:
        connection.close()

    # A second time it is refused: the stocker has something in it now.
    code, out, err = run(["import", str(file)])
    assert code == 1 and out == ""
    assert "This stocker already has a portfolio, ISA." in err
    assert _count(database, "transactions") == 3


def test_import_has_the_past_rates_before_the_command_ends(run: CliRunner, tmp_path: Path) -> None:
    # Ruling 184: a command waits for what follows an import. Begun in the background
    # it would be stopped as the command ends.
    data = _an_export(with_an_alert=False)
    data["settings"]["display_currency"] = "GBP"  # type: ignore[index]
    built: list[DataLayer] = []

    def rates(layer: DataLayer) -> None:
        assert layer.fake is not None
        for day in (date(2026, 1, 5), date(2026, 2, 2), date(2026, 3, 2)):
            layer.fake.set_historical_rate("EUR", "GBP", day, Decimal("0.86"))
        built.append(layer)

    run.on_build.append(rates)
    code, out, err = run(["import", str(_written(tmp_path, data))])
    assert code == 0 and err == "" and "3 trades came in." in out
    (layer,) = built
    assert layer.fake is not None
    asked = [args for method, args in layer.fake.calls if method == "get_historical"]
    assert len(asked) == 3
    assert _count(tmp_path / "data" / "stocker.db", "fx_rates") == 3


def test_import_of_a_file_that_is_wrong_says_where_and_brings_in_nothing(
    run: CliRunner, tmp_path: Path
) -> None:
    data = _an_export()
    data["portfolios"][0]["trades"][2]["quantity"] = "41"  # type: ignore[index]
    code, out, err = run(["import", str(_written(tmp_path, data))])
    assert code == 1 and out == ""
    assert "Nothing was brought in." in err
    assert "Where in the file: portfolios[0].trades[2].quantity." in err
    assert PLACE not in err
    database = tmp_path / "data" / "stocker.db"
    for table in ("portfolios", "transactions", "instruments", "alerts", "notifiers", "settings"):
        assert _count(database, table) == 0, table

    # Refused by a service part of the way in: nothing of what was written stays.
    data = _an_export()
    data["alerts"][0]["note"] = "n" * 201  # type: ignore[index]
    code, out, err = run(["import", str(_written(tmp_path, data))])
    assert code == 1 and "Where in the file: alerts[0].note." in err
    for table in ("portfolios", "transactions", "instruments", "alerts", "notifiers", "settings"):
        assert _count(database, table) == 0, table


def test_import_of_what_is_no_export_or_no_file_is_refused(run: CliRunner, tmp_path: Path) -> None:
    code, out, err = run(["import", str(tmp_path / "not-there.json")])
    assert code == 1 and out == ""
    assert "could not be read. Nothing was brought in." in err

    not_json = tmp_path / "trades.csv"
    not_json.write_bytes(b"portfolio,symbol\r\n")
    code, out, err = run(["import", str(not_json)])
    assert code == 1 and out == ""
    assert "This file is not JSON, so it is not an export from stocker." in err

    too_large = tmp_path / "large.json"
    too_large.write_bytes(b" " * 20_971_521)
    code, out, err = run(["import", str(too_large)])
    assert code == 1 and out == ""
    assert "That file is too large: an export can be 20 MB at most." in err

    code, _out, err = run(["import"])
    assert code == 2 and "FILE.json" in err
