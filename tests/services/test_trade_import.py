"""A file of trades brought in: what is shown first, and that what is shown is what is written.

Each test goes the whole way a file does: its bytes are read, the rows are previewed,
and the preview is written. Every symbol, price and rate is made up.
"""

from collections.abc import AsyncIterator
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import money_data
import pytest
from money_data import LOCALE, NOW
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from stocker.after_trade import Followed, after_import
from stocker.config import Settings
from stocker.datalayer import DataLayer, build_data_layer
from stocker.db.models import Alert, Instrument, Portfolio, Transaction
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.lots import CostMethod
from stocker.domain.types import Split, SymbolInfo
from stocker.services import alerts, export, user_settings
from stocker.services.alerts import NewAlert
from stocker.services.csv_reader import (
    CsvRefused,
    Field,
    RowRefused,
    TradeRow,
    guess,
    read_rows,
    read_table,
)
from stocker.services.trade_import import (
    MAX_ECHO,
    MAX_STOCKS,
    Changed,
    NotAsShown,
    PenceIn,
    Preview,
    bring_in,
    differing,
    pence_answer,
    preview,
    readings,
)
from stocker.services.trades import TradeError, delete_trade, trades_of

D = Decimal
JAN = date(2026, 1, 5)
FEB = date(2026, 2, 2)
MAR = date(2026, 3, 2)
HEAD = "symbol,date,side,quantity,price\n"
H12 = (
    HEAD
    + "FAKE:ZZZE,2026-01-05,buy,20,50\n"
    + "FAKE:ZZZE,2026-02-02,buy,20,70\n"
    + "FAKE:ZZZE,2026-03-02,sell,10,80\n"
)
WITH_ITS_EXCHANGE = "Write it with its exchange, like XLON:VOD."


class FixedClock:
    def now(self) -> datetime:
        return NOW


@pytest.fixture
async def data(
    settings: Settings, session_factory: sessionmaker[Session]
) -> AsyncIterator[DataLayer]:
    layer = build_data_layer(settings, FixedClock(), session_factory)
    yield layer
    await layer.aclose()


def share(data: DataLayer, ticker: str, currency: str, scale: int = 1) -> Instrument:
    assert data.fake is not None
    data.fake.set_quote(ticker, D("65"), currency)
    with data.session_factory.begin() as session:
        stored = money_data.instrument(session, currency=currency, ticker=ticker, provider="fake")
        stored.quote_unit_scale = scale
        session.flush()
        session.expunge(stored)
        return stored


def broker(data: DataLayer, name: str = "Broker A", method: CostMethod = "fifo") -> Portfolio:
    with data.session_factory.begin() as session:
        stored = money_data.portfolio(session, name, method)
        session.expunge(stored)
        return stored


def rows_of(file: str) -> list[TradeRow | RowRefused]:
    """The rows of a file whose columns and readings need no answer."""
    table = read_table(file.encode())
    read = readings(table, guess(table).mapping)
    assert read.choices is not None
    return read_rows(table, read.choices)


async def shown_of(
    data: DataLayer, file: str, into: Portfolio, pence_in: PenceIn | None = None
) -> Preview:
    return await preview(
        data, rows_of(file), portfolio_id=into.id, pence_in=pence_in, locale=LOCALE
    )


def write(data: DataLayer, shown: Preview) -> int:
    """Write a preview the way a page does: in one transaction that holds the write lock."""
    with data.session_factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        stored = bring_in(session, shown, now=NOW, locale=LOCALE)
        session.commit()
        return len(stored)


def stored_trades(data: DataLayer, portfolio: Portfolio | None = None) -> list[tuple[Any, ...]]:
    with data.session_factory() as session:
        return [
            (row.side, row.trade_date, row.quantity, row.price)
            for row in trades_of(session, None if portfolio is None else portfolio.id)
        ]


def typed(data: DataLayer, p: Portfolio, stock: Instrument, *trade: Any) -> int:
    with data.session_factory.begin() as session:
        return money_data.trade(session, p, stock, *trade).id


def outcomes(shown: Preview) -> list[str]:
    return [line.outcome for line in shown.lines]


def every_column(data: DataLayer) -> list[dict[str, Any]]:
    with data.session_factory() as session:
        return [
            {column.name: getattr(alert, column.name) for column in Alert.__table__.columns}
            for alert in session.scalars(select(Alert).order_by(Alert.id))
        ]


def asked(data: DataLayer, method: str) -> list[tuple[object, ...]]:
    assert data.fake is not None
    return [args for called, args in data.fake.calls if called == method]


# --- H12 to H15: what comes in ------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "cost", "gain"), [("fifo", "1900", "300"), ("average", "1800", "200")]
)
async def test_h12_comes_in_with_its_cost_and_its_gain(
    data: DataLayer, method: CostMethod, cost: str, gain: str
) -> None:
    # FIFO: 10 x 50 + 20 x 70 = 1,900 left for 30; (80 - 50) x 10 = 300 from shares sold.
    # Average: 2,400 / 40 = 60; 30 x 60 = 1,800 left; (80 - 60) x 10 = 200.
    zzze, p = share(data, "ZZZE", "EUR"), broker(data, method=method)

    shown = await shown_of(data, H12, p)
    assert (shown.adding, shown.there, shown.refused) == (3, 0, 0)
    assert outcomes(shown) == ["add", "add", "add"]
    assert [(line.line, line.message, line.symbol) for line in shown.lines] == [
        (2, "", "FAKE:ZZZE"),
        (3, "", "FAKE:ZZZE"),
        (4, "", "FAKE:ZZZE"),
    ]
    assert shown.instrument_ids == {zzze.id}
    assert (shown.asks_pence, shown.unsynced, shown.in_pence) == (False, [], [])
    assert write(data, shown) == 3

    (holding,) = (await data.holdings.summary("EUR", p.id)).holdings
    assert holding.cost_in_quote is not None and holding.realised is not None
    assert (holding.quantity, holding.cost_in_quote.value) == (D(30), D(cost))
    assert holding.realised.gain == D(gain)


