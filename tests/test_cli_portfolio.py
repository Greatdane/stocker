"""``stocker portfolio``, ``trade``, ``holdings``, ``settings`` and ``watchlist``, run
against the fake provider's made-up stocks."""

import dataclasses
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import money_data
import pytest
from babel.messages.extract import extract_from_dir
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cli_runner import CliRunner
from stocker import cli_portfolio
from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.models import (
    Alert,
    CorporateAction,
    DividendEntry,
    FxRateRow,
    Instrument,
    Portfolio,
    Transaction,
    Watchlist,
    WatchlistItem,
)
from stocker.db.session import ensure_local_user, make_engine, make_session_factory
from stocker.domain.errors import (
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.types import Bar, BarSeries, Dividend, SymbolInfo
from stocker.providers import fake as fake_module
from stocker.providers.registry import Credit, ProviderSpec
from stocker.scheduler.jobs import DailyRuns, daily_runs
from stocker.scheduler.runner import first_daily_run
from stocker.services.export import CSV_COLUMNS
from stocker.services.trade_import import Changed

ROOT = Path(__file__).parent.parent
# Stands for anything a provider's error might carry that must never be shown.
SECRET = "zzz-not-for-show"
# After DEMO.A's made-up split of 2 June 2025, so that no split applies to a trade then.
AFTER_THE_SPLIT = "2025-07-01"
# Digits that are not 0 to 9: Python would read them as ten.
TEN_IN_OTHER_DIGITS = "\N{ARABIC-INDIC DIGIT ONE}\N{ARABIC-INDIC DIGIT ZERO}"
BUY = ["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", AFTER_THE_SPLIT, "10", "50"]


@contextmanager
def database(tmp_path: Path) -> Iterator[Session]:
    """The database the commands write to, to look into or to put something in."""
    engine = make_engine(Settings(data_dir=tmp_path / "data"))
    try:
        with make_session_factory(engine).begin() as session:
            yield session
    finally:
        engine.dispose()


def count(tmp_path: Path, model: type) -> int:
    with database(tmp_path) as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


def fail_everything(run: CliRunner, error: ProviderError) -> None:
    def prepare(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.fail_all(error)

    run.on_build.append(prepare)


@pytest.fixture
def broker(run: CliRunner) -> CliRunner:
    """The runner, with a portfolio called Broker A already there."""
    assert run(["portfolio", "add", "Broker A"])[0] == 0
    return run


# --- portfolio ---------------------------------------------------------------------------


def test_a_portfolio_is_added_listed_and_its_method_changed(run: CliRunner) -> None:
    code, out, err = run(["portfolio", "add", "Broker A"])
    assert code == 0 and err == ""
    assert len(out.splitlines()) == 1 and "Broker A" in out and "First in, first out" in out
    code, out, _ = run(["portfolio", "list"])
    assert code == 0 and "Broker A" in out and "First in, first out" in out
    code, out, _ = run(["portfolio", "method", "Broker A", "average"])
    assert code == 0
    assert "Average cost" in out and "changes the gains already shown for shares you sold" in out
    code, out, _ = run(["portfolio", "list"])
    assert "Average cost" in out and "First in, first out" not in out


def test_a_portfolio_can_be_added_with_its_method(run: CliRunner) -> None:
    code, out, _ = run(["portfolio", "add", "Broker B", "--method", "average"])
    assert code == 0 and "Average cost" in out
    code, _, err = run(["portfolio", "add", "Broker C", "--method", "lifo"])
    assert code == 2 and "lifo" in err


def test_portfolio_alone_lists_them_and_says_when_there_are_none(run: CliRunner) -> None:
    code, out, err = run(["portfolio"])
    assert code == 0 and err == "" and "no portfolios" in out and "stocker portfolio add" in out
    run(["portfolio", "add", "Broker B"])
    run(["portfolio", "add", "broker a"])
    code, out, _ = run(["portfolio"])
    assert [line.split("  ")[0] for line in out.splitlines()] == ["broker a", "Broker B"]


def test_a_name_already_taken_is_refused_whatever_the_capitals(broker: CliRunner) -> None:
    code, out, err = broker(["portfolio", "add", "broker a"])
    assert code == 1 and out == "" and "already a portfolio called Broker A" in err


def test_a_portfolio_is_renamed_and_found_whatever_the_capitals(broker: CliRunner) -> None:
    code, out, _ = broker(["portfolio", "rename", "BROKER A", "Pension"])
    assert code == 0 and "Pension" in out
    code, out, _ = broker(["portfolio", "list"])
    assert "Pension" in out and "Broker A" not in out
    code, out, err = broker(["portfolio", "rename", "Broker A", "Other"])
    assert code == 1 and out == "" and "no portfolio called Broker A" in err


def test_a_portfolio_with_trades_is_deleted_only_when_told(
    broker: CliRunner, tmp_path: Path
) -> None:
    assert broker(BUY)[0] == 0
    code, out, err = broker(["portfolio", "delete", "Broker A"])
    assert code == 1 and out == "" and "--with-trades" in err and "1" in err
    assert count(tmp_path, Portfolio) == 1 and count(tmp_path, Transaction) == 1
    code, out, err = broker(["portfolio", "delete", "Broker A", "--with-trades"])
    assert code == 0 and err == "" and "Broker A" in out
    assert count(tmp_path, Portfolio) == 0 and count(tmp_path, Transaction) == 0
    # The instrument stays: it is not the portfolio's.
    assert count(tmp_path, Instrument) == 1


def test_an_empty_portfolio_is_deleted_for_the_asking(broker: CliRunner, tmp_path: Path) -> None:
    code, out, _ = broker(["portfolio", "delete", "Broker A"])
    assert code == 0 and "deleted" in out and count(tmp_path, Portfolio) == 0


# --- trade -------------------------------------------------------------------------------


def test_a_trade_is_added_for_a_stock_not_yet_stored_and_listed_as_traded(
    broker: CliRunner, tmp_path: Path
) -> None:
    assert count(tmp_path, Instrument) == 0
    code, out, err = broker([*BUY, "--fees", "1.5", "--note", "the first"])
    assert code == 0 and err == ""
    assert len(out.splitlines()) == 1 and "Broker A" in out and "FAKE:DEMO.A" in out
    with database(tmp_path) as session:
        (stored,) = session.scalars(select(Instrument))
        assert (stored.canonical_id, stored.quote_currency) == ("FAKE:DEMO.A", "EUR")
        (row,) = session.scalars(select(Transaction))
        assert (row.side, row.trade_date, row.note) == ("buy", date(2025, 7, 1), "the first")
        assert (str(row.quantity), str(row.price), str(row.fees)) == ("10", "50", "1.5")
        assert (row.fee_currency, row.paid_currency) == ("EUR", "EUR")
        trade_id = row.id

    code, out, err = broker(["trade", "list"])
    assert code == 0 and err == ""
    (line,) = out.splitlines()
    for shown in (str(trade_id), "1 Jul 2025", "Broker A", "FAKE:DEMO.A", "Buy", "10", "€50.00"):
        assert shown in line
    assert "€1.50" in line
    # Nothing was paid in another currency, and no split applies to it.
    assert "real rate" not in line and "after splits" not in line

    # A second trade finds the instrument stored, and does not store it again.
    assert (
        broker(["trade", "add", "Broker A", "FAKE:DEMO.A", "sell", "2025-08-01", "4", "55"])[0] == 0
    )
    assert count(tmp_path, Instrument) == 1 and count(tmp_path, Transaction) == 2


def test_a_split_after_a_trade_is_shown_beside_it_and_never_in_its_place(
    broker: CliRunner, tmp_path: Path
) -> None:
    broker(BUY)
    with database(tmp_path) as session:
        (stored,) = session.scalars(select(Instrument))
        for ex_date, ratio_to in ((date(2025, 9, 1), 4), (date(2026, 1, 5), 5)):
            session.add(
                CorporateAction(
                    instrument_id=stored.id,
                    type="split",
                    ex_date=ex_date,
                    ratio_from=1,
                    ratio_to=ratio_to,
                    source="fake",
                    status="applied",
                    detected_at=datetime.now(UTC),
                )
            )
    broker(["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", "2026-02-02", "3", "2.75"])
    _, out, _ = broker(["trade", "list"])
    before, after = out.splitlines()
    # As traded first: ten at fifty. Then, labelled, what that is now.
    assert "10" in before and "€50.00" in before
    assert before.index("€50.00") < before.index("now 200 at €2.50 each, after splits")
    assert "after splits" not in after and "€2.75" in after


def test_a_trade_paid_in_another_currency_shows_what_was_paid_and_your_real_rate(
    broker: CliRunner,
) -> None:
    paid = ["--paid-currency", "GBP", "--fee-currency", "GBP", "--fees", "5"]
    assert broker([*BUY, *paid, "--paid-total", "430"])[0] == 0
    sell = ["trade", "add", "Broker A", "FAKE:DEMO.A", "sell", "2025-08-01", "4", "55"]
    assert broker([*sell, "--paid-currency", "GBP", "--fx-rate", "0.9"])[0] == 0
    _, out, _ = broker(["trade", "list"])
    bought, sold = out.splitlines()
    # (430 - 5) / (10 x 50)
    assert "£5.00" in bought and "paid £430.00" in bought
    assert "your real rate: 1 EUR = 0.85 GBP" in bought
    assert "your real rate: 1 EUR = 0.9 GBP" in sold and "paid" not in sold


def test_trades_are_listed_for_one_portfolio_or_one_instrument(broker: CliRunner) -> None:
    broker(["portfolio", "add", "Broker B"])
    broker(BUY)
    broker(["trade", "add", "Broker B", "FAKE:DEMO.B", "buy", AFTER_THE_SPLIT, "7", "2.5"])
    broker(["trade", "add", "Broker B", "FAKE:DEMO.A", "buy", AFTER_THE_SPLIT, "8", "50"])

    def listed(*args: str) -> list[str]:
        code, out, err = broker(["trade", "list", *args])
        assert code == 0 and err == ""
        return out.splitlines()

    assert len(listed()) == 3
    assert len(listed("broker a")) == 1 and "Broker A" in listed("broker a")[0]
    assert len(listed("Broker B")) == 2
    (line,) = listed("Broker B", "FAKE:DEMO.B")
    assert "FAKE:DEMO.B" in line and "£2.50" in line
    assert "no trades" in listed("Broker A", "FAKE:DEMO.B")[0]
    assert "no trades" in listed("Broker A", "FAKE:NOSUCH")[0]
    code, out, err = broker(["trade", "list", "Broker C"])
    assert code == 1 and out == "" and "no portfolio called Broker C" in err


def test_a_refused_trade_says_why_and_exits_1(broker: CliRunner, tmp_path: Path) -> None:
    broker(BUY)
    sell = ["trade", "add", "Broker A", "FAKE:DEMO.A", "sell", "2025-08-01", "11", "55"]
    code, out, err = broker(sell)
    assert code == 1 and out == ""
    assert len(err.splitlines()) == 1 and "sells more than there is" in err and "10" in err
    assert count(tmp_path, Transaction) == 1

    for wrong, words in (
        (["--paid-total", "100"], "another currency"),
        (["--fee-currency", "GBX"], "smaller unit of GBP"),
        (["--paid-currency", "gbp"], "not a currency"),
        (["--fee-currency", "USD", "--fees", "1"], "fees have to be in EUR"),
    ):
        code, out, err = broker([*BUY, *wrong])
        assert code == 1 and out == "" and words in err, wrong
    tomorrow = (datetime.now(UTC).date() + timedelta(days=3)).isoformat()
    code, _, err = broker(["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", tomorrow, "1", "50"])
    assert code == 1 and "future" in err
    assert count(tmp_path, Transaction) == 1


def test_an_index_is_not_traded(broker: CliRunner, tmp_path: Path) -> None:
    def prepare(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.set_info(
            "ZZZI",
            SymbolInfo(
                symbol="ZZZI",
                name="Made-up Index",
                kind="index",
                currency="EUR",
                unit_scale=1,
                exchange_code=None,
                base_asset=None,
            ),
        )

    broker.on_build.append(prepare)
    code, out, err = broker(
        ["trade", "add", "Broker A", "INDEX:ZZZI", "buy", AFTER_THE_SPLIT, "1", "50"]
    )
    assert code == 1 and out == "" and "watched, not held" in err
    assert count(tmp_path, Transaction) == 0


def test_a_trade_needs_a_portfolio_that_is_there_before_anything_is_stored(
    run: CliRunner, tmp_path: Path
) -> None:
    code, out, err = run(BUY)
    assert code == 1 and out == "" and "no portfolio called Broker A" in err
    assert count(tmp_path, Instrument) == 0


def test_a_trade_in_something_no_provider_knows_is_refused(
    broker: CliRunner, tmp_path: Path
) -> None:
    code, out, err = broker(
        ["trade", "add", "Broker A", "FAKE:NOSUCH", "buy", "2025-07-01", "1", "5"]
    )
    assert code == 1 and out == "" and "FAKE:NOSUCH" in err and "no provider in use knows it" in err
    code, out, err = broker(["trade", "add", "Broker A", "XQQQ:ABC", "buy", "2025-07-01", "1", "5"])
    assert code == 1 and out == "" and "doesn't know the exchange XQQQ" in err
    assert count(tmp_path, Instrument) == 0 and count(tmp_path, Transaction) == 0


def test_a_provider_that_cannot_be_asked_is_not_repeated_and_nothing_is_stored(
    broker: CliRunner, tmp_path: Path
) -> None:
    fail_everything(broker, RateLimited(SECRET))
    code, out, err = broker(BUY)
    assert code == 1 and out == "" and "Try again later" in err and SECRET not in err
    assert count(tmp_path, Instrument) == 0 and count(tmp_path, Transaction) == 0


@pytest.mark.parametrize(
    "number",
    [
        "1,234",
        "1e3",
        "ten",
        "1.",
        "0x10",
        "NaN",
        "Infinity",
        "-5",
        "+5",
        TEN_IN_OTHER_DIGITS,
    ],
)
def test_a_number_is_written_with_a_full_stop_and_no_grouping(
    broker: CliRunner, tmp_path: Path, number: str
) -> None:
    code, out, err = broker([*BUY[:-2], number, "50"])
    assert code == 2 and out == "" and "full stop" in err
    code, out, err = broker([*BUY, "--fees", number])
    assert code == 2 and "full stop" in err
    assert count(tmp_path, Transaction) == 0


def test_a_total_and_a_rate_are_not_both_taken(broker: CliRunner) -> None:
    code, _, err = broker([*BUY, "--paid-currency", "GBP", "--paid-total", "430", "--fx-rate", "1"])
    assert code == 2 and "--fx-rate" in err


def test_a_trade_is_deleted_unless_a_sell_needs_it(broker: CliRunner, tmp_path: Path) -> None:
    broker(BUY)
    broker(["trade", "add", "Broker A", "FAKE:DEMO.A", "sell", "2025-08-01", "4", "55"])
    with database(tmp_path) as session:
        buy, sell = (row.id for row in session.scalars(select(Transaction).order_by("id")))
    code, out, err = broker(["trade", "delete", str(buy)])
    assert code == 1 and out == "" and f"trade {sell}" in err
    assert count(tmp_path, Transaction) == 2
    code, out, err = broker(["trade", "delete", str(sell)])
    assert code == 0 and err == "" and f"Trade {sell} is deleted" in out
    assert broker(["trade", "delete", str(buy)])[0] == 0
    assert count(tmp_path, Transaction) == 0
    code, out, err = broker(["trade", "delete", str(buy)])
    assert code == 1 and out == "" and "not there" in err


# --- the wording ---------------------------------------------------------------------------


def test_nothing_on_the_command_line_calls_a_method_a_tax_method(run: CliRunner) -> None:
    shown = ""
    for command in (
        ["portfolio"],
        *(["portfolio", action] for action in ("list", "add", "method", "rename", "delete")),
        ["trade"],
        *(["trade", action] for action in ("add", "list", "delete", "import")),
        ["holdings"],
        ["settings"],
        *(
            ["settings", action]
            for action in (
                "display-currency",
                "count-dividends",
                "theme",
                "colours",
                "time-zone",
                "sold-line",
                "exchanges",
                "alert-defaults",
            )
        ),
        ["split"],
        *(["split", action] for action in ("add", "correct", "ignore", "restore", "sync")),
    ):
        code, out, err = run([*command, "--help"])
        assert code == 0 and err == ""
        shown += out
    run(["portfolio", "add", "Broker A"])
    for command in (
        ["portfolio", "method", "Broker A", "average"],
        ["portfolio", "method", "Broker A", "fifo"],
        ["portfolio", "list"],
        ["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", recent(10), "10", "50"],
        ["trade", "add", "Broker A", "FAKE:DEMO.A", "sell", recent(5), "4", "55"],
        ["holdings", "--in", "GBP"],
        ["holdings"],
        ["portfolio", "method", "Broker A", "average"],
        ["holdings", "Broker A", "--in", "EUR"],
        ["settings"],
        ["settings", "count-dividends", "on"],
    ):
        code, out, err = run(command)
        assert code == 0, (command, err)
        shown += out + err
    assert "From shares you sold" in shown and "left out" in shown
    assert "First in, first out" in shown and "Average cost" in shown
    assert "full stop" in shown and "1234.56" in shown
    for word in ("tax", "taxes", "taxable", "HMRC", "IRS", "lot", "lots"):
        assert re.search(rf"\b{word}\b", shown, re.IGNORECASE) is None, word


def test_every_portfolio_and_trade_sentence_is_extractable() -> None:
    found = {
        message
        for _file, _line, message, _comments, _context in extract_from_dir(
            str(ROOT / "src"), method_map=[("stocker/**.py", "python")]
        )
    }
    assert (
        "Changing how cost is worked out changes the gains already shown for shares you sold."
        in found
    )
    assert "now {quantity} at {price} each, after splits" in found
    assert "First in, first out" in found and "Average cost" in found
    assert "From shares you sold: {gain}" in found
    assert "{figure} (estimated; a recent day's rate, not final)" in found
    assert "No source had a rate from {base} to {quote} for {day} when asked." in found


def test_an_instrument_the_provider_refuses_by_name_is_not_stored(
    broker: CliRunner, tmp_path: Path
) -> None:
    fail_everything(broker, SymbolNotSupported(SECRET))
    code, out, err = broker(BUY)
    assert code == 1 and out == "" and "no provider in use knows it" in err and SECRET not in err
    assert count(tmp_path, Instrument) == 0


# --- holdings ----------------------------------------------------------------------------


def recent(days_ago: int) -> str:
    """A day the made-up exchange rates reach back to: they cover the last thirty."""
    return (datetime.now(UTC).date() - timedelta(days=days_ago)).isoformat()


def money(line: str) -> list[Decimal]:
    """Every amount of pounds printed in ``line``, in order, with its sign."""
    return [
        Decimal(sign + digits.replace(",", ""))
        for sign, digits in re.findall(r"(-?)£([0-9,]+\.[0-9]{2})(?![0-9])", line)
    ]


def line_with(out: str, start: str) -> str:
    """The first line of ``out`` that starts with ``start``: a holding's, before the totals'."""
    return next(line for line in out.splitlines() if line.strip().startswith(start))


def test_holdings_prints_the_split_and_its_parts_sum_as_printed(
    broker: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credited: list[list[str]] = []
    monkeypatch.setattr(
        cli_portfolio, "print_credits", lambda _data, sources, _out: credited.append(list(sources))
    )
    # Three at 33.333 euros, paid for in pounds: 80.005 for 99.999, when 84.99915 is
    # what they come to at the made-up rate of 0.85 now.
    paid = ["--paid-currency", "GBP", "--paid-total", "80.005"]
    bought = ["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", recent(10), "3", "33.333"]
    assert broker([*bought, *paid])[0] == 0
    code, out, err = broker(["holdings", "--in", "GBP"])
    assert code == 0 and err == ""
    lines = out.splitlines()
    assert "Broker A" in lines[0] and "FAKE:DEMO.A" in lines[0] and "Made-up Company A" in lines[0]
    assert line_with(out, "Held:").strip() == "Held: 3"
    cost = line_with(out, "Cost:")
    assert "€100.00" in cost and "€33.333 each" in cost and "First in, first out" in cost
    price = line_with(out, "Price:")
    assert "€100.00" in price and "from Fake" in price and "UTC" in price
    # Each holding first, then the totals: here they are the same figures.
    values = [line for line in lines if line.strip().startswith("Value:")]
    assert len(values) == 2 and all(money(line) == [Decimal("255.00")] for line in values)
    assert "1 EUR = 0.85 GBP" in values[0] and "the rate of" not in values[0]
    gains = [line for line in lines if line.strip().startswith("Since you bought:")]
    assert len(gains) == 2
    for gain in gains:
        # 174.995 in all: 170.00085 from the price and 4.99415 from the rate. Each
        # rounds to 175.00, 170.00 and 4.99, and what the parts are then short by goes
        # to the larger, so that what is printed adds up.
        total, from_price, from_rates = money(gain)
        assert (total, from_price, from_rates) == (
            Decimal("175.00"),
            Decimal("170.01"),
            Decimal("4.99"),
        )
        assert from_price + from_rates == total
        assert "218.73%" in gain and "from the share price" in gain
        assert "from exchange rates" in gain
        # What was paid is known: nothing here is estimated.
        assert "estimated" not in gain and "not final" not in gain
    assert "From shares you sold" not in out and "left out" not in out
    assert any("All portfolios" in line and "GBP" in line for line in lines)
    assert credited == [["fake"]]

    # A sell, in euros: what it fetched in pounds is at the rate of its day, and says so.
    assert broker(["trade", "add", "Broker A", "FAKE:DEMO.A", "sell", recent(5), "1", "40"])[0] == 0
    code, out, err = broker(["holdings", "Broker A", "--in", "GBP"])
    assert code == 0 and err == ""
    sold = [line for line in out.splitlines() if line.strip().startswith("From shares you sold:")]
    # 40 x 0.85, less a third of 80.005.
    assert len(sold) == 2 and all(money(line) == [Decimal("7.33")] for line in sold)
    assert all("(estimated)" in line for line in sold)
    assert line_with(out, "Held:").strip() == "Held: 2"
    assert any(line.startswith("Broker A, in GBP") for line in out.splitlines())
    # Nothing was stored but what the rate service keeps of its own accord.
    with database(tmp_path) as session:
        assert count(tmp_path, Transaction) == 2
        assert {row.kind for row in session.scalars(select(FxRateRow))} <= {"live", "daily"}


def test_holdings_shows_no_split_for_a_holding_in_the_display_currency(broker: CliRunner) -> None:
    assert (
        broker(["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", recent(10), "10", "50"])[0] == 0
    )
    code, out, err = broker(["holdings", "--in", "EUR"])
    assert code == 0 and err == ""
    gain = [line for line in out.splitlines() if line.strip().startswith("Since you bought:")]
    assert len(gain) == 2 and all("€500.00" in line and "100%" in line for line in gain)
    assert "from exchange rates" not in out and "1 EUR" not in out


def test_a_current_rate_that_is_not_live_is_shown_with_its_date(broker: CliRunner) -> None:
    assert (
        broker(["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", recent(10), "10", "50"])[0] == 0
    )
    published = datetime.now(UTC).date() - timedelta(days=3)

    def daily_only(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.set_rate("EUR", "GBP", Decimal("0.85"), rate_date=published, live=False)

    broker.on_build.append(daily_only)
    code, out, err = broker(["holdings", "--in", "GBP"])
    assert code == 0 and err == ""
    value = line_with(out, "Value:")
    assert "1 EUR = 0.85 GBP, the rate of" in value
    assert value.endswith(f"{published.day} {published:%b %Y}")
    # The cost is at the rate of the day of the trade, and says it is estimated.
    assert "(estimated)" in line_with(out, "Since you bought:")


def test_printed_value_less_cost_is_the_printed_gain(broker: CliRunner) -> None:
    # 1.00006 at 100 euros is worth 100.006, and cost 50.003 and a fee of 0.001: 50.004.
    # The gain is 50.002, which alone would print as 50.00 beside 100.01 and 50.00.
    bought = ["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", recent(10), "1.00006", "50"]
    assert broker([*bought, "--fees", "0.001"])[0] == 0
    code, out, err = broker(["holdings", "--in", "EUR"])
    assert code == 0 and err == ""

    def euros(line: str) -> Decimal:
        return Decimal(re.findall(r"€([0-9.,]+)", line)[0].replace(",", ""))

    lines = [line.strip() for line in out.splitlines()]
    total = next(i for i, line in enumerate(lines) if line.startswith("All portfolios"))
    # The holding's own block, in its own currency, and then the totals.
    for block in (lines[:total], lines[total:]):
        value, cost, gain = (
            euros(next(line for line in block if line.startswith(start)))
            for start in ("Value:", "Cost:", "Since you bought:")
        )
        assert (value, cost, gain) == (Decimal("100.01"), Decimal("50.00"), Decimal("50.01"))
        assert value - cost == gain

    # In another currency the parts still add up to the gain that is printed, and that
    # is still the value printed less the cost printed.
    code, out, err = broker(["holdings", "--in", "GBP"])
    assert code == 0 and err == ""
    totals = out.split("All portfolios")[1]
    (value,) = money(line_with(totals, "Value:"))
    (cost,) = money(line_with(totals, "Cost:"))
    gain, from_price, from_rates = money(line_with(totals, "Since you bought:"))
    assert value - cost == gain == from_price + from_rates

    # Counted dividends are a part of their own: value less cost, and the dividends.
    assert broker(BUY)[0] == 0
    assert broker(["settings", "count-dividends", "on"])[0] == 0
    code, out, err = broker(["holdings", "--in", "EUR"])
    totals = out.split("All portfolios")[1]
    value, cost = euros(line_with(totals, "Value:")), euros(line_with(totals, "Cost:"))
    gain, from_price, from_dividends = (
        Decimal(found) for found in re.findall(r"€([0-9.,]+)", line_with(totals, "Since you"))
    )
    assert (value, cost, from_dividends) == (Decimal("1100.01"), Decimal("550.00"), 5)
    assert gain == value - cost + from_dividends == from_price + from_dividends


def test_an_estimated_total_cost_is_marked(broker: CliRunner) -> None:
    # Paid in euros and shown in pounds: what it cost in pounds is at the rate of the day.
    assert (
        broker(["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", recent(10), "10", "50"])[0] == 0
    )
    code, out, err = broker(["holdings", "--in", "GBP"])
    assert code == 0 and err == ""
    cost = line_with(out.split("All portfolios")[1], "Cost:")
    assert money(cost) and cost.endswith("(estimated)")
    # Shown in the currency it was paid in, nothing about it is estimated.
    code, out, err = broker(["holdings", "--in", "EUR"])
    assert line_with(out.split("All portfolios")[1], "Cost:").strip() == "Cost: €500.00"


def test_yesterdays_rate_is_not_called_todays(broker: CliRunner) -> None:
    # A rate is not final for a day or two after its day: yesterday's is no more final
    # than today's, and is not today's.
    assert broker(["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", recent(1), "10", "50"])[0] == 0
    code, out, err = broker(["holdings", "--in", "GBP"])
    assert code == 0 and err == ""
    gains = [line for line in out.splitlines() if line.strip().startswith("Since you bought:")]
    assert len(gains) == 2
    assert all(line.endswith("(estimated; a recent day's rate, not final)") for line in gains)
    assert "today's rate" not in out


def test_holdings_names_what_was_left_out_and_why(broker: CliRunner) -> None:
    day = recent(10)
    assert broker(["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", day, "10", "50"])[0] == 0
    assert (
        broker(["trade", "add", "Broker A", "CRYPTO:DEMO-USD", "buy", day, "0.5", "20000"])[0] == 0
    )
    # Nobody has a rate from euros to dollars: the made-up ones are all into pounds.
    code, out, err = broker(["holdings", "--in", "USD"])
    assert code == 0 and err == ""
    lines = out.splitlines()
    # The totals are the coin's alone: 12,500 for what cost 10,000.
    total = next(i for i, line in enumerate(lines) if line.startswith("All portfolios"))
    totals = "\n".join(lines[total:])
    assert "$12,500.00" in totals and "$10,000.00" in totals and "$2,500.00" in totals
    (left,) = [line for line in lines[total:] if "left out" in line]
    assert "FAKE:DEMO.A" in left and "Broker A" in left and "since you bought" in left
    assert "No source had a current rate from EUR to USD when asked." in left
    assert "CRYPTO:DEMO-USD" not in left
    # The holding itself still shows what needs no rate.
    block = "\n".join(lines[:total])
    assert "€500.00" in block and "€50.00 each" in block and "€100.00" in block

    # A portfolio that is not there is said, and nothing is shown.
    code, out, err = broker(["holdings", "Broker Z"])
    assert code == 1 and out == "" and "no portfolio called Broker Z" in err
    code, out, err = broker(["holdings", "--in", "pounds"])
    assert code == 2 and out == "" and "pounds is not a currency" in err


def test_holdings_says_when_a_source_could_not_be_asked(broker: CliRunner) -> None:
    assert (
        broker(["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", recent(10), "10", "50"])[0] == 0
    )
    assert broker(["trade", "add", "Broker A", "FAKE:DEMO.A", "sell", recent(5), "4", "55"])[0] == 0
    fail_everything(broker, RateLimited(SECRET))
    code, out, err = broker(["holdings", "--in", "GBP"])
    assert code == 0 and SECRET not in out + err
    (left,) = [line for line in out.splitlines() if "left out" in line]
    assert "both totals" in left
    assert "No price could be had for it just now." in left
    assert "could not be asked for just now" in left and "Try again later." in left
    # Neither figure is shown as nothing: each says it was not worked out.
    assert "Value:" not in out and "£" not in out and "All portfolios" not in out
    assert "Since you bought: not worked out" in out
    assert "From shares you sold: not worked out" in out


def test_holdings_with_no_trades_says_so(broker: CliRunner) -> None:
    code, out, err = broker(["holdings"])
    assert code == 0 and err == "" and "no trades" in out and "stocker trade add" in out


def test_the_display_currency_setting_is_used_when_none_is_given(broker: CliRunner) -> None:
    code, out, err = broker(["settings"])
    assert code == 0 and err == ""
    assert "USD" in out and "Dividends are not counted in gains." in out
    assert (
        broker(["trade", "add", "Broker A", "FAKE:DEMO.B", "buy", recent(10), "100", "2"])[0] == 0
    )
    # Dollars until told: and nobody has a rate from pounds to dollars.
    code, out, _ = broker(["holdings"])
    assert code == 0 and "All portfolios" not in out and "left out" in out

    code, out, err = broker(["settings", "display-currency", "gbp"])
    assert code == 0 and err == "" and "GBP" in out
    code, out, _ = broker(["settings"])
    assert "GBP" in out and "USD" not in out
    code, out, err = broker(["holdings"])
    assert code == 0 and err == ""
    assert "All portfolios, in GBP" in out and "left out" not in out
    # A hundred at 2.50, bought at 2.
    assert money(line_with(out.split("All portfolios")[1], "Since you bought:")) == [
        Decimal("50.00")
    ]
    # Asked for by name, another currency is used that once, and the setting stays.
    code, out, _ = broker(["holdings", "--in", "USD"])
    assert "left out" in out
    assert "GBP" in broker(["settings"])[1]

    code, out, err = broker(["settings", "display-currency", "GBX"])
    assert code == 2 and out == "" and "GBX is a smaller unit of GBP" in err
    assert "GBP" in broker(["settings"])[1]


def test_counting_dividends_is_switched_on_and_off(run: CliRunner) -> None:
    code, out, err = run(["settings", "count-dividends", "on"])
    assert code == 0 and err == "" and "Dividends are now counted in gains." in out
    assert "Dividends are counted in gains." in run(["settings"])[1]
    code, out, err = run(["settings", "count-dividends", "off"])
    assert code == 0 and "Dividends are no longer counted in gains." in out
    assert "Dividends are not counted in gains." in run(["settings"])[1]
    assert run(["settings", "count-dividends", "maybe"])[0] == 2


def test_what_a_new_alert_starts_with_is_shown_and_set(run: CliRunner) -> None:
    again = (
        "An alert that keeps alerting is armed again once the price has moved back by {margin}, "
        "and fires no sooner than {minutes} after it last fired."
    )
    assert run(["settings"])[1].splitlines()[-2:] == [
        "A new alert fires once.",
        again.format(margin="2%", minutes="60 minutes"),
    ]

    code, out, err = run(
        ["settings", "alert-defaults", "keep", "--margin", "3.5", "--cooldown", "1"]
    )
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "A new alert now keeps alerting.",
        again.format(margin="3.5%", minutes="1 minute"),
    ]
    assert run(["settings"])[1].splitlines()[-2:] == [
        "A new alert keeps alerting.",
        again.format(margin="3.5%", minutes="1 minute"),
    ]

    # What is not named stays as it was.
    code, out, err = run(["settings", "alert-defaults", "spend"])
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "A new alert now fires once.",
        again.format(margin="3.5%", minutes="1 minute"),
    ]
    code, out, err = run(["settings", "alert-defaults", "keep", "--cooldown", "10080"])
    assert out.splitlines() == [
        "A new alert now keeps alerting.",
        again.format(margin="3.5%", minutes="10,080 minutes"),
    ]
    code, out, err = run(["settings", "alert-defaults", "keep", "--margin", "0", "--cooldown", "0"])
    assert out.splitlines()[1] == again.format(margin="0%", minutes="0 minutes")
    assert run(["settings", "alert-defaults", "keep", "--margin", "50"])[0] == 0
    kept = run(["settings"])[1]
    assert again.format(margin="50%", minutes="0 minutes") in kept

    # What is out of range is refused as any wrong argument is, and nothing changes.
    for wrong, said in (
        (["--margin", "51"], "51 is not a margin"),
        (["--margin", "50.01"], "50.01 is not a margin"),
        (["--margin", "-1"], ""),
        (["--margin", "2.125"], "2.125 is not a margin"),
        (["--margin", "two"], "two is not a margin"),
        (["--cooldown", "10081"], "10081 is not a number of minutes"),
        (["--cooldown", "-1"], ""),
        (["--cooldown", "1.5"], "1.5 is not a number of minutes"),
    ):
        code, out, err = run(["settings", "alert-defaults", "keep", *wrong])
        assert code == 2 and out == "" and said in err, wrong
    assert run(["settings", "alert-defaults", "snooze"])[0] == 2
    assert run(["settings", "alert-defaults"])[0] == 2
    assert run(["settings"])[1] == kept


def test_settings_commands_for_theme_colours_and_time_zone(run: CliRunner) -> None:
    code, out, err = run(["settings"])
    assert code == 0 and err == ""
    assert out.splitlines() == [
        "Holdings and gains are shown in USD.",
        "Dividends are not counted in gains.",
        "The theme is light.",
        "A rise is shown in green and a fall in red.",
        "Times are shown in the time zone UTC.",
        "The line for shares you sold is shown.",
        "No exchange is hidden.",
        "A new alert fires once.",
        "An alert that keeps alerting is armed again once the price has moved back by 2%, "
        "and fires no sooner than 60 minutes after it last fired.",
    ]

    code, out, err = run(["settings", "theme", "dark"])
    assert (code, out, err) == (0, "The theme is now dark.\n", "")
    code, out, err = run(["settings", "colours", "red-up"])
    assert (code, out, err) == (0, "A rise is now shown in red and a fall in green.\n", "")
    code, out, err = run(["settings", "time-zone", "Europe/Lisbon"])
    assert (code, out, err) == (0, "Times are now shown in the time zone Europe/Lisbon.\n", "")
    assert run(["settings"])[1].splitlines()[2:5] == [
        "The theme is dark.",
        "A rise is shown in red and a fall in green.",
        "Times are shown in the time zone Europe/Lisbon.",
    ]

    code, out, err = run(["settings", "theme", "system"])
    assert (code, out, err) == (0, "The theme now follows your device.\n", "")
    assert "The theme follows your device." in run(["settings"])[1]
    assert run(["settings", "theme", "light"])[1] == "The theme is now light.\n"
    code, out, err = run(["settings", "colours", "green-up"])
    assert (code, out, err) == (0, "A rise is now shown in green and a fall in red.\n", "")
    assert "A rise is shown in green and a fall in red." in run(["settings"])[1]

    # What is not a choice is refused as any wrong argument is, and nothing changes.
    assert run(["settings", "theme", "sepia"])[0] == 2
    assert run(["settings", "colours", "blue-up"])[0] == 2
    code, out, err = run(["settings", "time-zone", "Mars/Olympus_Mons"])
    assert code == 2 and out == ""
    assert "Mars/Olympus_Mons is not a time zone stocker knows" in err
    assert "Europe/London" in err
    shown = run(["settings"])[1]
    assert "The theme is light." in shown and "the time zone Europe/Lisbon." in shown


def test_settings_commands_for_the_sold_line_and_hidden_exchanges(run: CliRunner) -> None:
    code, out, err = run(["settings", "sold-line", "off"])
    assert (code, out, err) == (0, "The line for shares you sold is now hidden.\n", "")
    assert "The line for shares you sold is hidden." in run(["settings"])[1]
    code, out, err = run(["settings", "sold-line", "on"])
    assert (code, out, err) == (0, "The line for shares you sold is now shown.\n", "")
    assert "The line for shares you sold is shown." in run(["settings"])[1]
    assert run(["settings", "sold-line", "maybe"])[0] == 2

    # An exchange is named by its MIC, in any capitals.
    code, out, err = run(["settings", "exchanges", "hide", "xlon"])
    assert (code, out, err) == (0, "XLON is now hidden.\n", "")
    assert run(["settings", "exchanges", "hide", "XETR"])[0] == 0
    assert "Hidden exchanges: XETR, XLON." in run(["settings"])[1]
    # Hiding what is hidden, and showing what is shown, change nothing and say so.
    code, out, err = run(["settings", "exchanges", "hide", "XLON"])
    assert (code, out, err) == (0, "XLON is hidden already.\n", "")
    code, out, err = run(["settings", "exchanges", "show", "XLON"])
    assert (code, out, err) == (0, "XLON is now shown.\n", "")
    code, out, err = run(["settings", "exchanges", "show", "XLON"])
    assert (code, out, err) == (0, "XLON is not hidden.\n", "")
    assert "Hidden exchanges: XETR." in run(["settings"])[1]
    assert run(["settings", "exchanges", "show", "XETR"])[0] == 0
    assert "No exchange is hidden." in run(["settings"])[1]

    code, out, err = run(["settings", "exchanges", "hide", "XQQQ"])
    assert code == 1 and out == "" and "doesn't know the exchange XQQQ" in err
    assert "No exchange is hidden." in run(["settings"])[1]
    assert run(["settings", "exchanges", "conceal", "XLON"])[0] == 2
    assert run(["settings", "exchanges", "hide"])[0] == 2


# --- split -------------------------------------------------------------------------------

# A made-up split of DEMO.A that no provider reports, after the buy of ``BUY``.
SPLIT_DAY = "2025-08-04"


def changed(count: int) -> str:
    """The line that says how many alert targets a change to the splits changed."""
    return (
        f"Alert targets changed: {count}. Each is worked out from the target as it was "
        "typed and the splits that now apply."
    )


def held(run: CliRunner) -> str:
    """The line of ``holdings`` that says how many are held."""
    code, out, _ = run(["holdings", "--in", "EUR"])
    assert code == 0
    return line_with(out, "Held:")


def split_rows(tmp_path: Path) -> list[tuple[date, int | None, int | None, str, str]]:
    with database(tmp_path) as session:
        return [
            (row.ex_date, row.ratio_from, row.ratio_to, row.source, row.status)
            for row in session.scalars(
                select(CorporateAction)
                .where(CorporateAction.type == "split")
                .order_by(CorporateAction.ex_date)
            )
        ]


def add_alert(tmp_path: Path, threshold: str, created: datetime) -> None:
    with database(tmp_path) as session:
        ensure_local_user(session)
        (stored,) = session.scalars(select(Instrument))
        session.add(
            Alert(
                user_id=1,
                instrument_id=stored.id,
                direction="rises_to",
                threshold=Decimal(threshold),
                original_threshold=Decimal(threshold),
                created_at=created,
            )
        )


def targets(tmp_path: Path) -> list[tuple[str, str]]:
    with database(tmp_path) as session:
        return [
            (str(alert.threshold), str(alert.original_threshold))
            for alert in session.scalars(select(Alert).order_by(Alert.id))
        ]


def test_split_add_says_what_it_did_and_the_holding_follows(
    broker: CliRunner, tmp_path: Path
) -> None:
    broker(BUY)
    add_alert(tmp_path, "90", datetime(2025, 7, 15, 12, 0, tzinfo=UTC))
    assert "10" in held(broker)

    code, out, err = broker(["split", "add", "FAKE:DEMO.A", SPLIT_DAY, "3-for-1"])

    assert code == 0 and err == ""
    first, second = out.splitlines()
    assert "FAKE:DEMO.A" in first and "3 for 1" in first and "4 Aug 2025" in first
    assert second == changed(1)
    assert "30" in held(broker)
    assert split_rows(tmp_path)[-1] == (date(2025, 8, 4), 1, 3, "manual", "manual")
    # The target follows the split, and what was typed is kept.
    assert targets(tmp_path) == [("30", "90")]

    # A consolidation is written the same way round: new for old.
    code, out, err = broker(["split", "add", "FAKE:DEMO.A", "2025-10-06", "1-for-10"])
    assert code == 0 and "1 for 10" in out
    assert "3" in held(broker) and "30" not in held(broker)
    assert targets(tmp_path) == [("300", "90")]


def test_the_first_trade_in_a_stock_fetches_its_splits_before_it_is_checked(
    broker: CliRunner, tmp_path: Path
) -> None:
    # DEMO.A gave 2 for 1 on 2 June 2025: ten bought before it are twenty after it.
    buy = ["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", "2025-05-01", "10", "50"]
    code, out, err = broker(buy)
    assert code == 0 and err == ""
    assert len(out.splitlines()) == 1 and "now 20 at €25.00 each, after splits" in out
    assert split_rows(tmp_path) == [(date(2025, 6, 2), 1, 2, "fake", "applied")]

    sell = ["trade", "add", "Broker A", "FAKE:DEMO.A", "sell", "2025-07-01", "20", "30"]
    code, out, err = broker(sell)
    assert code == 0 and err == "" and count(tmp_path, Transaction) == 2
    # Nothing is stored twice by the second sync.
    assert len(split_rows(tmp_path)) == 1


def test_crypto_is_traded_without_asking_for_splits(broker: CliRunner) -> None:
    built: list[DataLayer] = []
    broker.on_build.append(built.append)

    def asked() -> set[str]:
        (data,) = built
        built.clear()
        assert data.fake is not None
        return {method for method, _args in data.fake.calls}

    code, _, err = broker(
        ["trade", "add", "Broker A", "CRYPTO:DEMO-USD", "buy", AFTER_THE_SPLIT, "0.5", "20000"]
    )
    assert code == 0 and err == ""
    coin = asked()
    assert "describe" in coin and not {"get_splits", "get_dividends"} & coin
    # A share is asked for both.
    assert broker(BUY)[0] == 0
    assert {"get_splits", "get_dividends"} <= asked()


def test_a_trade_is_stored_even_when_the_splits_cannot_be_fetched(
    broker: CliRunner, tmp_path: Path
) -> None:
    note = (
        "The splits and dividends of FAKE:DEMO.A could not be fetched just now. "
        "They will be at the next sync."
    )

    async def down(symbol: str, since: date | None = None) -> list[object]:
        raise ProviderUnavailable(SECRET)

    def no_splits(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.get_splits = down  # type: ignore[method-assign,assignment]

    broker.on_build.append(no_splits)
    buy = ["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", "2025-05-01", "10", "50"]
    code, out, err = broker(buy)
    assert code == 0 and err == ""
    added, said = out.splitlines()
    assert added.startswith("Added:") and "after splits" not in added and said == note
    assert count(tmp_path, Transaction) == 1 and split_rows(tmp_path) == []

    # Checked against the splits that are known: none. The refusal says they are missing.
    sell = ["trade", "add", "Broker A", "FAKE:DEMO.A", "sell", "2025-07-01", "20", "30"]
    code, out, err = broker(sell)
    assert code == 1 and out == ""
    assert "sells more than there is" in err and note in err and SECRET not in err

    # The same when nothing at all can be asked: the instrument is stored by now.
    fail_everything(broker, ProviderUnavailable(SECRET))
    code, out, err = broker([*BUY])
    assert code == 0 and err == "" and note in out and SECRET not in out
    assert count(tmp_path, Transaction) == 2

    # Once they can be fetched, the sell is covered.
    broker.on_build.clear()
    code, out, err = broker(sell)
    assert code == 0 and err == "" and note not in out


def test_split_ignore_takes_the_split_out_of_alert_targets_and_says_how_many(
    broker: CliRunner, tmp_path: Path
) -> None:
    broker(BUY)
    add_alert(tmp_path, "90", datetime(2025, 7, 15, 12, 0, tzinfo=UTC))
    broker(["split", "add", "FAKE:DEMO.A", SPLIT_DAY, "3-for-1"])

    code, out, err = broker(["split", "ignore", "FAKE:DEMO.A", SPLIT_DAY])

    assert code == 0 and err == ""
    first, second = out.splitlines()
    assert "FAKE:DEMO.A" in first and "4 Aug 2025" in first and "ignored" in first
    assert second == changed(1)
    assert "10" in held(broker)
    assert split_rows(tmp_path)[-1][4] == "ignored"
    # The alert is back at the target as typed, as the holding is back at ten.
    assert targets(tmp_path) == [("90", "90")]

    code, out, err = broker(["split", "restore", "FAKE:DEMO.A", SPLIT_DAY])
    assert code == 0 and err == "" and "applies again" in out and changed(1) in out
    assert "30" in held(broker)
    assert targets(tmp_path) == [("30", "90")]


def test_split_correct_changes_the_ratio_and_the_alert_targets_with_it(
    broker: CliRunner, tmp_path: Path
) -> None:
    broker(BUY)
    add_alert(tmp_path, "90", datetime(2025, 7, 15, 12, 0, tzinfo=UTC))
    broker(["split", "add", "FAKE:DEMO.A", SPLIT_DAY, "3-for-1"])
    code, out, err = broker(["split", "correct", "FAKE:DEMO.A", SPLIT_DAY, "4-for-1"])
    assert code == 0 and err == ""
    first, second = out.splitlines()
    assert "4 for 1" in first and second == changed(1)
    assert "40" in held(broker)
    assert targets(tmp_path) == [("22.5", "90")]

    # The provider's own split can be corrected too, and is the user's from then on.
    code, out, err = broker(["split", "correct", "FAKE:DEMO.A", "2025-06-02", "3-for-2"])
    # The alert was typed after that split: its target does not change.
    assert code == 0 and changed(0) in out
    assert split_rows(tmp_path)[0] == (date(2025, 6, 2), 2, 3, "fake", "manual")
    broker(["split", "sync", "FAKE:DEMO.A"])
    assert split_rows(tmp_path)[0] == (date(2025, 6, 2), 2, 3, "fake", "manual")


def test_split_sync_says_what_it_found(run: CliRunner, tmp_path: Path) -> None:
    run(["portfolio", "add", "Broker A"])

    def no_splits_yet(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.set_splits("DEMO.A", [])

    run.on_build.append(no_splits_yet)
    run(BUY)
    add_alert(tmp_path, "90", datetime(2025, 5, 15, 12, 0, tzinfo=UTC))
    run.on_build.clear()

    code, out, err = run(["split", "sync", "FAKE:DEMO.A"])
    assert code == 0 and err == ""
    assert "FAKE:DEMO.A" in out and "New splits: 1" in out and "Alert targets changed: 1" in out
    assert "price history" in out
    assert targets(tmp_path) == [("45", "90")]

    code, out, err = run(["split", "sync", "FAKE:DEMO.A"])
    assert code == 0 and "New splits: 0" in out and "Alert targets changed: 0" in out
    assert "price history" not in out
    assert targets(tmp_path) == [("45", "90")]

    fail_everything(run, RateLimited(SECRET))
    code, out, err = run(["split", "sync", "FAKE:DEMO.A"])
    assert code == 1 and out == "" and "FAKE:DEMO.A" in err and SECRET not in err


def test_a_split_that_cannot_be_is_refused_in_a_sentence(broker: CliRunner, tmp_path: Path) -> None:
    # Nothing was ever traded in it: it is not stored, and is not stored for this.
    code, out, err = broker(["split", "add", "FAKE:DEMO.A", SPLIT_DAY, "3-for-1"])
    assert code == 1 and out == "" and "FAKE:DEMO.A is not stored" in err
    assert count(tmp_path, Instrument) == 0

    broker(BUY)
    assert broker(["split", "add", "FAKE:DEMO.A", SPLIT_DAY, "3-for-1"])[0] == 0
    for command, words in (
        (
            ["split", "add", "FAKE:DEMO.A", SPLIT_DAY, "2-for-1"],
            "A split of FAKE:DEMO.A is already stored on 4 Aug 2025. Change its ratio "
            "with `stocker split correct`.",
        ),
        (
            ["split", "add", "FAKE:DEMO.A", "2025-08-06", "6-for-2"],
            "A 3-for-1 split of FAKE:DEMO.A is already stored on 4 Aug 2025, within 7 "
            "days of this one, and a split counted twice is applied twice. If the stored "
            "one is wrong, change its ratio with `stocker split correct` or leave it out "
            "with `stocker split ignore`.",
        ),
        (["split", "add", "FAKE:DEMO.A", "2025-08-05", "1-for-1"], "have to differ"),
        (["split", "add", "FAKE:DEMO.A", "2025-08-05", "10001-for-1"], "from 1 to 10,000"),
        (["split", "add", "FAKE:DEMO.A", recent(-3), "2-for-1"], "future"),
        (
            ["split", "ignore", "FAKE:DEMO.A", "2025-08-05"],
            "No split of FAKE:DEMO.A is stored on 5 Aug 2025. `stocker split add` adds one.",
        ),
        (["split", "restore", "FAKE:DEMO.A", SPLIT_DAY], "not ignored"),
    ):
        code, out, err = broker(command)
        assert code == 1 and out == "" and words in err, command
        assert len(err.splitlines()) == 1
    assert len(split_rows(tmp_path)) == 2


# What `split restore` and `split correct` say of a twin, and how to say they are two.
TWIN = (
    "A 3-for-1 split of FAKE:DEMO.A already applies on 5 Aug 2025, within 7 days of this "
    "one. Two splits of one ratio that close together are usually one split under two "
    "dates, and it would be applied twice. If they really are two splits, say so and it "
    "will apply as well. Add `--two-splits` to the command to say so."
)


def an_ignored_twin(broker: CliRunner) -> None:
    """A 3-for-1 on SPLIT_DAY that is ignored, and one the day after that applies."""
    broker(BUY)
    assert broker(["split", "add", "FAKE:DEMO.A", SPLIT_DAY, "3-for-1"])[0] == 0
    assert broker(["split", "ignore", "FAKE:DEMO.A", SPLIT_DAY])[0] == 0
    assert broker(["split", "add", "FAKE:DEMO.A", "2025-08-05", "3-for-1"])[0] == 0
    assert "30" in held(broker)


def test_split_restore_beside_a_twin_is_refused_and_names_the_flag(
    broker: CliRunner, tmp_path: Path
) -> None:
    an_ignored_twin(broker)
    before = split_rows(tmp_path)

    code, out, err = broker(["split", "restore", "FAKE:DEMO.A", SPLIT_DAY])

    assert code == 1 and out == ""
    assert err.splitlines() == [TWIN]
    assert split_rows(tmp_path) == before and "30" in held(broker)


def test_split_restore_with_two_splits_goes_through(broker: CliRunner, tmp_path: Path) -> None:
    an_ignored_twin(broker)

    code, out, err = broker(["split", "restore", "FAKE:DEMO.A", SPLIT_DAY, "--two-splits"])

    assert code == 0 and err == "" and "applies again" in out
    assert [row[4] for row in split_rows(tmp_path)[-2:]] == ["manual", "manual"]
    assert "90" in held(broker)


def test_split_correct_beside_a_twin_is_refused_until_told_they_are_two(
    broker: CliRunner, tmp_path: Path
) -> None:
    broker(BUY)
    broker(["split", "add", "FAKE:DEMO.A", SPLIT_DAY, "2-for-1"])
    broker(["split", "add", "FAKE:DEMO.A", "2025-08-05", "3-for-1"])
    assert "60" in held(broker)

    code, out, err = broker(["split", "correct", "FAKE:DEMO.A", SPLIT_DAY, "3-for-1"])
    assert code == 1 and out == ""
    assert err.splitlines() == [TWIN]
    assert "60" in held(broker)

    code, out, err = broker(
        ["split", "correct", "FAKE:DEMO.A", SPLIT_DAY, "3-for-1", "--two-splits"]
    )
    assert code == 0 and err == "" and "3 for 1" in out
    assert "90" in held(broker)


@pytest.mark.parametrize("written", ["3:1", "3", "3-for-", "three-for-one", "3 for 1", "3-FOR-1x"])
def test_a_ratio_written_wrongly_is_refused_with_how_to_write_it(
    broker: CliRunner, tmp_path: Path, written: str
) -> None:
    broker(BUY)
    code, out, err = broker(["split", "add", "FAKE:DEMO.A", SPLIT_DAY, written])
    assert code == 2 and out == "" and "3-for-1" in err and "1-for-10" in err
    assert len(split_rows(tmp_path)) == 1


def test_a_ratio_in_other_digits_is_not_read_as_a_number(broker: CliRunner) -> None:
    broker(BUY)
    written = f"{TEN_IN_OTHER_DIGITS}-for-1"
    code, _, err = broker(["split", "add", "FAKE:DEMO.A", SPLIT_DAY, written])
    assert code == 2 and "3-for-1" in err


def test_every_split_sentence_is_extractable() -> None:
    found = {
        message
        for _file, _line, message, _comments, _context in extract_from_dir(
            str(ROOT / "src"), method_map=[("stocker/**.py", "python")]
        )
    }
    assert (
        "Alert targets changed: {count}. Each is worked out from the target as it was "
        "typed and the splits that now apply." in found
    )
    assert (
        "The splits and dividends of {id} could not be fetched just now. "
        "They will be at the next sync." in found
    )


# --- sync --------------------------------------------------------------------------------


def test_sync_prints_both_results(run: CliRunner, tmp_path: Path) -> None:
    run(["portfolio", "add", "Broker A"])

    def no_splits_yet(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.set_splits("DEMO.A", [])

    run.on_build.append(no_splits_yet)
    run(BUY)
    add_alert(tmp_path, "90", datetime(2025, 5, 15, 12, 0, tzinfo=UTC))
    run.on_build.clear()
    # A coin: it has no splits to ask about, and its history is filled all the same.
    run(["watchlist", "add", "To watch"])
    assert run(["watchlist", "put", "To watch", "CRYPTO:DEMO-USD"])[0] == 0

    code, out, err = run(["sync"])
    assert code == 0 and err == ""
    actions, history = out.splitlines()
    assert actions == (
        "Splits and dividends  Instruments asked about: 1  New splits: 1  New dividends: 0  "
        "Alert targets changed: 1  Dividend entries changed: 0  Skipped: 0  "
        "Could not be fetched: 0"
    )
    assert history == (
        "Price history  Instruments up to date: 2  Skipped: 0  Could not be fetched: 0"
    )
    assert targets(tmp_path) == [("45", "90")]

    code, out, err = run(["sync"])
    assert code == 0 and err == ""
    assert "New splits: 0" in out and "Dividend entries changed: 0" in out
    assert "Instruments up to date: 2" in out

    fail_everything(run, RateLimited(SECRET))
    code, out, err = run(["sync"])
    assert code == 1 and SECRET not in err + out
    actions, history = out.splitlines()
    assert actions.endswith("Could not be fetched: 1")
    assert history.endswith("Instruments up to date: 0  Skipped: 0  Could not be fetched: 2")
    assert "next sync" in err


def test_sync_skips_a_stock_no_provider_has_splits_or_dividends_for(
    broker: CliRunner,
) -> None:
    broker(BUY)

    def no_actions(data: DataLayer) -> None:
        async def unknown(symbol: str, since: date | None = None) -> list[object]:
            raise SymbolNotSupported(symbol)

        assert data.fake is not None
        data.fake.get_splits = unknown  # type: ignore[method-assign,assignment]
        data.fake.get_dividends = unknown  # type: ignore[method-assign,assignment]

    broker.on_build.append(no_actions)
    code, out, err = broker(["sync"])

    # Nothing to try again later, so nothing failed.
    assert code == 0 and "next sync" not in err
    actions, history = out.splitlines()
    assert "Instruments asked about: 1" in actions
    assert actions.endswith("Skipped: 1  Could not be fetched: 0")
    assert history.endswith("Instruments up to date: 1  Skipped: 0  Could not be fetched: 0")


def test_a_sync_by_hand_always_runs_and_is_what_the_next_start_waits_from(
    broker: CliRunner, tmp_path: Path
) -> None:
    broker(BUY)

    def runs() -> DailyRuns:
        engine = make_engine(Settings(data_dir=tmp_path / "data"))
        try:
            return daily_runs(make_session_factory(engine))
        finally:
            engine.dispose()

    assert runs() == DailyRuns(started=None, completed=None)
    before = datetime.now(UTC)
    assert broker(["sync"])[0] == 0
    first = runs()
    assert first.started is not None and first.completed is not None
    assert before <= first.started <= first.completed

    # Run again at once, it runs again: only the scheduler waits.
    code, out, _ = broker(["sync"])
    assert code == 0 and "Instruments asked about: 1" in out
    second = runs()
    assert second.completed is not None and second.completed > first.completed

    # An app that starts now waits a whole interval from the sync by hand.
    now = datetime.now(UTC)
    assert first_daily_run(now, second, timedelta(hours=24)) == second.completed + timedelta(
        hours=24
    )
    # And when everything failed, the run still ran to its end.
    fail_everything(broker, RateLimited(SECRET))
    assert broker(["sync"])[0] == 1
    third = runs()
    assert third.completed is not None and third.completed > second.completed


def test_sync_with_nothing_followed_says_so_in_numbers(run: CliRunner) -> None:
    code, out, err = run(["sync"])
    assert code == 0 and err == ""
    assert "Instruments asked about: 0" in out and "Instruments up to date: 0" in out


def test_sync_explains_itself(run: CliRunner) -> None:
    code, out, err = run(["sync", "--help"])
    assert code == 0 and err == ""
    assert "splits" in out and "dividends" in out and "price history" in out


# --- dividend ----------------------------------------------------------------------------

# DEMO.A's made-up dividend: half a euro a share on 15 September 2025, after ``BUY``.
DIVIDEND_DAY = date(2025, 9, 15)


def dividend_rows(tmp_path: Path) -> list[tuple[date, Decimal, Decimal, str, str]]:
    with database(tmp_path) as session:
        return [
            (row.ex_date, row.shares_held, row.received_total, row.status, row.source)
            for row in session.scalars(select(DividendEntry).order_by(DividendEntry.id))
        ]


def test_adding_a_trade_creates_its_dividend_estimates(broker: CliRunner, tmp_path: Path) -> None:
    code, out, err = broker(BUY)
    # Nothing more is said for it: one line, as before.
    assert code == 0 and err == "" and len(out.splitlines()) == 1
    assert dividend_rows(tmp_path) == [
        (DIVIDEND_DAY, Decimal("10"), Decimal("5.00"), "estimated", "auto")
    ]
    # Four are sold before the ex-date: the estimate follows.
    sell = ["trade", "add", "Broker A", "FAKE:DEMO.A", "sell", "2025-08-01", "4", "55"]
    assert broker(sell)[0] == 0
    assert dividend_rows(tmp_path) == [
        (DIVIDEND_DAY, Decimal("6"), Decimal("3.00"), "estimated", "auto")
    ]
    code, out, err = broker(["dividend", "list"])
    assert code == 0 and err == ""
    (line,) = out.splitlines()
    assert "Broker A" in line and "FAKE:DEMO.A" in line and "15 Sept 2025" in line
    assert "6 at €0.50 each" in line and "received €3.00" in line and "estimated" in line
    assert "check this amount" not in line and "tax withheld" not in line

    # And it follows a trade that is deleted, to nothing when none is left.
    assert broker(["trade", "delete", "2"])[0] == 0
    assert dividend_rows(tmp_path)[0][1:3] == (Decimal("10"), Decimal("5.00"))
    assert broker(["trade", "delete", "1"])[0] == 0
    assert dividend_rows(tmp_path) == []
    code, out, err = broker(["dividend"])
    assert code == 0 and err == "" and "no dividend entries" in out


def test_trade_add_brings_every_portfolios_estimates_in_line_after_a_sync(
    broker: CliRunner, tmp_path: Path
) -> None:
    paying: list[Dividend] = []

    def dividends(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.set_dividends("DEMO.A", paying)

    broker.on_build.append(dividends)
    assert broker(["portfolio", "add", "Broker B"])[0] == 0
    assert broker(BUY)[0] == 0
    assert broker(["trade", "add", "Broker B", *BUY[3:]])[0] == 0
    assert dividend_rows(tmp_path) == []

    # A dividend is published. The next trade, in one portfolio, fetches it: the other
    # portfolio held the stock on the ex-date too, and its estimate is not left waiting.
    paying.append(
        Dividend(ex_date=DIVIDEND_DAY, amount=Decimal("0.50"), currency="EUR", source="fake")
    )
    more = ["trade", "add", "Broker B", "FAKE:DEMO.A", "buy", "2025-07-02", "5", "50"]
    assert broker(more)[0] == 0
    assert dividend_rows(tmp_path) == [
        (DIVIDEND_DAY, Decimal("10"), Decimal("5.00"), "estimated", "auto"),
        (DIVIDEND_DAY, Decimal("15"), Decimal("7.50"), "estimated", "auto"),
    ]
    with database(tmp_path) as session:
        names = {row.id: row.name for row in session.scalars(select(Portfolio))}
        owners = [
            names[row.portfolio_id]
            for row in session.scalars(select(DividendEntry).order_by(DividendEntry.id))
        ]
    assert owners == ["Broker A", "Broker B"]


def test_a_trade_after_the_ex_date_gets_no_estimate_and_nor_does_a_coin(
    broker: CliRunner, tmp_path: Path
) -> None:
    late = ["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", "2025-09-15", "10", "50"]
    assert broker(late)[0] == 0
    coin = ["trade", "add", "Broker A", "CRYPTO:DEMO-USD", "buy", AFTER_THE_SPLIT, "0.5", "20000"]
    assert broker(coin)[0] == 0
    assert dividend_rows(tmp_path) == []


def test_dividend_list_marks_estimates_and_amounts_to_check(
    broker: CliRunner, tmp_path: Path
) -> None:
    assert broker(BUY)[0] == 0

    def flag(check: str) -> None:
        with database(tmp_path) as session:
            session.scalars(select(DividendEntry)).one().unit_check = check

    flag("too_large")
    code, out, err = broker(["dividend", "list", "Broker A"])
    assert code == 0 and err == "" and "estimated" in out
    assert "check this amount: it is unusually large for the share price" in out
    flag("too_small")
    assert (
        "check this amount: it is unusually small for the share price"
        in (broker(["dividend", "list"])[1])
    )
    # It is not in what was received until somebody has looked, and holdings says so.
    code, out, err = broker(["holdings", "--in", "EUR"])
    assert code == 0 and "Dividends received" not in out
    (left,) = [line for line in out.splitlines() if "Dividend entries left out" in line]
    assert "amount needs checking: 1." in left and "stocker dividend list" in left

    code, out, err = broker(
        ["dividend", "confirm", "1", "4.25", "--tax", "0.75", "--paid", "2025-09-29"]
    )
    assert code == 0 and err == "" and out.startswith("Confirmed:")
    code, out, _ = broker(["dividend", "list"])
    assert "received €4.25" in out and "tax withheld €0.75" in out and "paid 29 Sept 2025" in out
    assert "confirmed" in out and "check this amount" not in out and "estimated" not in out
    code, out, _ = broker(["holdings", "--in", "EUR"])
    assert "Dividends received: €4.25" in out and "left out" not in out
    assert "not confirmed" not in out

    code, out, err = broker(["dividend", "ignore", "1"])
    assert code == 0 and err == "" and "ignored" in out
    assert "ignored" in broker(["dividend", "list"])[1]
    assert "Dividends received" not in broker(["holdings", "--in", "EUR"])[1]
    code, out, err = broker(["dividend", "ignore", "1"])
    assert code == 1 and out == "" and "already ignored" in err
    # Restored, it is an estimate again, worked out afresh from the trades.
    code, out, err = broker(["dividend", "restore", "1"])
    assert code == 0 and err == "" and "counts again" in out
    assert dividend_rows(tmp_path) == [
        (DIVIDEND_DAY, Decimal("10"), Decimal("5.00"), "estimated", "auto")
    ]
    code, out, _ = broker(["holdings", "--in", "EUR"])
    assert "Dividends received: €5.00" in out and "estimates you have not confirmed: 1" in out

    # What cannot be right is refused in a sentence, and changes nothing.
    for wrong, why in (
        (["dividend", "confirm", "9", "5"], "Dividend 9 is not there."),
        (["dividend", "confirm", "1", "5", "--paid", "2025-09-01"], "before its ex-date"),
        (["dividend", "restore", "1"], "not ignored"),
        (["dividend", "delete", "1"], "stocker dividend ignore"),
        (["dividend", "list", "Broker Z"], "no portfolio called Broker Z"),
    ):
        code, out, err = broker(wrong)
        assert (code, out) == (1, "") and why in err, wrong
    assert broker(["dividend", "confirm", "1", "-5"])[0] == 2
    assert broker(["dividend", "confirm", "1", "5", "--currency", "GBX"])[0] == 2
    assert dividend_rows(tmp_path)[0][2:4] == (Decimal("5.00"), "estimated")


def test_a_currency_in_a_smaller_unit_is_refused_on_the_command_line(
    broker: CliRunner, tmp_path: Path
) -> None:
    assert broker(BUY)[0] == 0
    before = dividend_rows(tmp_path)
    # 2193 pence typed as pence: read as pounds it would be a hundred times too much.
    code, out, err = broker(["dividend", "confirm", "1", "2193", "--currency", "GBp"])
    assert code == 2 and out == ""
    assert "GBp is a smaller unit of GBP, 100 to one." in err and "in GBP" in err
    assert dividend_rows(tmp_path) == before
    with database(tmp_path) as session:
        assert session.scalars(select(DividendEntry)).one().received_currency == "EUR"

    add = ["dividend", "add", "Broker A", "FAKE:DEMO.A", "2025-12-01", "25", "10", "180"]
    for wrong, unit, major in (
        (["holdings", "--in", "GBp"], "GBp", "GBP"),
        (["holdings", "--in", "gbx"], "gbx", "GBP"),
        (["settings", "display-currency", "ZAc"], "ZAc", "ZAR"),
        ([*add, "--currency", "GBp"], "GBp", "GBP"),
        ([*add, "--received-currency", "ILA"], "ILA", "ILS"),
    ):
        code, out, err = broker(wrong)
        assert code == 2 and out == "", wrong
        assert f"{unit} is a smaller unit of {major}" in err, wrong
    assert dividend_rows(tmp_path) == before
    assert "USD" in broker(["settings"])[1]
    # The major unit is still taken in any capitals.
    assert broker(["holdings", "--in", "gbp"])[0] == 0


def test_a_dividend_is_added_by_hand_and_deleted(broker: CliRunner, tmp_path: Path) -> None:
    assert broker(BUY)[0] == 0
    add = ["dividend", "add", "Broker A", "FAKE:DEMO.A", "2025-12-01", "0.25", "10", "1.80"]
    code, out, err = broker(
        [*add, "--received-currency", "GBP", "--tax", "0.40", "--paid", "2025-12-15"]
    )
    assert code == 0 and err == "" and out.startswith("Added:")
    assert "10 at €0.25 each" in out and "received £1.80" in out and "tax withheld €0.40" in out
    assert "confirmed, added by hand" in out and "paid 15 Dec 2025" in out
    assert dividend_rows(tmp_path)[1] == (
        date(2025, 12, 1),
        Decimal("10"),
        Decimal("1.80"),
        "confirmed",
        "manual",
    )
    # A trade that comes later leaves it as it was typed.
    more = ["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", "2025-11-03", "10", "50"]
    assert broker(more)[0] == 0
    assert dividend_rows(tmp_path)[1][1] == Decimal("10")

    for wrong, why in (
        (add, "already a dividend entry for that day, number 2"),
        (["dividend", "add", "Broker Z", *add[3:]], "no portfolio called Broker Z"),
        (["dividend", "add", "Broker A", "FAKE:DEMO.B", *add[4:]], "FAKE:DEMO.B is not stored"),
    ):
        code, out, err = broker(wrong)
        assert (code, out) == (1, "") and why in err, wrong
    code, out, err = broker(
        [
            "dividend",
            "add",
            "Broker A",
            "FAKE:DEMO.A",
            "2025-12-08",
            "1",
            "1",
            "1",
            "--currency",
            "usd",
        ]
    )
    assert code == 0 and "US$1.00 each" in out and "received US$1.00" in out
    code, out, err = broker(["dividend", "delete", "2"])
    assert code == 0 and err == "" and "Dividend 2 is deleted." in out
    assert [row[4] for row in dividend_rows(tmp_path)] == ["auto", "manual"]


def test_holdings_shows_dividends_received_as_its_own_line(broker: CliRunner) -> None:
    # Ten at 50 euros, now 100: a gain of 500, and 5 euros of dividends.
    assert broker(BUY)[0] == 0
    code, out, err = broker(["holdings", "--in", "EUR"])
    assert code == 0 and err == ""
    received = [line.strip() for line in out.splitlines() if "Dividends received" in line]
    # The holding's, then the total's.
    assert received == [
        "Dividends received: €5.00",
        "Dividends received: €5.00  estimates you have not confirmed: 1",
    ]
    gains = [line for line in out.splitlines() if line.strip().startswith("Since you bought:")]
    assert len(gains) == 2 and all("€500.00" in line and "100%" in line for line in gains)
    assert "from dividends" not in out and "left out" not in out

    # Counted, they are a part of the gain, and what is printed adds up.
    assert broker(["settings", "count-dividends", "on"])[0] == 0
    code, out, err = broker(["holdings", "--in", "EUR"])
    assert code == 0 and err == ""
    gains = [line for line in out.splitlines() if line.strip().startswith("Since you bought:")]
    assert len(gains) == 2
    for gain in gains:
        assert "Since you bought: €505.00 (101%)" in gain
        assert "from the share price: €500.00" in gain and "from dividends: €5.00" in gain
        assert "from exchange rates" not in gain
    received = [line.strip() for line in out.splitlines() if "Dividends received" in line]
    assert received == [
        "Dividends received: €5.00  counted in the gains above  estimates you have not confirmed: 1"
    ]
    assert "Value: €1,000.00" in out

    # All sold, they are with what the shares fetched instead: 100 and 5.
    sell = ["trade", "add", "Broker A", "FAKE:DEMO.A", "sell", "2025-10-01", "10", "60"]
    assert broker(sell)[0] == 0
    code, out, err = broker(["holdings", "--in", "EUR"])
    sold = [line.strip() for line in out.splitlines() if "From shares you sold" in line]
    assert sold == ["From shares you sold: €105.00  from dividends: €5.00"] * 2
    assert "Since you bought" not in out
    assert broker(["settings", "count-dividends", "off"])[0] == 0
    code, out, err = broker(["holdings", "--in", "EUR"])
    sold = [line.strip() for line in out.splitlines() if "From shares you sold" in line]
    assert sold == ["From shares you sold: €100.00"] * 2
    assert len([line for line in out.splitlines() if "Dividends received: €5.00" in line]) == 2

    # In pounds nobody has the rate of the ex-date: the dividend is left out, and named.
    code, out, err = broker(["holdings", "--in", "GBP"])
    assert code == 0 and "Dividends received" not in out
    (left,) = [line for line in out.splitlines() if "Dividend entries left out" in line]
    assert "no source had an exchange rate into GBP for their day when asked: 1." in left


def test_dividends_are_said_to_be_counted_only_as_far_as_they_are_in_a_gain_printed(
    broker: CliRunner,
) -> None:
    # DEMO.A's 5 euros are in its gain; DEMO.B's 7, with no price for it, are in none.
    assert broker(BUY)[0] == 0
    dividend_b = ["dividend", "add", "Broker A", "FAKE:DEMO.B", "2025-10-20", "0.7", "10", "7"]
    assert (
        broker(["trade", "add", "Broker A", "FAKE:DEMO.B", "buy", "2025-09-01", "10", "2"])[0] == 0
    )
    assert broker([*dividend_b, "--currency", "EUR"])[0] == 0
    assert broker(["settings", "count-dividends", "on"])[0] == 0

    def no_price_for_b(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.fail("DEMO.B", ProviderUnavailable(SECRET))

    broker.on_build.append(no_price_for_b)
    code, out, err = broker(["holdings", "--in", "EUR"])
    assert code == 0 and SECRET not in out + err
    lines = out.splitlines()
    total = next(i for i, line in enumerate(lines) if line.startswith("All portfolios"))
    (received,) = [line.strip() for line in lines[total:] if "Dividends received" in line]
    assert received.startswith("Dividends received: €12.00  €5.00 of it counted in the gains above")
    assert "  counted in the gains above" not in received

    # With DEMO.A's trade gone, no gain is printed at all, so none of them are in one.
    assert broker(["trade", "delete", "1"])[0] == 0
    code, out, err = broker(["holdings", "--in", "EUR"])
    lines = out.splitlines()
    total = next(i for i, line in enumerate(lines) if line.startswith("All portfolios"))
    (received,) = [line.strip() for line in lines[total:] if "Dividends received" in line]
    assert "counted in the gains above" not in received


def test_ids_are_written_as_they_are_listed(broker: CliRunner, tmp_path: Path) -> None:
    assert broker(BUY)[0] == 0
    with database(tmp_path) as session:
        session.scalars(select(Transaction)).one().id = 1234
        session.scalars(select(DividendEntry)).one().id = 1234
    # An id is a name to type back, not a count: no grouping, in a list or in a sentence.
    assert "1234" in broker(["trade", "list"])[1] and "1234" in broker(["dividend", "list"])[1]
    for command, said in (
        (["dividend", "ignore", "1234"], "Dividend 1234 is ignored"),
        (["dividend", "restore", "1234"], "Dividend 1234 counts again."),
        (
            ["dividend", "add", "Broker A", "FAKE:DEMO.A", "2025-12-01", "0.25", "10", "2.50"],
            "Added:",
        ),
        (["dividend", "delete", "1235"], "Dividend 1235 is deleted."),
        (["trade", "delete", "1234"], "Trade 1234 is deleted."),
    ):
        code, out, err = broker(command)
        assert code == 0 and err == "" and said in out, command
        assert "1,23" not in out, command
    # Restored when nothing is left to estimate, it says so by the same name.
    assert broker(BUY)[0] == 0
    with database(tmp_path) as session:
        session.scalars(select(DividendEntry).filter_by(source="auto")).one().id = 1234
        trade = session.scalars(select(Transaction)).one().id
    assert broker(["dividend", "ignore", "1234"])[0] == 0
    assert broker(["trade", "delete", str(trade)])[0] == 0
    code, out, err = broker(["dividend", "restore", "1234"])
    assert code == 0 and "Dividend 1234 was restored, and then removed" in out


def test_nothing_the_dividend_commands_say_calls_a_method_a_tax_method(run: CliRunner) -> None:
    shown = ""
    for command in (
        ["dividend"],
        *(["dividend", action] for action in ("list", "confirm", "ignore", "restore", "add")),
        ["dividend", "delete"],
    ):
        code, out, err = run([*command, "--help"])
        assert code == 0 and err == ""
        shown += out
    assert "full stop" in shown and "ex-date" in shown and "--tax" in shown
    # What a broker withheld is a field of a dividend. No rule and no authority is named.
    for word in ("taxes", "taxable", "HMRC", "IRS", "lot", "lots", "allowance"):
        assert re.search(rf"\b{word}\b", shown, re.IGNORECASE) is None, word


def test_every_dividend_sentence_is_extractable() -> None:
    found = {
        message
        for _file, _line, message, _comments, _context in extract_from_dir(
            str(ROOT / "src"), method_map=[("stocker/**.py", "python")]
        )
    }
    assert "check this amount: it is unusually small for the share price" in found
    assert "check this amount: it is unusually large for the share price" in found
    assert "Dividends received: {amount}" in found
    assert "from dividends: {amount}" in found
    assert "Dividend {id} is not there." in found


def test_a_change_to_the_splits_moves_the_dividend_estimates(
    broker: CliRunner, tmp_path: Path
) -> None:
    paying: list[Dividend] = []

    def dividends(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.set_dividends("DEMO.A", paying)
        # The one close there is: 100 euros on the ex-date.
        at = datetime(DIVIDEND_DAY.year, DIVIDEND_DAY.month, DIVIDEND_DAY.day, tzinfo=UTC)
        price = Decimal("100")
        data.fake.set_history(
            "DEMO.A",
            BarSeries(
                symbol="DEMO.A",
                interval="1d",
                currency="EUR",
                bars=(Bar(ts=at, open=price, high=price, low=price, close=price, volume=1),),
                adjusted_through=datetime.now(UTC).date(),
                source="fake",
            ),
        )

    broker.on_build.append(dividends)
    # Twenty bought, with no dividend known yet.
    buy = ["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", AFTER_THE_SPLIT, "20", "50"]
    assert broker(buy)[0] == 0 and dividend_rows(tmp_path) == []

    # A sync finds one of 0.10 a share, and makes its estimate there and then.
    paying.append(
        Dividend(ex_date=DIVIDEND_DAY, amount=Decimal("0.10"), currency="EUR", source="fake")
    )
    code, out, err = broker(["split", "sync", "FAKE:DEMO.A"])
    assert code == 0 and err == "" and "New dividends: 1" in out
    assert dividend_rows(tmp_path) == [
        (DIVIDEND_DAY, Decimal("20"), Decimal("2.00"), "estimated", "auto")
    ]

    # Five for one before the ex-date: a hundred shares were held on it.
    code, out, err = broker(["split", "add", "FAKE:DEMO.A", SPLIT_DAY, "5-for-1"])
    assert code == 0 and err == "" and len(out.splitlines()) == 2
    assert dividend_rows(tmp_path)[0][1:3] == (Decimal("100"), Decimal("10.00"))
    assert broker(["split", "correct", "FAKE:DEMO.A", SPLIT_DAY, "2-for-1"])[0] == 0
    assert dividend_rows(tmp_path)[0][1:3] == (Decimal("40"), Decimal("4.00"))
    assert broker(["split", "ignore", "FAKE:DEMO.A", SPLIT_DAY])[0] == 0
    assert dividend_rows(tmp_path)[0][1:3] == (Decimal("20"), Decimal("2.00"))
    assert broker(["split", "restore", "FAKE:DEMO.A", SPLIT_DAY])[0] == 0
    assert dividend_rows(tmp_path)[0][1:3] == (Decimal("40"), Decimal("4.00"))

    # Restated at sixty euros a share, beside a close of a hundred: an amount to check,
    # which is pointed at as a trade points at one.
    paying[0] = paying[0].model_copy(update={"amount": Decimal("60")})
    note = "Dividend estimates with an amount to check: 1. `stocker dividend list` shows which."
    code, out, err = broker(["split", "sync", "FAKE:DEMO.A"])
    assert code == 0 and err == "" and note in out.splitlines()
    code, out, err = broker(["split", "ignore", "FAKE:DEMO.A", SPLIT_DAY])
    assert code == 0 and out.splitlines()[-1] == note
    assert "check this amount" in broker(["dividend", "list"])[1]


# --- watchlist ---------------------------------------------------------------------------


@pytest.fixture
def tech(run: CliRunner) -> CliRunner:
    """The runner, with a watchlist called Tech already there."""
    assert run(["watchlist", "add", "Tech"])[0] == 0
    return run


def items_stored(tmp_path: Path) -> list[tuple[str, str | None, int, str]]:
    """Each item as (list, instrument, place, note), in the order of the lists."""
    with database(tmp_path) as session:
        rows = session.execute(
            select(
                Watchlist.name,
                Instrument.canonical_id,
                WatchlistItem.sort_order,
                WatchlistItem.note,
            )
            .join(WatchlistItem, WatchlistItem.watchlist_id == Watchlist.id)
            .join(Instrument, Instrument.id == WatchlistItem.instrument_id)
            .order_by(Watchlist.name, WatchlistItem.sort_order)
        )
        return [tuple(row) for row in rows]


def test_watchlist_commands_round_trip(run: CliRunner, tmp_path: Path) -> None:
    code, out, err = run(["watchlist", "add", "Tech"])
    assert code == 0 and err == "" and out.splitlines() == ["Tech is added."]
    code, out, err = run(["watchlist", "put", "tech", "FAKE:DEMO.B"])
    assert code == 0 and err == "" and out.splitlines() == ["FAKE:DEMO.B is on Tech."]
    assert items_stored(tmp_path) == [("Tech", "FAKE:DEMO.B", 0, "")]
    code, out, err = run(["watchlist", "list"])
    assert code == 0 and err == "" and out.splitlines() == ["Tech  instruments: 1"]
    code, out, err = run(["watchlist", "show", "TECH"])
    assert code == 0 and err == ""
    (line,) = out.splitlines()
    for shown in ("FAKE:DEMO.B", "Made-up Company B", "£2.50", "from Fake"):
        assert shown in line
    code, out, err = run(["watchlist", "drop", "Tech", "FAKE:DEMO.B"])
    assert code == 0 and err == "" and out.splitlines() == ["FAKE:DEMO.B is no longer on Tech."]
    assert count(tmp_path, WatchlistItem) == 0
    code, out, err = run(["watchlist", "delete", "Tech"])
    assert code == 0 and err == "" and out.splitlines() == ["Tech is deleted."]
    assert count(tmp_path, Watchlist) == 0
    # What was watched is still stored: it is not the list's.
    assert count(tmp_path, Instrument) == 1


def test_watchlist_alone_lists_them_and_says_when_there_are_none(run: CliRunner) -> None:
    for command in (["watchlist"], ["watchlist", "list"], ["watchlist", "show"]):
        code, out, err = run(command)
        assert code == 0 and err == "" and len(out.splitlines()) == 1
        assert "no watchlists" in out and "stocker watchlist add" in out
    run(["watchlist", "add", "Later"])
    run(["watchlist", "add", "coins"])
    code, out, _ = run(["watchlist"])
    assert out.splitlines() == ["coins  instruments: 0", "Later  instruments: 0"]


def test_a_watchlist_name_already_taken_is_refused_whatever_the_capitals(
    tech: CliRunner, tmp_path: Path
) -> None:
    code, out, err = tech(["watchlist", "add", "TECH"])
    assert code == 1 and out == "" and "already a watchlist called Tech" in err
    tech(["watchlist", "add", "Coins"])
    code, out, err = tech(["watchlist", "rename", "Coins", "tech"])
    assert code == 1 and out == "" and "already a watchlist called Tech" in err
    code, out, err = tech(["watchlist", "add", "x" * 81])
    assert code == 1 and out == "" and "80" in err
    assert count(tmp_path, Watchlist) == 2


def test_a_watchlist_is_renamed_and_found_whatever_the_capitals(tech: CliRunner) -> None:
    code, out, err = tech(["watchlist", "rename", "TECH", "Chips"])
    assert code == 0 and err == "" and out.splitlines() == ["Tech is now called Chips."]
    assert tech(["watchlist", "list"])[1].splitlines() == ["Chips  instruments: 0"]
    for command in (
        ["watchlist", "rename", "Tech", "Other"],
        ["watchlist", "delete", "Tech"],
        ["watchlist", "show", "Tech"],
        ["watchlist", "put", "Tech", "FAKE:DEMO.B"],
        ["watchlist", "drop", "Tech", "FAKE:DEMO.B"],
    ):
        code, out, err = tech(command)
        assert code == 1 and out == ""
        assert "no watchlist called Tech" in err and "stocker watchlist list" in err


def test_a_slip_in_the_lists_name_stores_no_instrument(tech: CliRunner, tmp_path: Path) -> None:
    assert tech(["watchlist", "put", "Tehc", "FAKE:DEMO.B"])[0] == 1
    assert count(tmp_path, Instrument) == 0


def test_what_no_provider_can_describe_is_not_put_on_a_list(
    tech: CliRunner, tmp_path: Path
) -> None:
    code, out, err = tech(["watchlist", "put", "Tech", "FAKE:NOSUCH"])
    assert code == 1 and out == "" and "FAKE:NOSUCH" in err and len(err.splitlines()) == 1
    code, out, err = tech(["watchlist", "put", "Tech", "XQQQ:ABC"])
    assert code == 1 and out == "" and "doesn't know the exchange XQQQ" in err
    code, out, err = tech(["watchlist", "put", "Tech", "DEMO"])
    assert code == 2 and out == "" and "XLON:VOD" in err
    assert count(tmp_path, Instrument) == 0 and count(tmp_path, WatchlistItem) == 0


def test_a_stock_is_on_several_lists_once_each_and_a_new_one_goes_last(
    tech: CliRunner, tmp_path: Path
) -> None:
    tech(["watchlist", "add", "Coins"])
    assert tech(["watchlist", "put", "Tech", "FAKE:DEMO.B", "--note", " wait for 2 "])[0] == 0
    assert tech(["watchlist", "put", "Tech", "FAKE:DEMO.A"])[0] == 0
    assert tech(["watchlist", "put", "Coins", "CRYPTO:DEMO-USD"])[0] == 0
    assert tech(["watchlist", "put", "Coins", "FAKE:DEMO.B"])[0] == 0
    # Again, with another note: nothing is changed, and that is said.
    code, out, err = tech(["watchlist", "put", "Tech", "FAKE:DEMO.B", "--note", "other"])
    assert code == 0 and err == ""
    assert out.splitlines() == ["FAKE:DEMO.B is already on Tech. Nothing is changed."]
    assert items_stored(tmp_path) == [
        ("Coins", "CRYPTO:DEMO-USD", 0, ""),
        ("Coins", "FAKE:DEMO.B", 1, ""),
        ("Tech", "FAKE:DEMO.B", 0, "wait for 2"),
        ("Tech", "FAKE:DEMO.A", 1, ""),
    ]
    assert count(tmp_path, Instrument) == 3

    code, out, err = tech(["watchlist", "show", "Tech"])
    first, second = out.splitlines()
    assert code == 0 and err == ""
    assert first.startswith("FAKE:DEMO.B  Made-up Company B  £2.50  at ")
    assert first.endswith("  note: wait for 2")
    assert second.startswith("FAKE:DEMO.A  Made-up Company A  €100.00  at ")
    assert "note" not in second

    # Every list: each instrument once, in the order of the lists, with the lists it is on.
    code, out, err = tech(["watchlist", "show"])
    first, second, third = out.splitlines()
    assert code == 0 and err == ""
    assert first.startswith("CRYPTO:DEMO-USD  Made-up Coin  ") and "$25,000.00  at " in first
    assert first.endswith("  on: Coins")
    assert second.startswith("FAKE:DEMO.B  ") and second.endswith("  on: Coins, Tech")
    assert third.startswith("FAKE:DEMO.A  ") and third.endswith("  on: Tech")
    assert "note" not in out

    # Deleting a list takes what was on it off it, and off no other list.
    code, out, err = tech(["watchlist", "delete", "tech"])
    assert code == 0 and err == ""
    assert out.splitlines() == [
        "Tech is deleted. Instruments that were on it: 2. They are still stored."
    ]
    assert [row[:2] for row in items_stored(tmp_path)] == [
        ("Coins", "CRYPTO:DEMO-USD"),
        ("Coins", "FAKE:DEMO.B"),
    ]
    assert count(tmp_path, Instrument) == 3


def test_dropping_what_is_not_on_the_list_is_refused_and_stores_nothing(
    tech: CliRunner, tmp_path: Path
) -> None:
    code, out, err = tech(["watchlist", "drop", "Tech", "FAKE:DEMO.B"])
    assert code == 1 and out == "" and err.splitlines() == ["FAKE:DEMO.B is not on Tech."]
    assert count(tmp_path, Instrument) == 0
    tech(["watchlist", "add", "Coins"])
    tech(["watchlist", "put", "Coins", "FAKE:DEMO.B"])
    code, out, err = tech(["watchlist", "drop", "Tech", "FAKE:DEMO.B"])
    assert code == 1 and out == "" and err.splitlines() == ["FAKE:DEMO.B is not on Tech."]
    assert count(tmp_path, WatchlistItem) == 1


def test_show_says_when_a_list_has_nothing_on_it(tech: CliRunner) -> None:
    for command in (["watchlist", "show", "Tech"], ["watchlist", "show"]):
        code, out, err = tech(command)
        assert code == 0 and err == "" and len(out.splitlines()) == 1
        assert "nothing on" in out and "stocker watchlist put" in out


def test_show_keeps_the_digits_of_a_price_under_a_cent(tech: CliRunner) -> None:
    def prepare(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.set_quote("DEMO-USD", Decimal("0.00001234"), "USD")

    tech(["watchlist", "put", "Tech", "CRYPTO:DEMO-USD"])
    tech.on_build.append(prepare)
    code, out, _ = tech(["watchlist", "show", "Tech"])
    assert code == 0 and "$0.00001234" in out


def test_show_lists_what_has_no_price_and_says_why_apart(tech: CliRunner) -> None:
    tech(["watchlist", "put", "Tech", "FAKE:DEMO.B", "--note", "keep an eye"])
    tech(["watchlist", "put", "Tech", "FAKE:DEMO.A"])

    def prepare(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.fail("DEMO.B", RateLimited(SECRET))

    tech.on_build.append(prepare)
    code, out, err = tech(["watchlist", "show", "Tech"])
    first, second = out.splitlines()
    assert code == 0
    assert first == "FAKE:DEMO.B  Made-up Company B  no price just now  note: keep an eye"
    assert "€100.00" in second
    assert len(err.splitlines()) == 1 and "FAKE:DEMO.B" in err and "Try again later" in err
    assert SECRET not in out + err


def test_show_credits_each_source_whose_price_it_printed_and_no_other(
    tech: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec_of = fake_module.fake_spec

    def with_credit(fake: fake_module.FakeProvider) -> ProviderSpec:
        credit = Credit("Prices by Nobody", "https://example.invalid", "beside_prices")
        return dataclasses.replace(spec_of(fake), credit=credit)

    monkeypatch.setattr(fake_module, "fake_spec", with_credit)
    tech(["watchlist", "put", "Tech", "FAKE:DEMO.B"])
    tech(["watchlist", "put", "Tech", "CRYPTO:DEMO-USD"])
    code, out, _ = tech(["watchlist", "show", "Tech"])
    assert code == 0 and out.count("Prices by Nobody") == 1
    assert out.splitlines()[-1] == "Prices by Nobody (https://example.invalid)"
    # No price was shown, so nobody is credited for one.
    fail_everything(tech, ProviderUnavailable(SECRET))
    code, out, err = tech(["watchlist", "show", "Tech"])
    assert code == 0 and len(out.splitlines()) == 2 and "Prices by Nobody" not in out
    assert len(err.splitlines()) == 2 and SECRET not in out + err


def test_a_count_on_a_watchlist_line_is_written_for_the_locale(
    tech: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    written: list[int] = []
    whole = cli_portfolio._whole

    def spy(count: int, data: DataLayer) -> str:
        written.append(count)
        return whole(count, data)

    monkeypatch.setattr(cli_portfolio, "_whole", spy)
    tech(["watchlist", "put", "Tech", "FAKE:DEMO.B"])
    tech(["watchlist", "list"])
    tech(["watchlist", "delete", "Tech"])
    assert written == [1, 1]


def test_the_command_line_still_follows_trades_with_the_moved_functions(
    run: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stocker import after_trade

    # What the pages use too is what the command line calls: there is one of each.
    assert cli_portfolio.splits_synced is after_trade.splits_synced
    assert cli_portfolio.dividends_follow is after_trade.dividends_follow
    assert not hasattr(cli_portfolio, "_splits_synced")

    asked: list[tuple[str, int | None, int]] = []
    flagged = [0]

    async def synced(data: DataLayer, instrument_id: int) -> bool:
        asked.append(("splits", None, instrument_id))
        return await after_trade.splits_synced(data, instrument_id)

    async def follow(data: DataLayer, portfolio_id: int | None, instrument_id: int) -> int:
        asked.append(("dividends", portfolio_id, instrument_id))
        return await after_trade.dividends_follow(data, portfolio_id, instrument_id) + flagged[0]

    monkeypatch.setattr(cli_portfolio, "splits_synced", synced)
    monkeypatch.setattr(cli_portfolio, "dividends_follow", follow)

    assert run(["portfolio", "add", "Broker A"])[0] == 0
    # A buy before DEMO.A's split: the splits first, then every portfolio's estimates.
    buy = ["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", "2025-05-01", "10", "50"]
    code, out, err = run(buy)
    assert code == 0 and err == ""
    # Nothing is flagged, so nothing more is said: one line, as before the move.
    assert len(out.splitlines()) == 1 and "now 20 at €25.00 each, after splits" in out
    assert asked == [("splits", None, 1), ("dividends", None, 1)]
    assert split_rows(tmp_path) == [(date(2025, 6, 2), 1, 2, "fake", "applied")]
    assert dividend_rows(tmp_path) == [
        (DIVIDEND_DAY, Decimal("20"), Decimal("10.00"), "estimated", "auto")
    ]

    # A deleted trade is followed in its own portfolio only, and no source is asked.
    asked.clear()
    assert run(["trade", "delete", "1"])[0] == 0
    assert asked == [("dividends", 1, 1)]
    assert dividend_rows(tmp_path) == []

    # The count is the function's, and the sentence the command line's own.
    flagged[0] = 2
    code, out, err = run(buy)
    assert code == 0 and err == ""
    assert out.splitlines()[1] == (
        "Dividend estimates with an amount to check: 2. `stocker dividend list` shows which."
    )


# --- the alerts that follow the cost -------------------------------------------------------


def follow(tmp_path: Path, portfolio: str | None = None) -> int:
    """An alert for 20% above the cost of DEMO.A, in one portfolio or in all."""
    from stocker.services import alerts
    from stocker.services.portfolios import find_portfolio

    with database(tmp_path) as session:
        scope = None if portfolio is None else find_portfolio(session, portfolio)
        return alerts.create_alert(
            session,
            alerts.NewAlert(
                instrument_id=session.scalars(select(Instrument.id)).one(),
                kind="pct_cost",
                direction="rises_to",
                threshold=Decimal("1"),
                follow_pct=Decimal("20"),
                portfolio_id=None if scope is None else scope.id,
            ),
            datetime(2026, 3, 1, 12, 0, tzinfo=UTC),
        ).id


def followed(tmp_path: Path, alert_id: int) -> tuple[Decimal, bool] | None:
    with database(tmp_path) as session:
        alert = session.get(Alert, alert_id)
        return None if alert is None else (alert.threshold, alert.target_known)


def test_a_trade_from_the_command_line_moves_the_target_that_follows_the_cost(
    broker: CliRunner, tmp_path: Path
) -> None:
    trade = ["trade", "add", "Broker A", "FAKE:DEMO.A"]
    assert broker([*trade, "buy", "2025-07-01", "20", "50"])[0] == 0
    alert = follow(tmp_path)
    # G16: 2400 / 40 = 60; x 1.20
    code, out, err = broker([*trade, "buy", "2025-08-01", "20", "70"])
    assert code == 0 and err == "" and len(out.splitlines()) == 1
    assert followed(tmp_path, alert) == (Decimal("72"), True)
    # The second buy deleted: G15 again.
    with database(tmp_path) as session:
        last = max(session.scalars(select(Transaction.id)))
    assert broker(["trade", "delete", str(last)])[0] == 0
    assert followed(tmp_path, alert) == (Decimal("60"), True)
    # A split of 2-for-1: 1000 / 40 = 25; x 1.20
    assert broker(["split", "add", "FAKE:DEMO.A", "2025-09-01", "2-for-1"])[0] == 0
    assert followed(tmp_path, alert) == (Decimal("30"), True)
    assert broker(["split", "ignore", "FAKE:DEMO.A", "2025-09-01"])[0] == 0
    assert followed(tmp_path, alert) == (Decimal("60"), True)
    assert broker([*trade, "sell", "2025-10-01", "20", "80"])[0] == 0
    assert followed(tmp_path, alert) == (Decimal("60"), False)


@pytest.mark.parametrize("command", [["sync"], ["split", "sync", "FAKE:DEMO.A"]])
def test_a_split_that_a_sync_stores_moves_the_target_that_follows_the_cost(
    run: CliRunner, tmp_path: Path, command: list[str]
) -> None:
    run(["portfolio", "add", "Broker A"])

    def no_splits_yet(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.set_splits("DEMO.A", [])

    run.on_build.append(no_splits_yet)
    trade = ["trade", "add", "Broker A", "FAKE:DEMO.A", "buy", "2025-05-01", "20", "50"]
    assert run(trade)[0] == 0
    alert = follow(tmp_path)
    run.on_build.clear()

    # The source's 2-for-1 of 2 June 2025 is new to this sync: 1000 / 40 = 25; x 1.20
    code, out, err = run(command)
    assert code == 0 and err == "" and "New splits: 1" in out
    assert followed(tmp_path, alert) == (Decimal("30"), True)


def test_changing_the_method_or_deleting_a_portfolio_moves_the_targets(
    broker: CliRunner, tmp_path: Path
) -> None:
    assert broker(["portfolio", "add", "Broker B"])[0] == 0
    trade = ["trade", "add", "Broker A", "FAKE:DEMO.A"]
    assert broker([*trade, "buy", "2025-07-01", "10", "10"])[0] == 0
    assert broker([*trade, "buy", "2025-08-01", "10", "20"])[0] == 0
    assert broker([*trade, "sell", "2025-09-01", "10", "30"])[0] == 0
    other = ["trade", "add", "Broker B", "FAKE:DEMO.A", "buy", "2025-09-01", "10", "40"]
    assert broker(other)[0] == 0
    of_a, of_b, of_all = (
        follow(tmp_path, "Broker A"),
        follow(tmp_path, "Broker B"),
        follow(tmp_path),
    )

    # Average: (100 + 200) / 20 = 15 each; x 1.20. With Broker B: (150 + 400) / 20; x 1.20
    code, out, err = broker(["portfolio", "method", "Broker A", "average"])
    assert code == 0 and err == "" and len(out.splitlines()) == 2
    assert followed(tmp_path, of_a) == (Decimal("18"), True)
    assert followed(tmp_path, of_b) == (Decimal("48"), True)
    assert followed(tmp_path, of_all) == (Decimal("33"), True)

    # Owner decision Q5: the alert on a deleted portfolio goes with it.
    code, out, err = broker(["portfolio", "delete", "Broker B", "--with-trades"])
    assert code == 0 and err == "" and len(out.splitlines()) == 1
    assert followed(tmp_path, of_b) is None
    assert followed(tmp_path, of_a) == (Decimal("18"), True)
    assert followed(tmp_path, of_all) == (Decimal("18"), True)
    # A refusal changes nothing, and nothing is worked out for it.
    assert broker(["portfolio", "delete", "Broker A"])[0] == 1
    assert followed(tmp_path, of_a) == (Decimal("18"), True)


# --- trade import ------------------------------------------------------------------------

# H12, on days after DEMO.A's made-up split: 10 x 50 + 20 x 70 = 1,900 for the 30 left.
H12 = (
    "symbol,date,side,quantity,price\n"
    "FAKE:DEMO.A,2025-07-01,buy,20,50\n"
    "FAKE:DEMO.A,2025-08-01,buy,20,70\n"
    "FAKE:DEMO.A,2025-09-01,sell,10,80\n"
)
COUNTS_OF_H12 = [
    "3 trades will be added.",
    "0 are already there, and are left as they are.",
    "0 cannot be brought in, and are left out.",
]


def csv_file(tmp_path: Path, content: str | bytes, name: str = "trades.csv") -> str:
    file = tmp_path / name
    file.write_bytes(content if isinstance(content, bytes) else content.encode())
    return str(file)


def bring(file: str, *more: str) -> list[str]:
    return ["trade", "import", file, "--portfolio", "Broker A", *more]


def stored(tmp_path: Path) -> list[tuple[str, date, Decimal, Decimal]]:
    with database(tmp_path) as session:
        return [
            (row.side, row.trade_date, row.quantity, row.price)
            for row in session.scalars(select(Transaction).order_by(Transaction.id))
        ]


def a_pence_share(tmp_path: Path) -> None:
    """ZZZP, stored as a share quoted in pence."""
    with database(tmp_path) as session:
        share = money_data.instrument(session, currency="GBP", ticker="ZZZP", provider="fake")
        share.quote_unit_scale = 100


def test_trade_import_brings_in_a_file_of_trades(broker: CliRunner, tmp_path: Path) -> None:
    code, out, err = broker(bring(csv_file(tmp_path, H12)))
    assert code == 0 and err == ""
    lines = out.splitlines()
    assert lines[:3] == COUNTS_OF_H12
    assert lines[-1] == "3 trades were brought in."
    # Each trade that comes in is shown with the line of the file it stands on.
    assert sum(line.startswith("Line ") for line in lines) == 3
    assert any(line.startswith("Line 4:") and "Sell 10 at €80.00" in line for line in lines)
    assert stored(tmp_path) == [
        ("buy", date(2025, 7, 1), Decimal("20"), Decimal("50")),
        ("buy", date(2025, 8, 1), Decimal("20"), Decimal("70")),
        ("sell", date(2025, 9, 1), Decimal("10"), Decimal("80")),
    ]
    code, out, err = broker(["holdings", "Broker A", "--in", "EUR"])
    assert code == 0 and "Held: 30\n" in out
    assert "Cost: €1,900.00" in out and "From shares you sold: €300.00" in out


def test_trade_import_as_a_dry_run_writes_nothing_and_says_the_three_counts(
    broker: CliRunner, tmp_path: Path
) -> None:
    code, out, err = broker(bring(csv_file(tmp_path, H12), "--dry-run"))
    assert code == 0 and err == ""
    lines = out.splitlines()
    assert lines[:3] == COUNTS_OF_H12
    assert lines[-1] == "This was a dry run: nothing was brought in."
    assert "were brought in" not in out
    assert count(tmp_path, Transaction) == 0


@pytest.mark.parametrize(("locale", "written"), [("en_GB", "2,000"), ("de_DE", "2.000")])
def test_the_command_writes_its_counts_the_same_way(
    broker: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    locale: str,
    written: str,
) -> None:
    # W-6: as the pages write them. Half the rows twice, so each of the counts is 1,000 or more.
    monkeypatch.setenv("STOCKER_LOCALE", locale)
    first = date(2015, 1, 1)
    rows = [
        f"FAKE:DEMO.A,{(first + timedelta(days=number)).isoformat()},buy,1,50\n"
        for number in range(2000)
    ]
    head = "symbol,date,side,quantity,price\n"
    code, out, err = broker(bring(csv_file(tmp_path, head + "".join(rows))))
    assert code == 0 and err == ""
    lines = out.splitlines()
    assert lines[0] == f"{written} trades will be added."
    assert lines[-1] == f"{written} trades were brought in."

    half = "".join(rows[:1000])
    bad = "FAKE:DEMO.A,2014-01-01,sell,1,50\n" * 1000
    code, out, err = broker(bring(csv_file(tmp_path, head + half + bad)))
    assert code == 0 and err == ""
    one = written.replace("2", "1")
    assert out.splitlines()[:3] == [
        "0 trades will be added.",
        f"{one} are already there, and are left as they are.",
        f"{one} cannot be brought in, and are left out.",
    ]
    assert count(tmp_path, Transaction) == 2000


def test_trade_import_twice_adds_once(broker: CliRunner, tmp_path: Path) -> None:
    file = csv_file(tmp_path, H12)
    assert broker(bring(file))[0] == 0
    code, out, err = broker(bring(file))
    assert code == 0 and err == ""
    assert out.splitlines()[:3] == [
        "0 trades will be added.",
        "3 are already there, and are left as they are.",
        "0 cannot be brought in, and are left out.",
    ]
    assert "Line 2, FAKE:DEMO.A: This trade is already there." in out
    assert "There is nothing to bring in: no row of this file will be added." in out
    assert count(tmp_path, Transaction) == 3
    # No failure either when some of its rows are there and the others cannot be read.
    more = csv_file(tmp_path, H12 + "FAKE:DEMO.A,2025-09-02,sell,500,80\n")
    code, out, err = broker(bring(more))
    assert code == 0 and err == "" and "Line 5, FAKE:DEMO.A:" in out


def test_trade_import_names_each_row_left_out_with_its_line_and_why(
    broker: CliRunner, tmp_path: Path
) -> None:
    file = csv_file(
        tmp_path,
        "Ticker,Trade Date,Side,Qty,Price,Fees\n"
        "FAKE:DEMO.A,2025-07-01,buy,20,50,\n"
        "FAKE:DEMO.A,someday,buy,1,50,\n"
        "FAKE:DEMO.A,2025-09-01,sell,50,80,\n"
        "FAKE:NOSUCH,2025-09-01,buy,1,80,\n",
    )
    code, out, err = broker(bring(file))
    assert code == 0 and err == ""
    lines = out.splitlines()
    assert lines[:3] == [
        "1 trade will be added.",
        "0 are already there, and are left as they are.",
        "3 cannot be brought in, and are left out.",
    ]
    # A row the reader refused names the column it could not read, as the file heads it.
    (unread,) = [line for line in lines if line.startswith("Line 3:")]
    assert unread.endswith("In the column Trade Date.")
    (oversold,) = [line for line in lines if line.startswith("Line 4, FAKE:DEMO.A:")]
    assert "sells more than there is" in oversold
    assert any(line.startswith("Line 5, FAKE:NOSUCH:") for line in lines)
    assert lines[-2:] == [
        "1 trade was brought in.",
        "3 rows could not be brought in, and were left out.",
    ]
    # Two of the three were read, and then refused: no count says they were not.
    assert "be read, and" not in out
    assert count(tmp_path, Transaction) == 1

    # The same trade with other fees is already there, and is told that it differs.
    again = csv_file(
        tmp_path, "symbol,date,side,quantity,price,fees\nFAKE:DEMO.A,2025-07-01,buy,20,50,9\n"
    )
    code, out, err = broker(bring(again))
    assert code == 0 and err == ""
    (there,) = [line for line in out.splitlines() if line.startswith("Line 2")]
    assert "This trade is already there." in there
    assert there.endswith(
        "Its fees, what was paid or its note are not as the stored trade has them. The "
        "stored trade is kept as it is: to change it, edit it on the Holdings page."
    )
    assert count(tmp_path, Transaction) == 1


def test_trade_import_of_a_file_no_row_of_which_can_be_read_exits_1(
    broker: CliRunner, tmp_path: Path
) -> None:
    file = csv_file(tmp_path, "symbol,date,quantity,price\nFAKE:DEMO.A,2025-07-01,-5,80\n")
    code, out, err = broker(bring(file))
    assert code == 1
    assert "1 cannot be brought in, and is left out." in out and "Line 2, FAKE:DEMO.A:" in out
    assert err.strip() == "There is nothing to bring in: no row of this file will be added."
    assert count(tmp_path, Transaction) == 0
    # A dry run of it is a look, and no failure.
    assert broker(bring(file, "--dry-run"))[0] == 0


def test_trade_import_asks_how_the_dates_are_written_when_the_file_does_not_say(
    broker: CliRunner, tmp_path: Path
) -> None:
    # H9: 04/03/2025 is 4 March or 3 April.
    file = csv_file(tmp_path, "symbol,date,quantity,price\nFAKE:DEMO.A,04/03/2025,20,50\n")
    code, out, err = broker(bring(file))
    assert code == 1 and out == "" and "--date-form" in err and "--decimal" not in err
    # Refused before anything is looked up or stored.
    assert count(tmp_path, Transaction) == 0 and count(tmp_path, Instrument) == 0

    assert broker(bring(file, "--date-form", "dmy"))[0] == 0
    assert [row[1] for row in stored(tmp_path)] == [date(2025, 3, 4)]
    # A file that can only be day first is not asked.
    sure = csv_file(tmp_path, "symbol,date,quantity,price\nFAKE:DEMO.A,13/03/2025,20,50\n")
    assert broker(bring(sure))[0] == 0
    # What is not one of the forms is a slip in the command.
    assert broker(bring(file, "--date-form", "ymd"))[0] == 2


def test_trade_import_asks_how_the_numbers_are_written_when_the_file_does_not_say(
    broker: CliRunner, tmp_path: Path
) -> None:
    # H10: 1,234 is 1234 with a point for the decimal sign and 1.234 with a comma.
    file = csv_file(tmp_path, 'symbol,date,quantity,price\nFAKE:DEMO.A,2025-07-01,"1,234",50\n')
    code, out, err = broker(bring(file))
    assert code == 1 and out == "" and "--decimal" in err and "--date-form" not in err
    assert count(tmp_path, Transaction) == 0

    assert broker(bring(file, "--decimal", "comma"))[0] == 0
    assert [row[2] for row in stored(tmp_path)] == [Decimal("1.234")]
    assert broker(bring(file, "--decimal", "point"))[0] == 0
    assert [row[2] for row in stored(tmp_path)] == [Decimal("1.234"), Decimal("1234")]


def test_trade_import_asks_pounds_or_pence_for_a_share_quoted_in_pence(
    broker: CliRunner, tmp_path: Path
) -> None:
    a_pence_share(tmp_path)
    # H11: 20 at 74.2.
    file = csv_file(tmp_path, "symbol,date,quantity,price\nFAKE:ZZZP,2025-07-01,20,74.2\n")
    for dry in ([], ["--dry-run"]):
        code, out, err = broker(bring(file, *dry))
        assert code == 1 and out == ""
        assert "--pence-in" in err and "FAKE:ZZZP" in err
    assert count(tmp_path, Transaction) == 0

    code, out, err = broker(bring(file, "--pence-in", "pence"))
    assert code == 0 and "£0.742" in out
    assert [row[3] for row in stored(tmp_path)] == [Decimal("0.742")]
    code, out, err = broker(bring(file, "--pence-in", "pounds"))
    assert code == 0 and "£74.20" in out
    assert [row[3] for row in stored(tmp_path)] == [Decimal("0.742"), Decimal("74.2")]


def test_trade_import_never_asks_pounds_or_pence_of_a_file_stocker_wrote(
    broker: CliRunner, tmp_path: Path
) -> None:
    # Ruling 183: stocker's own file has every price in pounds.
    a_pence_share(tmp_path)
    own = ",".join(CSV_COLUMNS) + "\n"
    row = {"symbol": "FAKE:ZZZP", "date": "2025-07-01", "side": "buy"}
    row |= {"quantity": "20", "price": "0.742", "portfolio": "Broker A"}
    file = csv_file(tmp_path, own + ",".join(row.get(column, "") for column in CSV_COLUMNS) + "\n")
    code, _, err = broker(bring(file))
    assert code == 0 and err == ""
    assert [row[3] for row in stored(tmp_path)] == [Decimal("0.742")]
    # Answered what the file says anyway, nothing is divided.
    assert broker(["trade", "delete", "1"])[0] == 0
    assert broker(bring(file, "--pence-in", "pounds"))[0] == 0
    assert [row[3] for row in stored(tmp_path)] == [Decimal("0.742")]


def test_trade_import_refuses_pence_for_a_file_stocker_wrote(
    broker: CliRunner, tmp_path: Path
) -> None:
    # Ruling 189: a row added by hand in pence would come in a hundred times too high.
    a_pence_share(tmp_path)
    cells = "Broker A,FAKE:ZZZP,2025-07-01,buy,20,74.2"
    more = "," * (len(CSV_COLUMNS) - 6)
    file = csv_file(tmp_path, ",".join(CSV_COLUMNS) + "\n" + cells + more + "\n")
    for dry in ([], ["--dry-run"]):
        code, out, err = broker(bring(file, "--pence-in", "pence", *dry))
        assert code == 1 and out == ""
        assert err.strip() == (
            "This file has the columns of stocker's own CSV of trades, whose prices are "
            "always in pounds, so `--pence-in pence` cannot be taken for it. Put the rows "
            "whose prices are in pence in a file of their own, with other columns. "
            "Nothing was brought in."
        )
    assert count(tmp_path, Transaction) == 0


def test_trade_import_names_a_needed_column_the_file_does_not_have(
    broker: CliRunner, tmp_path: Path
) -> None:
    # Ruling 166. ``amount`` is not taken for the quantity: it is as often the money.
    file = csv_file(tmp_path, "symbol,when,amount,price\nFAKE:DEMO.A,2025-07-01,20,50\n")
    code, out, err = broker(bring(file))
    assert code == 1 and out == ""
    said = err.splitlines()
    assert len(said) == 2
    assert "`date`" in said[0] and "`quantity`" in said[1]
    assert all(
        line.endswith(
            "Rename the column in the file, or bring the file in on the import page, "
            "where you say which column is which."
        )
        for line in said
    )
    assert count(tmp_path, Transaction) == 0 and count(tmp_path, Instrument) == 0


def test_trade_import_takes_a_file_of_2_mb_and_not_a_byte_more(
    broker: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # H8. The reader does not look at the size: the command does, and reads no further.
    limit = 2 * 1024 * 1024
    read: list[int] = []
    real = cli_portfolio.read_table

    def counted(raw: bytes) -> object:
        read.append(len(raw))
        return real(raw)

    monkeypatch.setattr(cli_portfolio, "read_table", counted)
    padded = H12.encode() + b"\n" * (limit - len(H12.encode()))
    assert broker(bring(csv_file(tmp_path, padded), "--dry-run"))[0] == 0
    assert read == [limit]

    # However long the file, no more of it is taken into memory than tells it is too long.
    taken: list[int] = []
    opened = Path.open

    class Measured:
        def __init__(self, file: Any) -> None:
            self.file = file

        def __enter__(self) -> "Measured":
            return self

        def __exit__(self, *exc: object) -> None:
            self.file.close()

        def read(self, size: int = -1) -> bytes:
            got: bytes = self.file.read(size)
            taken.append(len(got))
            return got

    def measured(self: Path, *args: Any, **kwargs: Any) -> Any:
        file = opened(self, *args, **kwargs)
        return Measured(file) if self.name == "long.csv" else file

    long = csv_file(tmp_path, padded + b"\n" * 4096, "long.csv")
    monkeypatch.setattr(Path, "open", measured)
    code, out, err = broker(bring(long))
    assert code == 1 and out == ""
    assert err.strip() == (
        "That file is too large: a CSV of trades can be 2 MB at most. Nothing was brought in."
    )
    assert taken == [limit + 1]
    assert read == [limit] and count(tmp_path, Transaction) == 0


def test_trade_import_of_what_is_no_file_or_no_csv_or_for_no_portfolio_is_refused(
    broker: CliRunner, tmp_path: Path
) -> None:
    code, out, err = broker(bring(str(tmp_path / "nothing.csv")))
    assert code == 1 and out == "" and "could not be read" in err
    code, out, err = broker(bring(csv_file(tmp_path, b"a,b\x00c\n1,2\n")))
    assert code == 1 and out == "" and len(err.splitlines()) == 1
    code, out, err = broker(bring(csv_file(tmp_path, "symbol,date,quantity,price\n")))
    assert code == 1 and "no row under it" in err
    # The portfolio is looked for before any stock is: a slip in its name stores nothing.
    file = csv_file(tmp_path, H12)
    code, out, err = broker(["trade", "import", file, "--portfolio", "Broker Z"])
    assert code == 1 and out == "" and "There is no portfolio called Broker Z." in err
    assert count(tmp_path, Instrument) == 0
    # And it has to be named.
    assert broker(["trade", "import", file])[0] == 2


def test_trade_import_says_when_the_splits_could_not_be_fetched(
    broker: CliRunner, tmp_path: Path
) -> None:
    async def down(symbol: str, since: date | None = None) -> list[object]:
        raise ProviderUnavailable(SECRET)

    def no_splits(data: DataLayer) -> None:
        assert data.fake is not None
        data.fake.get_splits = down  # type: ignore[method-assign,assignment]

    broker.on_build.append(no_splits)
    code, out, err = broker(bring(csv_file(tmp_path, H12)))
    assert code == 0 and err == "" and SECRET not in out
    assert (
        "The splits of these stocks could not be fetched just now: FAKE:DEMO.A. Their rows "
        "were judged on the splits stored here, and may come out differently once the "
        "splits are fetched: a sell refused here may then be covered. Try again later to "
        "be sure."
    ) in out
    assert count(tmp_path, Transaction) == 3


def test_trade_import_says_in_words_when_something_changed_under_it(
    broker: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Another stocker wrote between the preview and the write: nothing is brought in.
    def changed(*args: object, **kwargs: object) -> list[Transaction]:
        raise Changed(3, "refused", "quantity")

    monkeypatch.setattr(cli_portfolio, "bring_in", changed)
    code, out, err = broker(bring(csv_file(tmp_path, H12)))
    assert code == 1 and "were brought in" not in out
    assert "line 3 of the file would no longer fare as it says here" in err
    assert "Nothing was brought in." in err and count(tmp_path, Transaction) == 0


def test_trade_import_has_the_past_rates_before_the_command_ends(
    broker: CliRunner, tmp_path: Path
) -> None:
    # Ruling 184: a command waits for what follows an import. Euros shown in US dollars:
    # one past rate for each of the three days.
    days = (date(2025, 7, 1), date(2025, 8, 1), date(2025, 9, 1))

    def rates(data: DataLayer) -> None:
        assert data.fake is not None
        for day in days:
            data.fake.set_historical_rate("EUR", "USD", day, Decimal("1.10"))

    broker.on_build.append(rates)
    file = csv_file(tmp_path, H12)
    assert broker(bring(file, "--dry-run"))[0] == 0
    assert count(tmp_path, FxRateRow) == 0
    code, _, err = broker(bring(file))
    assert code == 0 and err == ""
    assert count(tmp_path, FxRateRow) == 3


def test_trade_import_shows_nothing_of_a_file_that_moves_the_line(
    broker: CliRunner, tmp_path: Path
) -> None:
    # Nothing a file holds is trusted: an escape in a heading or a cell is not printed.
    file = csv_file(
        tmp_path,
        "symbol,Trade\x1bDate,quantity,price\n"
        "FAKE:DE\x1b[2JMO,2025-07-01,1,1\n"
        "FAKE:DEMO.A,some\x1b[2Jday,1,1\n",
    )
    code, out, err = broker(bring(file, "--dry-run"))
    assert code == 0 and "\x1b" not in out + err
    assert "Line 2, FAKE:DE [2JMO:" in out and "In the column Trade Date." in out
