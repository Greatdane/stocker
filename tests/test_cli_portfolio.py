"""``stocker portfolio`` and ``stocker trade``, run against the fake provider's made-up stocks."""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from babel.messages.extract import extract_from_dir
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cli_runner import CliRunner
from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.models import CorporateAction, Instrument, Portfolio, Transaction
from stocker.db.session import make_engine, make_session_factory
from stocker.domain.errors import ProviderError, RateLimited, SymbolNotSupported
from stocker.domain.types import SymbolInfo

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
        *(["trade", action] for action in ("add", "list", "delete")),
    ):
        code, out, err = run([*command, "--help"])
        assert code == 0 and err == ""
        shown += out
    run(["portfolio", "add", "Broker A"])
    for command in (
        ["portfolio", "method", "Broker A", "average"],
        ["portfolio", "method", "Broker A", "fifo"],
        ["portfolio", "list"],
    ):
        shown += run(command)[1]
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


def test_an_instrument_the_provider_refuses_by_name_is_not_stored(
    broker: CliRunner, tmp_path: Path
) -> None:
    fail_everything(broker, SymbolNotSupported(SECRET))
    code, out, err = broker(BUY)
    assert code == 1 and out == "" and "no provider in use knows it" in err and SECRET not in err
    assert count(tmp_path, Instrument) == 0