async def test_the_order_of_the_file_does_not_matter(data: DataLayer) -> None:
    # H14: sell, buy, buy.
    share(data, "ZZZE", "EUR")
    p = broker(data)
    sell_first = (
        HEAD
        + "FAKE:ZZZE,2026-03-02,sell,10,80\n"
        + "FAKE:ZZZE,2026-01-05,buy,20,50\n"
        + "FAKE:ZZZE,2026-02-02,buy,20,70\n"
    )
    shown = await shown_of(data, sell_first, p)
    assert outcomes(shown) == ["add", "add", "add"]
    assert write(data, shown) == 3
    (holding,) = (await data.holdings.summary("EUR", p.id)).holdings
    assert holding.cost_in_quote is not None and holding.realised is not None
    assert (holding.quantity, holding.cost_in_quote.value) == (D(30), D(1900))
    assert holding.realised.gain == D(300)


async def test_a_sell_of_more_than_held_is_refused_alone(data: DataLayer) -> None:
    # H14: 30 held, 50 sold.
    share(data, "ZZZE", "EUR")
    p = broker(data)
    shown = await shown_of(data, H12 + "FAKE:ZZZE,2026-03-03,sell,50,80\n", p)
    assert outcomes(shown) == ["add", "add", "add", "refused"]
    last = shown.lines[-1]
    assert (last.line, last.new is not None) == (5, True)
    assert "sells more" in last.message and "30" in last.message
    assert write(data, shown) == 3
    assert len(stored_trades(data)) == 3


async def test_the_same_file_twice_adds_nothing_the_second_time(data: DataLayer) -> None:
    # Review Focus 1.
    share(data, "ZZZE", "EUR")
    p = broker(data)
    assert write(data, await shown_of(data, H12, p)) == 3

    again = await shown_of(data, H12, p)
    assert (again.adding, again.there, again.refused) == (0, 3, 0)
    assert {line.message for line in again.lines} == {"This trade is already there."}
    assert again.instrument_ids == frozenset()
    assert write(data, again) == 0
    assert len(stored_trades(data)) == 3

    # And the file with the sell too many: the three are there, the fourth still refused.
    more = await shown_of(data, H12 + "FAKE:ZZZE,2026-03-03,sell,50,80\n", p)
    assert outcomes(more) == ["there", "there", "there", "refused"]


async def test_equal_rows_are_counted_against_what_is_stored(data: DataLayer) -> None:
    # H15.
    zzze, p, other = share(data, "ZZZE", "EUR"), broker(data), broker(data, "Broker B")
    typed(data, p, zzze, "buy", JAN, 20, 50)

    shown = await shown_of(data, H12, p)
    assert outcomes(shown) == ["there", "add", "add"]
    assert (shown.adding, shown.there) == (2, 1)

    # One stored, two in the file: 2 - 1 = 1 comes in. Equal is by the number, not by
    # how it is written.
    twice = HEAD + "FAKE:ZZZE,2026-01-05,buy,20.0,50.00\n" + "FAKE:ZZZE,2026-01-05,buy,20,50\n"
    shown = await shown_of(data, twice, p)
    assert outcomes(shown) == ["there", "add"]
    assert write(data, shown) == 1
    assert len(stored_trades(data, p)) == 2

    # In another portfolio the same trade is another trade; so is one at another price,
    # on another day or the other way round.
    assert outcomes(await shown_of(data, twice, other)) == ["add", "add"]
    near = (
        HEAD
        + "FAKE:ZZZE,2026-01-05,buy,20,50.01\n"
        + "FAKE:ZZZE,2026-01-06,buy,20,50\n"
        + "FAKE:ZZZE,2026-01-05,sell,20,50\n"
        + "FAKE:ZZZE,2026-01-05,buy,19,50\n"
    )
    assert outcomes(await shown_of(data, near, p)) == ["add", "add", "add", "add"]


async def test_two_equal_rows_in_a_new_file_both_come_in(data: DataLayer) -> None:
    share(data, "ZZZE", "EUR")
    p = broker(data)
    twice = HEAD + "FAKE:ZZZE,2026-01-05,buy,20,50\n" * 2
    shown = await shown_of(data, twice, p)
    assert outcomes(shown) == ["add", "add"]
    assert write(data, shown) == 2
    assert outcomes(await shown_of(data, twice, p)) == ["there", "there"]


# --- pence --------------------------------------------------------------------------------


