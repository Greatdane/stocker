"""The commands that show market data, run against the fake provider's made-up stocks."""

import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from babel.messages.extract import extract_from_dir
from sqlalchemy import func, select

from cli_runner import CliRunner
from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.models import Instrument, QuoteCache
from stocker.db.session import make_engine, make_session_factory
from stocker.domain.errors import (
    AuthError,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.types import SymbolInfo
from stocker.providers import fake as fake_module
from stocker.providers.registry import Credit, ProviderSpec
from stocker.services.instruments import ensure_instrument

ROOT = Path(__file__).parent.parent
# Stands for anything a provider's error might carry that must never be shown.
SECRET = "zzz-not-for-show"


def fail_everything(run: CliRunner, error: ProviderError) -> None:
    def prepare(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.fail_all(error)

    run.on_build.append(prepare)


def count(tmp_path: Path, model: type) -> int:
    engine = make_engine(Settings(data_dir=tmp_path / "data"))
    try:
        with make_session_factory(engine)() as session:
            return session.scalar(select(func.count()).select_from(model)) or 0
    finally:
        engine.dispose()


def store_demo_share(tmp_path: Path) -> None:
    """Store DEMO.A as the alert page would: it becomes ``FAKE:DEMO.A``."""
    info = SymbolInfo(
        symbol="DEMO.A",
        name="Stored Name",
        kind="share",
        currency="EUR",
        unit_scale=1,
        exchange_code=None,
        base_asset=None,
    )
    settings = Settings(data_dir=tmp_path / "data")
    engine = make_engine(settings)
    try:
        with make_session_factory(engine).begin() as session:
            ensure_instrument(session, info, "fake", _exchanges(settings), datetime.now(UTC))
    finally:
        engine.dispose()


def _exchanges(settings: Settings):  # type: ignore[no-untyped-def]
    from stocker.domain.exchanges import load_exchange_table

    return load_exchange_table(settings.data_dir)


# --- quote -------------------------------------------------------------------------------


def test_quote_prints_price_time_and_source(run: CliRunner) -> None:
    code, out, err = run(["quote", "CRYPTO:DEMO-USD"])
    assert code == 0
    assert "CRYPTO:DEMO-USD" in out and "$25,000.00" in out and "from Fake" in out and "UTC" in out
    assert "Made-up Coin" in out
    assert len(out.splitlines()) == 1 and err == ""


def test_quote_of_an_unknown_exchange_explains_itself(run: CliRunner) -> None:
    code, out, err = run(["quote", "XQQQ:ABC"])
    assert code == 1 and out == "" and "doesn't know the exchange XQQQ" in err


def test_quote_reports_each_failure_and_still_prints_the_rest(run: CliRunner) -> None:
    code, out, err = run(["quote", "FAKE:NOSUCH", "FAKE:DEMO.B"])
    assert code == 1
    assert len(out.splitlines()) == 1 and "FAKE:DEMO.B" in out and "£2.50" in out
    assert len(err.splitlines()) == 1 and "FAKE:NOSUCH" in err


def test_quote_prices_each_unsaved_instrument_on_its_own_and_keeps_nothing(
    run: CliRunner, tmp_path: Path
) -> None:
    code, out, _err = run(["quote", "FAKE:DEMO.A", "FAKE:DEMO.B", "CRYPTO:DEMO-USD"])
    first, second, third = out.splitlines()
    assert code == 0
    assert "FAKE:DEMO.A" in first and "€100.00" in first and "Made-up Company A" in first
    assert "FAKE:DEMO.B" in second and "£2.50" in second
    assert "CRYPTO:DEMO-USD" in third and "$25,000.00" in third
    assert count(tmp_path, QuoteCache) == 0 and count(tmp_path, Instrument) == 0


def test_quote_of_a_stored_instrument_shows_its_stored_name(run: CliRunner, tmp_path: Path) -> None:
    run(["exchanges"])  # the database is there
    store_demo_share(tmp_path)
    code, out, _err = run(["quote", "FAKE:DEMO.A"])
    assert code == 0 and "Stored Name" in out and "€100.00" in out
    assert count(tmp_path, QuoteCache) == 1


def test_quote_without_a_venue_is_a_usage_error(run: CliRunner) -> None:
    code, out, err = run(["quote", "7203"])
    assert code == 2 and out == "" and "7203" in err


@pytest.mark.parametrize(
    ("error", "words"),
    [
        (SymbolNotSupported(SECRET), "knows"),
        (RateLimited(SECRET, retry_after=timedelta(minutes=5)), "Try again later"),
        (ProviderUnavailable(SECRET), "could answer"),
        (AuthError(SECRET), "key was refused"),
    ],
)
def test_quote_says_why_by_the_class_of_the_failure_and_never_repeats_it(
    run: CliRunner, error: ProviderError, words: str
) -> None:
    fail_everything(run, error)
    code, out, err = run(["quote", "FAKE:DEMO.A"])
    assert code == 1 and out == ""
    assert "FAKE:DEMO.A" in err and words in err
    assert SECRET not in err and "Traceback" not in err


def test_the_three_kinds_of_failure_read_differently(run: CliRunner) -> None:
    said = []
    for error in (SymbolNotSupported("x"), RateLimited("x"), ProviderUnavailable("x")):
        run.on_build.clear()
        fail_everything(run, error)
        said.append(run(["quote", "CRYPTO:DEMO-USD"])[2].splitlines()[-1])
    assert len(set(said)) == 3


def test_a_bug_is_one_sentence_and_no_traceback(run: CliRunner) -> None:
    def prepare(_data: DataLayer) -> None:
        raise RuntimeError(SECRET)

    run.on_build.append(prepare)
    code, out, err = run(["quote", "FAKE:DEMO.A"])
    assert code == 1 and out == ""
    assert "RuntimeError" in err and SECRET not in err and "Traceback" not in err


def test_a_credit_is_printed_once_under_the_prices_its_source_gave(
    run: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec_of = fake_module.fake_spec

    def with_credit(fake: fake_module.FakeProvider) -> ProviderSpec:
        credit = Credit("Prices by Nobody", "https://example.invalid", "beside_prices")
        return dataclasses.replace(spec_of(fake), credit=credit)

    monkeypatch.setattr(fake_module, "fake_spec", with_credit)
    code, out, _err = run(["quote", "FAKE:DEMO.A", "FAKE:DEMO.B"])
    assert code == 0 and out.count("Prices by Nobody") == 1
    assert out.splitlines()[-1] == "Prices by Nobody (https://example.invalid)"
    # Nothing was shown, so nothing is credited.
    code, out, _err = run(["quote", "FAKE:NOSUCH"])
    assert "Prices by Nobody" not in out
    _code, out, _err = run(["fx", "EUR", "GBP"])
    assert out.splitlines()[-1] == "Prices by Nobody (https://example.invalid)"
    _code, out, _err = run(["fx", "GBP", "GBP"])
    assert "Prices by Nobody" not in out


def test_no_credit_without_a_source_that_asks_for_one(run: CliRunner) -> None:
    _code, out, _err = run(["quote", "FAKE:DEMO.A"])
    assert len(out.splitlines()) == 1


# --- fx ----------------------------------------------------------------------------------


def test_fx_prints_the_rate_its_date_and_source(run: CliRunner) -> None:
    code, out, err = run(["fx", "eur", "gbp"])
    assert code == 0 and err == ""
    assert out.startswith("1 EUR = 0.85 GBP, rate of ") and out.endswith("from Fake\n")


def test_fx_on_a_date_marks_a_dated_rate_not_live(run: CliRunner) -> None:
    on = datetime.now(UTC).date() - timedelta(days=5)
    code, out, _err = run(["fx", "EUR", "GBP", "--on", on.isoformat()])
    assert code == 0
    assert out.startswith("1 EUR = 0.85 GBP, rate of ") and out.endswith("(not live)\n")
    assert f"{(on - timedelta(days=1)).day} " in out


def test_fx_of_a_currency_to_itself_names_no_source(run: CliRunner) -> None:
    assert run(["fx", "GBP", "GBP"]) == (0, "1 GBP = 1 GBP\n", "")


def test_fx_for_a_pair_nobody_carries_says_so_and_blames_no_connection(run: CliRunner) -> None:
    code, out, err = run(["fx", "GBP", "JPY"])
    assert code == 1 and out == ""
    assert "There is no rate from GBP to JPY" in err and "connection" not in err
    code, out, err = run(["fx", "GBP", "NOPE"])
    assert code == 1 and out == "" and "currency" in err


def test_fx_when_the_provider_cannot_be_reached_or_refuses_says_that(run: CliRunner) -> None:
    fail_everything(run, ProviderUnavailable(SECRET))
    code, out, err = run(["fx", "EUR", "GBP"])
    assert code == 1 and out == "" and "could answer" in err and "connection" in err
    assert "There is no rate" not in err and SECRET not in err
    run.on_build.clear()
    fail_everything(run, RateLimited(SECRET))
    code, out, err = run(["fx", "EUR", "GBP"])
    assert code == 1 and "Try again later" in err and SECRET not in err


@pytest.mark.parametrize(("days_ago", "provisional"), [(0, True), (1, True), (10, False)])
def test_fx_marks_a_rate_for_a_day_not_yet_final_as_provisional(
    run: CliRunner, days_ago: int, provisional: bool
) -> None:
    on = datetime.now(UTC).date() - timedelta(days=days_ago)
    code, out, _err = run(["fx", "EUR", "GBP", "--on", on.isoformat()])
    assert code == 0 and out.startswith("1 EUR = 0.85 GBP, rate of ")
    if provisional:
        assert out.endswith("from Fake (not live, provisional)\n")
    else:
        assert out.endswith("from Fake (not live)\n")
    # Today's rate, asked for as today's, is not a dated one.
    assert "provisional" not in run(["fx", "EUR", "GBP"])[1]
    assert run(["fx", "GBP", "GBP", "--on", on.isoformat()])[1] == "1 GBP = 1 GBP\n"


def test_fx_refuses_a_day_that_has_not_come_and_a_date_it_cannot_read(run: CliRunner) -> None:
    ahead = datetime.now(UTC).date() + timedelta(days=3)
    code, out, err = run(["fx", "EUR", "GBP", "--on", ahead.isoformat()])
    assert code == 1 and out == "" and "future" in err
    code, out, err = run(["fx", "EUR", "GBP", "--on", "yesterday"])
    assert code == 2 and out == ""


# --- history, splits, dividends ----------------------------------------------------------


def test_history_prints_bars_and_the_adjusted_through_line(run: CliRunner) -> None:
    code, out, err = run(["history", "FAKE:DEMO.A"])
    lines = out.splitlines()
    assert code == 0 and err == ""
    assert len(lines) == 31
    assert lines[-1].startswith("Adjusted through ") and lines[-1].endswith(", from Fake")
    # The newest bar closes at the demo price; its columns are plain numbers.
    assert "100.00" in lines[-2] and "€" not in out
    assert "1,290" in lines[-2]


def test_history_takes_fewer_days_and_says_when_there_is_nothing(run: CliRunner) -> None:
    code, out, _err = run(["history", "FAKE:DEMO.A", "--days", "5"])
    assert code == 0 and len(out.splitlines()) in (6, 7)
    code, out, err = run(["history", "FAKE:DEMO.A", "--interval", "30m"])
    assert code == 1 and out == "" and "FAKE:DEMO.A" in err
    code, out, err = run(["history", "FAKE:DEMO.A", "--interval", "1h"])
    assert code == 2


def test_splits_and_dividends(run: CliRunner) -> None:
    code, out, err = run(["splits", "FAKE:DEMO.A"])
    assert code == 0 and err == ""
    assert out.endswith("2 for 1  from Fake\n") and "2025" in out
    code, out, err = run(["dividends", "FAKE:DEMO.A"])
    assert code == 0 and out.endswith("€0.50 per share  from Fake\n") and "15 Sept 2025" in out
    code, out, err = run(["dividends", "FAKE:DEMO.B"])
    assert code == 0 and "£0.04 per share" in out


def test_no_splits_or_dividends_is_said_in_a_sentence(run: CliRunner) -> None:
    code, out, _err = run(["splits", "FAKE:DEMO.B"])
    assert code == 0 and "FAKE:DEMO.B" in out and "no splits" in out
    code, out, _err = run(["dividends", "CRYPTO:DEMO-USD"])
    assert code == 0 and "no dividends" in out
    code, out, err = run(["splits", "FAKE:NOSUCH"])
    assert code == 1 and out == "" and "FAKE:NOSUCH" in err


# --- search ------------------------------------------------------------------------------


def test_search_prints_canonical_ids(run: CliRunner) -> None:
    code, out, err = run(["search", "demo"])
    first, second, third = out.splitlines()
    assert code == 0 and err == ""
    assert first.startswith("FAKE:DEMO.A  DEMO.A  Made-up Company A")
    assert second.startswith("FAKE:DEMO.B  DEMO.B")
    assert third.startswith("CRYPTO:DEMO-USD  DEMO-USD  Made-up Coin")
    code, out, _err = run(["search", "demo", "--limit", "1"])
    assert len(out.splitlines()) == 1


def test_an_empty_search_is_never_a_definite_no(run: CliRunner) -> None:
    code, out, err = run(["search", "zzzz"])
    assert code == 0 and err == ""
    assert "zzzz" in out and "try again" in out.lower()
    assert "no such" not in out.lower() and "does not exist" not in out.lower()


def test_a_search_nobody_could_answer_says_why(run: CliRunner) -> None:
    fail_everything(run, RateLimited(SECRET))
    code, out, err = run(["search", "demo"])
    assert code == 1 and out == "" and "Try again later" in err and SECRET not in err


# --- every sentence can be translated ----------------------------------------------------


def test_every_cli_sentence_is_extractable() -> None:
    found = {
        message
        for _file, _line, message, _comments, _context in extract_from_dir(
            str(ROOT / "src"), method_map=[("stocker/**.py", "python")]
        )
    }
    assert "1 {base} = {rate} {quote}, rate of {date} from {source}" in found
    assert "Repaired {repaired}, could not repair {failed}." in found