async def test_a_pence_price_is_asked_about_and_then_read_as_told(data: DataLayer) -> None:
    # H11: 74.2 / 100 = 0.742; 20 x 0.742 = 14.84. In pounds: 20 x 74.2 = 1,484.
    share(data, "ZZZP", "GBP", scale=100)
    share(data, "ZZZE", "EUR")
    pence, pounds = broker(data, "In pence"), broker(data, "In pounds")
    file = HEAD + "FAKE:ZZZP,2026-01-05,buy,20,74.2\n" + "FAKE:ZZZE,2026-01-05,buy,1,10\n"

    open_question = await shown_of(data, file, pence)
    assert open_question.asks_pence and open_question.in_pence == ["FAKE:ZZZP"]
    assert outcomes(open_question) == ["refused", "add"]
    first = open_question.lines[0]
    assert (first.message, first.new) == ("Say whether these prices are in pounds or pence.", None)

    told = await shown_of(data, file, pence, "pence")
    assert not told.asks_pence and told.in_pence == ["FAKE:ZZZP"]
    assert outcomes(told) == ["add", "add"]
    write(data, told)
    write(data, await shown_of(data, file, pounds, "pounds"))
    assert stored_trades(data, pence)[0][3] == D("0.742")
    assert str(stored_trades(data, pence)[0][3].normalize()) == "0.742"
    assert stored_trades(data, pounds)[0][3] == D("74.2")
    # The price of the share quoted in euros is as written, whatever was told.
    assert stored_trades(data, pence)[1][3] == stored_trades(data, pounds)[1][3] == D(10)

    costs = {}
    for p in (pence, pounds):
        summary = await data.holdings.summary("GBP", p.id, priced=False)
        (holding,) = (h for h in summary.holdings if h.quote_currency == "GBP")
        assert holding.cost_in_quote is not None
        costs[p.name] = holding.cost_in_quote.value
    assert costs == {"In pence": D("14.84"), "In pounds": D("1484.0")}


async def test_a_file_with_no_share_in_pence_asks_nothing(data: DataLayer) -> None:
    share(data, "ZZZE", "EUR")
    shown = await shown_of(data, H12, broker(data))
    assert (shown.asks_pence, shown.in_pence) == (False, [])


async def test_only_the_price_is_divided(data: DataLayer) -> None:
    share(data, "ZZZP", "GBP", scale=100)
    p = broker(data)
    file = (
        "symbol,date,side,quantity,price,fees,fee_currency,paid_currency,paid_total\n"
        "FAKE:ZZZP,2026-01-05,buy,20,74.2,1.5,USD,USD,25\n"
    )
    (line,) = (await shown_of(data, file, p, "pence")).lines
    assert line.outcome == "add" and line.new is not None
    new = line.new
    assert (new.price, new.quantity, new.fees, new.paid_total) == (
        D("0.742"),
        D(20),
        D("1.5"),
        D(25),
    )
    assert (new.fee_currency, new.paid_currency) == ("USD", "USD")


async def test_a_price_too_fine_to_divide_is_refused_and_never_rounded(data: DataLayer) -> None:
    share(data, "ZZZP", "GBP", scale=100)
    p = broker(data)
    fine = "0.00000000000000001"  # 17 places: 19 once divided, and 18 is the most.
    file = HEAD + f"FAKE:ZZZP,2026-01-05,buy,20,{fine}\n"
    (line,) = (await shown_of(data, file, p, "pence")).lines
    assert line.outcome == "refused" and line.new is not None
    assert line.new.price == D("0.0000000000000000001")
    (taken,) = (await shown_of(data, file, p, "pounds")).lines
    assert taken.outcome == "add"


def test_a_file_of_stockers_own_is_in_pounds_whatever_is_answered() -> None:
    # Ruling 183.
    own = read_table(
        (
            ",".join(export.CSV_COLUMNS) + "\nBroker A,FAKE:ZZZP,2026-01-05,buy,20,0.742,,,,,,\n"
        ).encode()
    )
    other = read_table(HEAD.encode() + b"FAKE:ZZZP,2026-01-05,buy,20,74.2\n")
    assert [pence_answer(own, answer) for answer in (None, "pence", "pounds")] == ["pounds"] * 3
    assert [pence_answer(other, answer) for answer in (None, "pence", "pounds")] == [
        None,
        "pence",
        "pounds",
    ]


# --- the readings belong to the columns that were matched -------------------------------------


def test_a_reading_is_asked_for_where_the_matched_columns_leave_it_open() -> None:
    table = read_table(
        b'symbol,date,amount,price,other\nFAKE:ZZZE,04/03/2026,"1,234",50,13/03/2026\n'
    )
    by_words = guess(table).mapping
    assert "quantity" not in by_words
    mapping: dict[Field, int] = {**by_words, "quantity": 2}

    read = readings(table, mapping)
    # Without the mapping the numbers read one way; with it they do not.
    assert guess(table).decimal_sign == "point" and read.allowed.decimal_sign is None
    assert (read.asks_date, read.asks_sign, read.choices) == (True, True, None)

    # One answer is not enough; both are.
    assert readings(table, mapping, date_form="dmy").choices is None
    answered = readings(table, mapping, date_form="dmy", decimal_sign="comma")
    assert answered.choices is not None and not (answered.asks_date or answered.asks_sign)
    (row,) = read_rows(table, answered.choices)
    assert isinstance(row, TradeRow)
    assert (row.trade_date, row.quantity) == (date(2026, 3, 4), D("1.234"))

    # The date column moved to one that reads one way: that reading is filled in.
    moved = readings(table, {**mapping, "date": 4}, decimal_sign="point")
    assert moved.choices is not None and moved.choices.date_form == "dmy"
    assert moved.allowed.date_form == "dmy" and not moved.asks_date
    # An answer given is taken over what the file allows.
    assert readings(table, {**mapping, "date": 4}, date_form="iso").allowed.date_form == "dmy"
    told = readings(table, {**mapping, "date": 4}, date_form="mdy", decimal_sign="point")
    assert told.choices is not None and told.choices.date_form == "mdy"


# --- which stock a row names ------------------------------------------------------------------


async def test_a_bare_ticker_is_taken_only_when_one_stock_has_it(data: DataLayer) -> None:
    p = broker(data)
    file = HEAD + "ZZZE,2026-01-05,buy,20,50\n"

    (none,) = (await shown_of(data, file, p)).lines
    assert (none.outcome, none.new) == ("refused", None)
    assert none.message == f"No stored stock has the ticker ZZZE. {WITH_ITS_EXCHANGE}"

    zzze = share(data, "ZZZE", "EUR")
    one = await shown_of(data, file, p)
    assert outcomes(one) == ["add"] and one.instrument_ids == {zzze.id}

    with data.session_factory.begin() as session:
        money_data.instrument(session, currency="GBP", ticker="ZZZE", mic="XLON")
    (two,) = (await shown_of(data, file, p)).lines
    assert (two.outcome, two.new) == ("refused", None)
    assert two.message == f"More than one stored stock has the ticker ZZZE. {WITH_ITS_EXCHANGE}"
    # Nothing was asked of a source to tell them apart, and nothing searched for.
    assert asked(data, "describe") == asked(data, "search") == []


async def test_a_ticker_with_its_exchange_in_a_column_is_found(data: DataLayer) -> None:
    zzze = share(data, "ZZZE", "EUR")
    p = broker(data)
    # Two stocks have the ticker: only the exchange beside it says which.
    with data.session_factory.begin() as session:
        money_data.instrument(session, currency="GBP", ticker="ZZZE", mic="XLON")
    file = "symbol,exchange,date,side,quantity,price\nZZZE,fake,2026-01-05,buy,20,50\n"
    shown = await shown_of(data, file, p)
    assert outcomes(shown) == ["add"] and shown.instrument_ids == {zzze.id}
    assert shown.lines[0].symbol == "ZZZE"


async def test_a_stock_not_stored_is_described_once_however_many_rows_name_it(
    data: DataLayer,
) -> None:
    assert data.fake is not None
    p = broker(data)
    data.fake.set_info(
        "ZZZN",
        SymbolInfo(
            symbol="ZZZN",
            name="Made-up New Co",
            kind="share",
            currency="EUR",
            unit_scale=1,
            exchange_code=None,
            base_asset=None,
            source="fake",
        ),
    )
    file = HEAD + "FAKE:ZZZN,2026-01-05,buy,1,10\n" * 3 + "fake:ZZZN,2026-01-06,buy,1,10\n"
    shown = await shown_of(data, file, p)
    assert outcomes(shown) == ["add"] * 4
    assert asked(data, "describe") == [("ZZZN",)]
    with data.session_factory() as session:
        (stored,) = session.scalars(select(Instrument)).all()
    assert (stored.canonical_id, stored.name) == ("FAKE:ZZZN", "Made-up New Co")
    assert shown.instrument_ids == {stored.id}
    # It is stored now: shown again, nobody is asked.
    await shown_of(data, file, p)
    assert asked(data, "describe") == [("ZZZN",)]


async def test_a_stock_no_source_knows_refuses_its_rows_alone(data: DataLayer) -> None:
    assert data.fake is not None
    share(data, "ZZZE", "EUR")
    p = broker(data)
    file = (
        HEAD
        + "FAKE:NOPE,2026-01-05,buy,1,10\n"
        + "FAKE:ZZZE,2026-01-05,buy,20,50\n"
        + "FAKE:NOPE,2026-01-06,buy,1,10\n"
        + "NOWHERE:ZZZE,2026-01-06,buy,1,10\n"
        + "FAKE:LATE,2026-01-06,buy,1,10\n"
    )
    data.fake.fail("LATE", ProviderUnavailable("made-up words"))
    shown = await shown_of(data, file, p)
    assert outcomes(shown) == ["refused", "add", "refused", "refused", "refused"]
    assert [line.message for line in shown.lines if line.outcome == "refused"] == [
        "No source in use knows FAKE:NOPE. Check how it is written.",
        "No source in use knows FAKE:NOPE. Check how it is written.",
        "NOWHERE:ZZZE names no exchange stocker knows. "
        "Write the stock with its exchange, like XLON:VOD.",
        "FAKE:LATE could not be looked up just now. Try again later.",
    ]
    assert all(line.new is None for line in shown.lines if line.outcome == "refused")
    # Each asked about once, and the exchange nobody knows not at all.
    assert asked(data, "describe") == [("NOPE",), ("LATE",)]
    assert write(data, shown) == 1


async def test_a_file_of_too_many_stocks_is_refused_before_any_source_is_asked(
    data: DataLayer,
) -> None:
    assert data.fake is not None
    share(data, "ZZZE", "EUR")
    p = broker(data)
    new = [f"FAKE:N{n},2026-01-05,buy,1,10\n" for n in range(MAX_STOCKS)]
    # The hundred and first is one that is stored: it counts as any other.
    with pytest.raises(CsvRefused) as refused:
        await shown_of(data, HEAD + "".join(new) + "FAKE:ZZZE,2026-01-05,buy,1,10\n", p)
    assert refused.value.message == (
        "This file names more than 100 different stocks. "
        "Bring it in as several files, each with fewer."
    )
    assert data.fake.calls == []

    # A hundred are looked up, each once, and two ways of writing one stock are one.
    exactly = (
        HEAD
        + "".join(new[1:])
        + "FAKE:ZZZE,2026-01-05,buy,1,10\nZZZE,2026-01-06,buy,1,10\nfake:N5,2026-01-06,buy,1,10\n"
    )
    shown = await shown_of(data, exactly, p)
    assert (shown.adding, shown.refused) == (2, MAX_STOCKS)
    assert len(asked(data, "describe")) == len(set(asked(data, "describe"))) == MAX_STOCKS - 1


async def test_a_cell_is_never_repeated_whole(data: DataLayer) -> None:
    p = broker(data)
    long = "FAKE:" + "Z" * 300
    file = (
        "symbol,portfolio,date,side,quantity,price\n"
        f"{long},,2026-01-05,buy,1,10\n"
        f"{'Q' * 300},,2026-01-05,buy,1,10\n"
        f"NOWHERE:{'Y' * 300},,2026-01-05,buy,1,10\n"
        f"FAKE:ZZZE,{'P' * 300},2026-01-05,buy,1,10\n"
    )
    share(data, "ZZZE", "EUR")
    shown = await shown_of(data, file, p)
    assert outcomes(shown) == ["refused"] * 4
    for line, letter in zip(shown.lines, "ZQYP", strict=True):
        assert len(line.symbol) <= MAX_ECHO
        assert letter * 20 in line.message
        assert letter * (MAX_ECHO + 1) not in line.message


# --- splits -----------------------------------------------------------------------------------


async def test_splits_are_fetched_once_a_stock_not_once_a_row(data: DataLayer) -> None:
    # H16: 3 rows of 1 stock, 1 fetch; then 5 rows over two stocks.
    share(data, "ZZZE", "EUR")
    share(data, "ZZZU", "USD")
    p = broker(data)
    shown = await shown_of(data, H12, p)
    assert asked(data, "get_splits") == [("ZZZE", None)]
    write(data, shown)
    # Shown again, and worked out again before it is written: nothing more is asked.
    await shown_of(data, H12, p)
    assert asked(data, "get_splits") == [("ZZZE", None)]

    five = (
        HEAD
        + "FAKE:ZZZE,2026-02-03,buy,1,70\n"
        + "FAKE:ZZZU,2026-01-05,buy,5,10\n"
        + "FAKE:ZZZE,2026-03-03,sell,1,80\n"
        + "FAKE:ZZZU,2026-02-02,buy,5,10\n"
        + "FAKE:ZZZU,2026-03-02,sell,5,10\n"
    )
    shown = await shown_of(data, five, p)
    assert outcomes(shown) == ["add"] * 5
    assert [args[0] for args in asked(data, "get_splits")] == ["ZZZE", "ZZZU"]


async def test_a_sell_covered_by_a_split_fetched_for_the_preview_comes_in(
    data: DataLayer,
) -> None:
    assert data.fake is not None
    zzze, p = share(data, "ZZZE", "EUR"), broker(data)
    typed(data, p, zzze, "buy", JAN, 10, 50)
    file = HEAD + "FAKE:ZZZE,2026-03-02,sell,20,40\n"
    data.fake.fail("ZZZE", ProviderUnavailable("made-up words"))
    # On the splits that are stored, 10 are held: the sell of 20 is refused.
    assert outcomes(await shown_of(data, file, p)) == ["refused"]

    data.fake.set_quote("ZZZE", D("40"), "EUR")
    data.fake.set_splits("ZZZE", [Split(ex_date=FEB, ratio_from=1, ratio_to=2, source="fake")])
    shown = await shown_of(data, file, p)
    assert outcomes(shown) == ["add"] and shown.unsynced == []
    assert write(data, shown) == 1


async def test_a_stock_whose_splits_could_not_be_fetched_is_named(data: DataLayer) -> None:
    assert data.fake is not None
    share(data, "ZZZE", "EUR")
    share(data, "ZZZU", "USD")
    p = broker(data)
    data.fake.fail("ZZZE", ProviderUnavailable("made-up words"))
    file = H12 + "FAKE:ZZZU,2026-01-05,buy,5,10\n"

    shown = await shown_of(data, file, p)
    # The preview is not held up: the rows are judged on what is stored.
    assert shown.unsynced == ["FAKE:ZZZE"]
    assert outcomes(shown) == ["add"] * 4
    # It is asked for again the next time, and the one that answered is not.
    await shown_of(data, file, p)
    assert [args[0] for args in asked(data, "get_splits")] == ["ZZZE", "ZZZU", "ZZZE"]
    assert write(data, shown) == 4


async def test_a_sync_that_breaks_is_named_and_stops_nothing(
    data: DataLayer, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    share(data, "ZZZE", "EUR")
    p = broker(data)

    async def broken(ref: Any) -> Any:
        raise RuntimeError("made-up words of a row that must not be logged")

    monkeypatch.setattr(data.splits, "sync", broken)
    shown = await shown_of(data, H12, p)
    assert shown.unsynced == ["FAKE:ZZZE"] and outcomes(shown) == ["add"] * 3
    assert "RuntimeError" in caplog.text and "made-up words" not in caplog.text


# --- the portfolio a row names ----------------------------------------------------------------


async def test_a_portfolio_named_in_the_file_that_is_not_there_refuses_its_row(
    data: DataLayer,
) -> None:
    share(data, "ZZZE", "EUR")
    p, other = broker(data), broker(data, "Broker B")
    file = (
        "portfolio,symbol,date,side,quantity,price\n"
        "broker b,FAKE:ZZZE,2026-01-05,buy,20,50\n"
        "Broker C,FAKE:ZZZE,2026-01-05,buy,20,50\n"
        ",FAKE:ZZZE,2026-01-05,buy,20,50\n"
    )
    shown = await shown_of(data, file, p)
    assert outcomes(shown) == ["add", "refused", "add"]
    assert shown.lines[1].message == (
        "There is no portfolio called Broker C. Make it first, or bring this row into another."
    )
    assert write(data, shown) == 2
    assert len(stored_trades(data, other)) == len(stored_trades(data, p)) == 1
    with data.session_factory() as session:
        assert len(session.scalars(select(Portfolio)).all()) == 2


async def test_a_row_is_held_to_every_rule_of_a_typed_trade(data: DataLayer) -> None:
    share(data, "ZZZE", "EUR")
    share(data, "ZZZU", "USD")
    p = broker(data)
    file = (
        "symbol,date,side,quantity,price,fees,fee_currency\n"
        "FAKE:ZZZE,2026-01-05,buy,20,50,1,GBp\n"
        "FAKE:ZZZE,2027-01-05,buy,20,50,,\n"
        "not,a,row\n"
    )
    shown = await shown_of(data, file, p)
    assert outcomes(shown) == ["refused"] * 3
    assert "GBp is a smaller unit of GBP" in shown.lines[0].message
    assert shown.lines[0].new is not None and shown.lines[1].new is not None
    assert (shown.lines[2].new, shown.lines[2].symbol, shown.lines[2].line) == (None, "", 4)
    assert shown.lines[2].message
    # A portfolio that is not there: every row is refused, and nothing is fetched for it.
    gone = await preview(data, rows_of(H12), portfolio_id=p.id + 50, pence_in=None, locale=LOCALE)
    assert outcomes(gone) == ["refused"] * 3


# --- what follows -----------------------------------------------------------------------------


async def test_what_follows_is_once_a_stock(data: DataLayer) -> None:
    # H16: dividends brought into line 1 and followed targets 1; then 2 and 2.
    zzze, zzzu, p = share(data, "ZZZE", "EUR"), share(data, "ZZZU", "USD"), broker(data)
    with data.session_factory.begin() as session:
        user_settings.set_display_currency(session, "EUR")
    shown = await shown_of(data, H12, p)
    write(data, shown)
    assert await after_import(data, shown.instrument_ids, rates=False) == Followed(
        dividends=1, targets=1, rates=0
    )

    five = (
        HEAD
        + "FAKE:ZZZE,2026-02-03,buy,1,70\n"
        + "FAKE:ZZZU,2026-01-05,buy,5,10\n"
        + "FAKE:ZZZE,2026-03-03,sell,1,80\n"
        + "FAKE:ZZZU,2026-02-02,buy,5,10\n"
        + "FAKE:ZZZU,2026-03-02,sell,5,10\n"
    )
    shown = await shown_of(data, five, p)
    assert shown.instrument_ids == {zzze.id, zzzu.id}
    write(data, shown)
    assert await after_import(data, shown.instrument_ids, rates=False) == Followed(
        dividends=2, targets=2, rates=0
    )
    # Only the stocks something was added for are followed: here, one of the two.
    again = await shown_of(data, five + "FAKE:ZZZU,2026-03-03,buy,1,10\n", p)
    assert (again.there, again.adding, again.instrument_ids) == (5, 1, {zzzu.id})
    # No split was fetched by what follows: the previews fetched each stock's once.
    assert [args[0] for args in asked(data, "get_splits")] == ["ZZZE", "ZZZU"]


def followed_alert(data: DataLayer, stock: Instrument) -> int:
    with data.session_factory.begin() as session:
        return alerts.create_alert(
            session,
            NewAlert(
                instrument_id=stock.id,
                kind="pct_cost",
                direction="rises_to",
                threshold=D("1"),
                follow_pct=D("20"),
                after_fire="keep",
            ),
            NOW,
        ).id


@pytest.mark.parametrize(("method", "target"), [("fifo", "76"), ("average", "72")])
async def test_a_followed_alert_moves_to_the_cost_brought_in_and_is_not_armed_by_it(
    data: DataLayer, method: CostMethod, target: str
) -> None:
    # H13. FIFO: 1,900 / 30 x 1.20 = 76. Average: 60 x 1.20 = 72.
    zzze, p = share(data, "ZZZE", "EUR"), broker(data, method=method)
    alert_id = followed_alert(data, zzze)
    # Nothing is held: it waits for a cost. And it has fired, and waits to be armed.
    assert await data.follow_targets.refresh(zzze.id) == 1
    with data.session_factory.begin() as session:
        session.get_one(Alert, alert_id).armed = False
    (before,) = every_column(data)
    assert (before["target_known"], before["armed"], before["status"]) == (False, False, "active")

    shown = await shown_of(data, H12, p)
    write(data, shown)
    await after_import(data, shown.instrument_ids, rates=False)

    (after,) = every_column(data)
    assert (after["threshold"], after["target_known"]) == (D(target), True)
    changed = {name for name in after if after[name] != before[name]}
    assert changed <= {"threshold", "original_threshold", "target_known", "target_typed_at"}
    assert (after["armed"], after["status"]) == (False, "active")


async def test_no_alert_row_is_written_by_bring_in_itself(data: DataLayer) -> None:
    zzze, p = share(data, "ZZZE", "EUR"), broker(data)
    followed_alert(data, zzze)
    with data.session_factory.begin() as session:
        alerts.create_alert(
            session,
            NewAlert(instrument_id=zzze.id, kind="price", direction="rises_to", threshold=D("90")),
            NOW,
        )
    await data.follow_targets.refresh(zzze.id)
    before = every_column(data)
    assert len(before) == 2

    shown = await shown_of(data, H12, p)
    # No split is stored or reported: the preview's sync had nothing to scale.
    assert every_column(data) == before
    assert write(data, shown) == 3
    assert every_column(data) == before
    await after_import(data, shown.instrument_ids, rates=False)
    assert every_column(data) != before


async def test_rates_are_asked_for_once_a_day_and_never_more_than_four_together(
    data: DataLayer,
) -> None:
    # H17: three trades in US dollars on 5 January, 5 January and 2 February.
    assert data.fake is not None
    share(data, "ZZZU", "USD")
    p = broker(data)
    data.fake.set_historical_rate("USD", "GBP", JAN, D("0.8"))
    data.fake.set_historical_rate("USD", "GBP", FEB, D("0.79"))
    file = (
        HEAD
        + "FAKE:ZZZU,2026-01-05,buy,5,10\n"
        + "FAKE:ZZZU,2026-01-05,buy,5,11\n"
        + "FAKE:ZZZU,2026-02-02,buy,5,12\n"
    )
    shown = await shown_of(data, file, p)
    write(data, shown)

    with data.session_factory.begin() as session:
        user_settings.set_display_currency(session, "USD")
    assert (await after_import(data, shown.instrument_ids)).rates == 0
    assert asked(data, "get_historical") == []

    with data.session_factory.begin() as session:
        user_settings.set_display_currency(session, "GBP")
    assert (await after_import(data, shown.instrument_ids)).rates == 2
    assert sorted(asked(data, "get_historical"), key=str) == [
        ("USD", "GBP", JAN),
        ("USD", "GBP", FEB),
    ]


async def test_a_failed_refresh_fails_nothing_that_was_saved(
    data: DataLayer, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R-T5b.
    share(data, "ZZZE", "EUR")
    p = broker(data)
    shown = await shown_of(data, H12, p)
    assert write(data, shown) == 3

    async def broken(*_: Any) -> Any:
        raise ProviderUnavailable("made-up words")

    monkeypatch.setattr(data.follow_targets, "refresh", broken)
    monkeypatch.setattr(data.dividends, "refresh", broken)
    assert await after_import(data, shown.instrument_ids, rates=False) == Followed(
        dividends=0, targets=0, rates=0
    )
    assert len(stored_trades(data)) == 3


# --- what is shown is what is written ---------------------------------------------------------


async def test_a_preview_writes_no_trade(data: DataLayer) -> None:
    share(data, "ZZZE", "EUR")
    p = broker(data)
    shown = await shown_of(data, H12 + "FAKE:ZZZE,2026-03-03,sell,50,80\n", p)
    assert shown.adding == 3
    with data.session_factory() as session:
        assert session.scalars(select(Transaction)).all() == []


async def test_a_change_between_preview_and_bring_in_writes_nothing(data: DataLayer) -> None:
    zzze, p = share(data, "ZZZE", "EUR"), broker(data)
    shown = await shown_of(data, H12, p)
    assert shown.token == (await shown_of(data, H12, p)).token

    # A trade equal to the first row is typed in another tab.
    typed_id = typed(data, p, zzze, "buy", JAN, 20, 50)
    with pytest.raises(Changed) as changed:
        write(data, shown)
    assert isinstance(changed.value, TradeError)
    assert (changed.value.line, changed.value.outcome, changed.value.field) == (2, "there", "id")
    assert changed.value.message == (
        "Something has changed since this was shown: line 2 of the file would no longer "
        "fare as it says here. Nothing was brought in. Look at it again."
    )
    assert len(stored_trades(data)) == 1
    # Worked out again it says so, and is another preview by its token.
    again = await shown_of(data, H12, p)
    assert outcomes(again) == ["there", "add", "add"] and again.token != shown.token
    assert write(data, again) == 2
    assert len(stored_trades(data)) == 3

    # A buy that covered a sell is deleted: the sell that was to be added is refused now.
    more = await shown_of(data, HEAD + "FAKE:ZZZE,2026-03-03,sell,30,80\n", p)
    assert outcomes(more) == ["add"]
    sell_id = max(_ids(data))
    with data.session_factory.begin() as session:
        delete_trade(session, sell_id, locale=LOCALE)
        delete_trade(session, typed_id, locale=LOCALE)
    with pytest.raises(Changed) as changed:
        write(data, more)
    assert (changed.value.line, changed.value.outcome, changed.value.field) == (
        2,
        "refused",
        "quantity",
    )
    assert len(stored_trades(data)) == 1

    # A row shown as already there whose trade is gone since: not what was shown either.
    with pytest.raises(Changed) as changed:
        write(data, again)
    assert changed.value.outcome == "add"
    assert len(stored_trades(data)) == 1


def _ids(data: DataLayer) -> list[int]:
    with data.session_factory() as session:
        return [row.id for row in trades_of(session)]


async def test_the_same_file_sent_from_two_tabs_comes_in_once(data: DataLayer) -> None:
    share(data, "ZZZE", "EUR")
    p = broker(data)
    one, other = await shown_of(data, H12, p), await shown_of(data, H12, p)
    assert one.adding == other.adding == 3
    assert write(data, one) == 3
    with pytest.raises(Changed):
        write(data, other)
    assert len(stored_trades(data)) == 3


async def test_a_token_tells_what_would_be_written(data: DataLayer) -> None:
    share(data, "ZZZP", "GBP", scale=100)
    p, other = broker(data), broker(data, "Broker B")
    file = HEAD + "FAKE:ZZZP,2026-01-05,buy,20,74.2\n"
    tokens = {
        (await shown_of(data, file, p, "pence")).token,
        (await shown_of(data, file, p, "pounds")).token,
        (await shown_of(data, file, p)).token,
        (await shown_of(data, file, other, "pence")).token,
        (await shown_of(data, file.replace(",20,", ",21,"), p, "pence")).token,
    }
    assert len(tokens) == 5
    assert all(len(token) == 64 for token in tokens)


# --- what 14a asked of the service (ruling 186) --------------------------------------------


async def test_a_token_that_is_not_the_previews_writes_nothing(data: DataLayer) -> None:
    # M6: the page sends back the token it was shown with; another one is another preview.
    share(data, "ZZZE", "EUR")
    p = broker(data)
    shown = await shown_of(data, H12, p)
    with data.session_factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        with pytest.raises(NotAsShown) as refused:
            bring_in(session, shown, now=NOW, locale=LOCALE, token="0" * 64)
        session.rollback()
    assert isinstance(refused.value, TradeError)
    assert "Nothing was brought in" in refused.value.message
    assert stored_trades(data) == []
    with data.session_factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        assert len(bring_in(session, shown, now=NOW, locale=LOCALE, token=shown.token)) == 3
        session.commit()


async def test_a_row_already_there_that_says_something_else_is_found(data: DataLayer) -> None:
    # M2: equal in the six things of decision 18, and not in the rest.
    share(data, "ZZZE", "EUR")
    p = broker(data)
    head = "symbol,date,side,quantity,price,fees,note\n"
    first = head + "FAKE:ZZZE,2026-01-05,buy,20,50,1.50,first\n"
    write(data, await shown_of(data, first, p))

    async def found(file: str) -> frozenset[int]:
        shown = await shown_of(data, file, p)
        with data.session_factory() as session:
            return differing(session, shown)

    # The same in everything, also written another way: 1.5 is 1.50, EUR is the stock's own.
    assert await found(first) == frozenset()
    assert await found(first.replace("1.50", "1.5")) == frozenset()
    assert await found(first.replace("1.50", "2")) == {2}
    assert await found(first.replace("first", "second")) == {2}
    # Of two rows equal to the one stored trade, the one that says what is stored in
    # everything is the one left out, wherever it stands; the other comes in.
    both = head + "FAKE:ZZZE,2026-01-05,buy,20,50,9,other\n" + first.split("\n", 1)[1]
    shown = await shown_of(data, both, p)
    assert outcomes(shown) == ["add", "there"]
    with data.session_factory() as session:
        assert differing(session, shown) == frozenset()
    # A row that is to be added, or was refused, is never among them.
    assert await found(head + "FAKE:ZZZE,2026-01-06,buy,20,50,1,x\n") == frozenset()


async def test_of_two_equal_rows_the_one_that_says_something_else_comes_in(
    data: DataLayer,
) -> None:
    # Stored: fees 1.50. The file: fees 9 on line 2, and line 3 as the stored trade is.
    # What is stored afterwards is what the file says: 1.50 and 9, not 1.50 twice.
    share(data, "ZZZE", "EUR")
    p = broker(data)
    head = "symbol,date,side,quantity,price,fees,note\n"
    same = "FAKE:ZZZE,2026-01-05,buy,20,50,1.50,first\n"
    other = "FAKE:ZZZE,2026-01-05,buy,20,50,9,other\n"
    write(data, await shown_of(data, head + same, p))

    def fees_and_notes() -> list[tuple[Decimal, str]]:
        with data.session_factory() as session:
            return sorted((row.fees, row.note) for row in trades_of(session, p.id))

    for file in (head + other + same, head + same + other):
        shown = await shown_of(data, file, p)
        assert (shown.adding, shown.there) == (1, 1)
        (added,) = [line for line in shown.lines if line.outcome == "add"]
        assert added.new is not None and added.new.fees == D(9)
        with data.session_factory() as session:
            assert differing(session, shown) == frozenset()
    # ``bring_in`` judges the same way, so what was shown is what is written.
    assert write(data, shown) == 1
    assert fees_and_notes() == [(D("1.50"), "first"), (D(9), "other")]

    # With no row the same in everything, the first in the file is left out and told (H15).
    again = head + other.replace(",9,other", ",3,third") + other.replace(",9,other", ",4,fourth")
    shown = await shown_of(data, again, p)
    assert outcomes(shown) == ["there", "there"]
    with data.session_factory() as session:
        assert differing(session, shown) == {2, 3}
