"""What the Holdings page says: the totals, each holding's row, the gain in the currency
paid, and the allocation.

The holdings are the golden dashboard's (``tests/services/golden_dashboard.py``): every
figure here was worked out by hand there, or beside its test. Every symbol, name, price
and rate is made up.
"""

import re
from collections.abc import Iterator, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D
from typing import Any

import money_data
import pytest
import time_machine
from fastapi import FastAPI
from golden_dashboard import GoldenIds, store_golden_dashboard
from sqlalchemy.orm import Session, sessionmaker

from stocker.datalayer import DataLayer
from stocker.db.models import CorporateAction, Instrument, Portfolio
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.gains import Gain
from stocker.providers.fake import FakeProvider
from stocker.providers.registry import Credit
from stocker.services import user_settings
from stocker.services.dividends import add_manual
from stocker.services.holdings import Summary
from stocker.web.holdings_view import (
    HoldingRow,
    Names,
    Segment,
    Totals,
    allocation,
    load_names,
    paid_gains,
    price_views_of,
    rows,
    totals,
)
from stocker.web.prices import NoPrice, PriceView

NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
LOCALE = "en_GB"
FIFO = "First in, first out"
# An amount of nothing, as money is written: "£0.00", and not the end of "£1,300.00".
ZERO = re.compile(r"(?<![\d,.])0\.00")

pytestmark = pytest.mark.usefixtures("frozen")


@pytest.fixture
def frozen(app: FastAPI) -> Iterator[None]:
    """The clock stands still, once the application is up."""
    with time_machine.travel(NOW, tick=False):
        yield


def golden(db: sessionmaker[Session], fake: FakeProvider, *, usd: bool = False) -> GoldenIds:
    with db.begin() as session:
        return store_golden_dashboard(session, fake, provider="fake", usd=usd)


def portfolio(
    db: sessionmaker[Session], name: str = "Made-up account", method: Any = "fifo"
) -> int:
    with db.begin() as session:
        return money_data.portfolio(session, name, method).id


def share(
    db: sessionmaker[Session],
    ticker: str,
    currency: str = "USD",
    *,
    mic: str | None = None,
    name: str | None = None,
    scale: int = 1,
    kind: Any = "share",
) -> int:
    with db.begin() as session:
        stored = money_data.instrument(
            session, kind=kind, currency=currency, ticker=ticker, mic=mic, provider="fake"
        )
        stored.name = name or f"Made-up {ticker}"
        stored.quote_unit_scale = scale
        return stored.id


def trade(
    db: sessionmaker[Session],
    portfolio_id: int,
    instrument_id: int,
    side: Any,
    day: date,
    quantity: str,
    price: str,
    **more: Any,
) -> None:
    with db.begin() as session:
        money_data.trade(
            session,
            session.get_one(Portfolio, portfolio_id),
            session.get_one(Instrument, instrument_id),
            side,
            day,
            quantity,
            price,
            **more,
        )


def received(db: sessionmaker[Session], ids: GoldenIds, pounds: str) -> None:
    """A dividend of the euro share, received in pounds for its twenty shares."""
    with db.begin() as session:
        add_manual(
            session,
            portfolio_id=ids.a,
            instrument_id=ids.zzze,
            ex_date=date(2025, 6, 2),
            currency="GBP",
            per_share=D(pounds) / 20,
            shares_held=D("20"),
            received_total=D(pounds),
            now=NOW,
        )


async def read(
    data: DataLayer, db: sessionmaker[Session], display: str = "GBP", only: int | None = None
) -> tuple[Summary, Names]:
    summary = await data.holdings.summary(display, only)
    with db() as session:
        return summary, load_names(session, summary)


async def table(
    data: DataLayer,
    db: sessionmaker[Session],
    display: str = "GBP",
    only: int | None = None,
    *,
    paid: bool = False,
    show_sold: bool = True,
) -> list[HoldingRow]:
    summary, names = await read(data, db, display, only)
    return rows(
        summary,
        names,
        price_views_of(summary, names, data=data, locale=LOCALE),
        await paid_gains(data, summary, only) if paid else {},
        show_sold=show_sold,
        locale=LOCALE,
    )


async def block(
    data: DataLayer,
    db: sessionmaker[Session],
    display: str = "GBP",
    only: int | None = None,
    *,
    show_sold: bool = True,
) -> Totals:
    summary, names = await read(data, db, display, only)
    return totals(
        summary, names, show_sold=show_sold, credit_of=data.quotes.price_credit, locale=LOCALE
    )


# --- the totals ----------------------------------------------------------------------------


async def test_the_golden_totals_in_pounds(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    t = await block(data, db)
    assert t.worth is not None and t.cost is not None
    assert t.today is not None and t.gain is not None
    assert (t.worth.text, t.cost.text, t.cost_marks.text) == ("£3,280.00", "£2,770.00", "")
    assert (t.today.direction, t.today.money.text, t.today.percent) == ("up", "£20.60", "0.63%")
    assert (t.gain.total.direction, t.gain.total.money.text, t.gain.total.percent) == (
        "up",
        "£510.00",
        "18.41%",
    )
    assert [(p.kind, p.money.text) for p in t.gain.parts] == [
        ("price", "£582.71"),
        ("fx", "-£72.71"),
    ]
    assert t.sold is None and t.left_out == () and t.today_left_out == ()
    assert (t.dividends, t.dividends_counted, t.unconfirmed, t.credits) == (None, False, 0, ())
    assert t.dividends_part_counted is None


async def test_the_golden_totals_in_dollars_are_marked(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider, usd=True)
    t = await block(data, db, "USD")
    assert t.worth is not None and t.cost is not None and t.gain is not None
    assert (t.worth.text, t.cost.text, t.cost_marks.text, t.gain.marks.text) == (
        "US$4,325.00",
        "US$3,509.75",
        "estimated",
        "estimated",
    )
    assert (t.gain.total.money.text, t.gain.total.percent) == ("US$815.25", "23.23%")
    assert [p.money.text for p in t.gain.parts] == ["US$765.50", "US$49.75"]


async def test_each_portfolios_parts_add_up_as_printed(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    a = await block(data, db, only=ids.a)
    assert a.worth is not None and a.gain is not None and a.today is not None
    assert (a.worth.text, a.gain.total.money.text, a.gain.total.percent) == (
        "£2,380.00",
        "£415.00",
        "21.12%",
    )
    assert [p.money.text for p in a.gain.parts] == ["£437.40", "-£22.40"]
    assert (a.today.money.text, a.today.percent) == ("£5.60", "0.24%")

    b = await block(data, db, only=ids.b)
    assert b.worth is not None and b.gain is not None and b.today is not None
    assert (b.worth.text, b.gain.total.money.text, b.gain.total.percent) == (
        "£900.00",
        "£95.00",
        "11.8%",
    )
    assert [p.money.text for p in b.gain.parts] == ["£145.31", "-£50.31"]
    assert (b.today.money.text, b.today.percent) == ("£15.00", "1.69%")


async def test_with_today_missing_for_one_the_line_names_it(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    # The dollar share's source gives no previous close.
    fake_provider.set_quote("ZZZU", D("120"), "USD")
    t = await block(data, db)
    assert t.today is not None and t.worth is not None
    assert (t.today.money.text, t.today.percent, t.worth.text) == ("£5.60", "0.24%", "£3,280.00")
    assert t.today_left_out == (
        "Made-up Dollar Co in Broker B is not in today's change: "
        "its price came with no previous close.",
    )
    # It is in every other figure, so nothing else is said of it.
    assert t.left_out == ()
    its = (await table(data, db))[2]
    assert its.today is None and its.gain is not None and its.problem is None


async def test_dividends_are_a_line_of_their_own_or_a_part_of_the_gain(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    received(db, ids, "20")
    beside = await block(data, db)
    assert beside.dividends is not None and beside.gain is not None
    assert (beside.dividends.text, beside.dividends_marks.text) == ("£20.00", "")
    assert (beside.dividends_counted, beside.unconfirmed) == (False, 0)
    assert (beside.gain.total.money.text, len(beside.gain.parts)) == ("£510.00", 2)

    with db.begin() as session:
        user_settings.set_count_dividends_in_gains(session, True)
    counted = await block(data, db)
    assert counted.gain is not None and counted.dividends is not None
    assert (counted.dividends.text, counted.dividends_counted) == ("£20.00", True)
    assert counted.gain.total.money.text == "£530.00"
    assert [(p.kind, p.money.text) for p in counted.gain.parts] == [
        ("price", "£582.71"),
        ("fx", "-£72.71"),
        ("dividends", "£20.00"),
    ]
    # The row of the share that paid them has them in its gain too, and no other has.
    euro, yen, _dollar = await table(data, db)
    assert euro.gain is not None and yen.gain is not None
    assert (euro.gain.total.money.text, len(euro.gain.parts)) == ("£240.00", 3)
    assert (yen.gain.total.money.text, len(yen.gain.parts)) == ("£195.00", 2)


async def test_the_totals_carry_the_credit_their_prices_ask_for(
    data: DataLayer,
    db: sessionmaker[Session],
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    golden(db, fake_provider)
    summary, names = await read(data, db)
    asks_for_none = totals(
        summary, names, show_sold=True, credit_of=data.quotes.price_credit, locale=LOCALE
    )
    assert asks_for_none.credits == ()

    credit = Credit("Prices by Made-up Data", "https://made-up.example/", "beside_prices")
    spec = replace(data.registry.get("fake"), credit=credit)
    monkeypatch.setattr(data.registry, "get", lambda provider_id: spec)
    credited = totals(
        summary, names, show_sold=True, credit_of=data.quotes.price_credit, locale=LOCALE
    )
    # Three prices from one source: its credit once.
    assert credited.credits == (credit,)


# --- each holding's row --------------------------------------------------------------------


async def test_the_golden_rows(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    euro, yen, dollar = await table(data, db)

    assert (euro.portfolio_id, euro.instrument_id, euro.held) == (ids.a, ids.zzze, True)
    assert (euro.portfolio, euro.name, euro.ticker, euro.url) == (
        "Broker A",
        "Made-up Euro Co",
        "ZZZE",
        f"/stocks/{ids.zzze}",
    )
    assert euro.quantity == "20"
    # What was paid, in the currency of the gain, so that value less cost is the gain.
    assert euro.cost is not None and euro.value is not None
    assert (euro.cost.text, euro.cost_marks.text, euro.value.text) == ("£860.00", "", "£1,080.00")
    assert euro.cost_line == f"€1,000.00, €50.00 each, {FIFO}"
    assert euro.each == ("€50.00", "€50.00")
    assert isinstance(euro.price, PriceView)
    assert (euro.price.own, euro.price.converted) == ("€60.00", "£54.00")
    assert euro.today is not None and euro.gain is not None
    assert (euro.today.direction, euro.today.money.text, euro.today.percent) == (
        "up",
        "£10.80",
        "1.01%",
    )
    assert (euro.gain.total.money.text, euro.gain.total.percent) == ("£220.00", "25.58%")
    assert [p.money.text for p in euro.gain.parts] == ["£180.00", "£40.00"]
    assert (euro.sold, euro.problem, euro.paid_gain, euro.paid_gain_note) == (
        None,
        None,
        None,
        None,
    )

    assert yen.cost is not None and yen.today is not None and yen.gain is not None
    assert (yen.quantity, yen.cost.text) == ("100", "£1,105.00")
    assert yen.cost_line == f"JP¥200,500, JP¥2,005 each, {FIFO}"
    assert (yen.today.direction, yen.today.money.text) == ("down", "£5.20")
    assert [p.money.text for p in yen.gain.parts] == ["£257.40", "-£62.40"]

    assert dollar.cost is not None and dollar.gain is not None
    assert (dollar.portfolio, dollar.cost.text) == ("Broker B", "£805.00")
    assert dollar.cost_line == "US$1,006.25, US$100.625 each, Average cost"
    assert dollar.gain.total.money.text == "£95.00"


async def test_in_the_stocks_own_currency_the_cost_is_said_once(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    summary, names = await read(data, db, "EUR", ids.a)
    euro = rows(
        summary, names, price_views_of(summary, names, data=data, locale=LOCALE), {}, locale=LOCALE
    )[0]
    assert euro.cost is not None and euro.gain is not None
    assert (euro.cost.text, euro.cost_line) == ("€1,000.00", f"€50.00 each, {FIFO}")
    assert (euro.gain.total.money.text, euro.gain.parts) == ("€200.00", ())
    assert isinstance(euro.price, PriceView) and euro.price.converted is None


async def test_the_weights_and_the_donut_add_to_a_hundred(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    summary, names = await read(data, db)
    assert [row.weight for row in await table(data, db)] == ["32.9%", "39.6%", "27.5%"]

    by_currency = allocation(summary, names, "currency", data.exchanges, locale=LOCALE)
    assert [(s.name, s.share) for s in by_currency] == [
        ("JPY", "39.6%"),
        ("EUR", "32.9%"),
        ("USD", "27.5%"),
    ]
    assert [s.value.text for s in by_currency] == ["£1,300.00", "£1,080.00", "£900.00"]
    assert [s.tone for s in by_currency] == [0, 1, 2]

    by_market = allocation(summary, names, "market", data.exchanges, locale=LOCALE)
    assert [(s.name, s.share) for s in by_market] == [
        ("Tokyo Stock Exchange", "39.6%"),
        ("Xetra", "32.9%"),
        ("New York Stock Exchange", "27.5%"),
    ]


def lengths(segments: list[Segment]) -> list[D]:
    """How far round the circle each segment's place goes, from where it starts."""
    return [D(s.dash.split()[0]) + D(s.dash.split()[1]) for s in segments]


async def test_the_donut_goes_once_round_a_circle_of_a_hundred(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    summary, names = await read(data, db)
    segments = allocation(summary, names, "currency", data.exchanges, locale=LOCALE)
    # Each stroke and the rest of the circle after it: a hundred, whatever its length.
    assert lengths(segments) == [D(100), D(100), D(100)]
    drawn = [D(s.dash.split()[0]) for s in segments]
    starts = [-D(s.offset) for s in segments]
    # 1300, 1080 and 900 of 3280: each begins where the one before it ended.
    assert starts == [D("0"), D("39.634"), D("72.561")]
    # A little is left bare after each, so that two steps of ink do not run together.
    assert drawn == [D("39.134"), D("32.427"), D("26.939")]


async def test_one_group_is_the_whole_circle(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    summary, names = await read(data, db, "GBP", ids.b)
    (whole,) = allocation(summary, names, "currency", data.exchanges, locale=LOCALE)
    assert (whole.name, whole.share, whole.dash, whole.offset) == ("USD", "100%", "100 0", "0")


MARKETS = ("XNYS", "XNAS", "XLON", "XPAR", "XAMS", "XMIL", "XSWX", "XTSE")


def many_markets(db: sessionmaker[Session], fake: FakeProvider, count: int) -> None:
    """One share on each of ``count`` exchanges, all in pounds: worth 800, 700, 600..."""
    account = portfolio(db)
    for at, mic in enumerate(MARKETS[:count]):
        ticker = f"ZZM{at}"
        one = share(db, ticker, "GBP", mic=mic)
        trade(db, account, one, "buy", date(2024, 1, 10), "10", "5")
        fake.set_quote(ticker, D(80 - 10 * at), "GBP")


async def test_more_than_six_markets_are_grouped_as_others(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    many_markets(db, fake_provider, 8)
    summary, names = await read(data, db)
    segments = allocation(summary, names, "market", data.exchanges, locale=LOCALE)
    # 800, 700, 600, 500 and 400 of 3,600, and the three smallest together: 600.
    assert [(s.name, s.value.text, s.share) for s in segments] == [
        ("New York Stock Exchange", "£800.00", "22.2%"),
        ("Nasdaq", "£700.00", "19.4%"),
        ("London Stock Exchange", "£600.00", "16.7%"),
        ("Euronext Paris", "£500.00", "13.9%"),
        ("Euronext Amsterdam", "£400.00", "11.1%"),
        ("Others", "£600.00", "16.7%"),
    ]
    assert [s.tone for s in segments] == [0, 1, 2, 3, 4, 5]


async def test_six_markets_are_each_shown(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    many_markets(db, fake_provider, 6)
    summary, names = await read(data, db)
    segments = allocation(summary, names, "market", data.exchanges, locale=LOCALE)
    assert [s.name for s in segments][-2:] == ["Euronext Amsterdam", "Borsa Italiana"]
    assert len(segments) == 6


async def test_a_coin_and_a_share_on_no_exchange_have_their_own_groups(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    account = portfolio(db)
    for ticker, kind, mic, price in (
        ("ZZC-GBP", "crypto", None, "30"),
        ("ZZZN", "share", None, "20"),
        ("ZZZQ", "share", "XZZZ", "10"),
    ):
        one = share(db, ticker, "GBP", mic=mic, kind=kind)
        trade(db, account, one, "buy", date(2024, 1, 10), "1", "5")
        fake_provider.set_quote(ticker, D(price), "GBP")
    summary, names = await read(data, db)
    segments = allocation(summary, names, "market", data.exchanges, locale=LOCALE)
    # An exchange the table does not know is no exchange that can be named.
    assert [(s.name, s.value.text, s.share) for s in segments] == [
        ("Crypto", "£30.00", "50%"),
        ("No exchange", "£30.00", "50%"),
    ]


async def test_a_holding_with_no_price_is_left_out_and_named(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    fake_provider.fail("ZZZU", ProviderUnavailable("down"))
    summary, names = await read(data, db)
    t = totals(summary, names, show_sold=True, credit_of=data.quotes.price_credit, locale=LOCALE)
    table_ = await table(data, db)
    dollar = table_[2]
    assert t.worth is not None and t.worth.text == "£2,380.00"
    assert isinstance(dollar.price, NoPrice)
    assert (dollar.value, dollar.today, dollar.gain, dollar.weight) == (None, None, None, None)
    # What is known of it is still there: how many, and what they cost in its own currency.
    assert dollar.cost is not None
    assert (dollar.quantity, dollar.cost.text) == ("10", "US$1,006.25")
    assert dollar.cost_line == "US$100.625 each, Average cost"
    (sentence,) = t.left_out
    assert sentence == dollar.problem
    assert sentence == (
        "Made-up Dollar Co in Broker B is left out of the gain since you bought. "
        "No price could be had for it just now. It is not in today's change either."
    )
    # The others share the whole between them, and the donut has no dollar in it.
    assert [row.weight for row in table_] == ["45.4%", "54.6%", None]
    segments = allocation(summary, names, "currency", data.exchanges, locale=LOCALE)
    assert [s.name for s in segments] == ["JPY", "EUR"]
    assert not ZERO.search(repr((t, table_, segments)))


async def test_a_holding_with_its_value_alone_keeps_the_row_and_the_total_does_not_count_it(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    # What a euro and a yen buy of dollars now, and not what they bought when traded.
    fake_provider.set_rate("EUR", "USD", D("1.25"))
    fake_provider.set_rate("JPY", "USD", D("0.0065"))
    summary, names = await read(data, db, "USD")
    t = totals(summary, names, show_sold=True, credit_of=data.quotes.price_credit, locale=LOCALE)
    euro, yen, dollar = await table(data, db, "USD")

    # The total is of the one holding whose gain is whole.
    assert t.worth is not None and t.cost is not None and t.gain is not None
    assert (t.worth.text, t.cost.text) == ("US$1,200.00", "US$1,006.25")
    assert dollar.value is not None and dollar.value.text == "US$1,200.00"
    assert dollar.weight == "100%"

    assert euro.value is not None and euro.cost is not None
    assert (euro.value.text, euro.cost.text) == ("US$1,500.00", "€1,000.00")
    assert euro.cost_line == f"€50.00 each, {FIFO}"
    assert (euro.gain, euro.today, euro.weight) == (None, None, None)
    assert isinstance(euro.price, PriceView) and euro.price.converted == "US$75.00"
    assert euro.problem is not None
    assert "Made-up Euro Co in Broker A is left out of the gain since you bought." in euro.problem
    assert "for 10 Jan 2024" in euro.problem
    assert "It is worth US$1,500.00 at today's price, which is not in the total." in euro.problem
    assert euro.problem.endswith("It is not in today's change either.")
    assert t.left_out == (euro.problem, yen.problem)
    # Today is of the holdings that are in the total, and so is the allocation.
    assert t.today is not None and t.today.money.text == "US$20.00"
    segments = allocation(summary, names, "currency", data.exchanges, locale=LOCALE)
    assert [(s.name, s.share) for s in segments] == [("USD", "100%")]


async def test_a_total_no_holding_contributes_to_is_not_shown(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    fake_provider.fail_all(ProviderUnavailable("down"))
    summary, names = await read(data, db)
    t = totals(summary, names, show_sold=True, credit_of=data.quotes.price_credit, locale=LOCALE)
    assert (t.worth, t.cost, t.today, t.gain, t.sold, t.dividends) == (
        None,
        None,
        None,
        None,
        None,
        None,
    )
    assert len(t.left_out) == 3 and t.today_left_out == ()
    table_ = await table(data, db)
    assert [row.quantity for row in table_] == ["20", "100", "10"]
    assert all(row.value is None and row.weight is None for row in table_)
    assert allocation(summary, names, "market", data.exchanges, locale=LOCALE) == []
    assert not ZERO.search(repr((t, table_)))


async def test_an_oversold_holding_keeps_its_row_and_says_why(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    account = portfolio(db)
    one = share(db, "ZZZO")
    trade(db, account, one, "buy", date(2024, 1, 10), "10", "100")
    with db.begin() as session:
        split = money_data.stored_split(
            session, session.get_one(Instrument, one), date(2024, 2, 1), 1, 2
        )
        split_id = split.id
    trade(db, account, one, "sell", date(2024, 3, 1), "20", "60")
    with db.begin() as session:
        # The split the sell counted on is now to be ignored: ten are held, twenty sold.
        session.get_one(CorporateAction, split_id).status = "ignored"
    fake_provider.set_quote("ZZZO", D("70"))

    (row,) = await table(data, db, "USD")
    # Among what is held: nothing says it is not, and it wants looking at.
    assert row.held and row.quantity is None and row.price is None
    assert (row.cost, row.cost_line, row.value, row.gain, row.sold) == (
        None,
        None,
        None,
        None,
        None,
    )
    assert row.problem is not None
    assert row.problem.startswith("Made-up ZZZO in Made-up account is left out of both totals.")
    t = await block(data, db, "USD")
    assert t.worth is None and t.left_out == (row.problem,)


# --- the gain in the currency paid ---------------------------------------------------------


async def test_the_gain_in_the_currency_paid(
    data: DataLayer,
    db: sessionmaker[Session],
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = golden(db, fake_provider, usd=True)
    summary, names = await read(data, db, "USD")
    asked: list[tuple[str, int | None]] = []
    summary_of = data.holdings.summary

    async def counting(display: str, portfolio_id: int | None = None, **more: Any) -> Summary:
        asked.append((display, portfolio_id))
        return await summary_of(display, portfolio_id, **more)

    monkeypatch.setattr(data.holdings, "summary", counting)
    paid = await paid_gains(data, summary, None)
    # All three were paid in pounds: the holdings are worked out in pounds once.
    assert asked == [("GBP", None)]
    assert set(paid) == {(ids.a, ids.zzze), (ids.a, ids.zzzj), (ids.b, ids.zzzu)}
    assert all(isinstance(gain, Gain) for gain in paid.values())

    euro, _yen, dollar = rows(
        summary,
        names,
        price_views_of(summary, names, data=data, locale=LOCALE),
        paid,
        locale=LOCALE,
    )
    # In dollars, as everything on the page is, and estimated.
    assert euro.gain is not None and euro.paid_gain is not None
    assert (euro.gain.total.money.text, euro.gain.marks.text) == ("US$400.00", "estimated")
    # In the pounds it was paid in: what the golden file has, with nothing estimated.
    assert (euro.paid_gain.total.money.text, euro.paid_gain.total.percent) == ("£220.00", "25.58%")
    assert [p.money.text for p in euro.paid_gain.parts] == ["£180.00", "£40.00"]
    assert (euro.paid_gain.marks.text, euro.paid_gain_note) == ("", None)
    # Quoted in dollars and paid in pounds.
    assert dollar.paid_gain is not None
    assert dollar.paid_gain.total.money.text == "£95.00"
    assert [p.money.text for p in dollar.paid_gain.parts] == ["£145.31", "-£50.31"]


async def test_a_holding_paid_in_the_display_currency_has_no_second_gain(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    summary, _names = await read(data, db)
    fake_provider.calls.clear()
    # Paid in pounds and shown in pounds: the gain is the one already there.
    assert await paid_gains(data, summary, None) == {}
    assert fake_provider.calls == []
    assert all(
        row.paid_gain is None and row.paid_gain_note is None for row in await table(data, db)
    )


async def test_a_holding_paid_in_two_currencies_says_so(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    # Ten more of the euro share, paid in euros.
    trade(db, ids.a, ids.zzze, "buy", date(2024, 1, 10), "10", "50")
    fake_provider.set_historical_rate("EUR", "GBP", date(2024, 1, 10), D("0.86"))
    euro, yen, _dollar = await table(data, db, paid=True)
    assert euro.quantity == "30"
    assert (euro.paid_gain, euro.paid_gain_note) == (None, "Paid in more than one currency.")
    assert (yen.paid_gain, yen.paid_gain_note) == (None, None)


async def test_a_gain_in_the_currency_paid_that_cannot_be_worked_out_says_so(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    account = portfolio(db)
    one = share(db, "ZZZK", "USD")
    # Paid in euros, at a rate nobody typed and no source has.
    trade(db, account, one, "buy", date(2024, 1, 10), "10", "100", paid_currency="EUR")
    fake_provider.set_quote("ZZZK", D("120"), "USD")
    (row,) = await table(data, db, "USD", paid=True)
    assert row.gain is not None and row.gain.total.money.text == "US$200.00"
    assert (row.paid_gain, row.paid_gain_note) == (None, "It could not be worked out in EUR.")


async def test_only_what_is_held_has_a_gain_in_the_currency_paid(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider, usd=True)
    trade(
        db,
        ids.b,
        ids.zzzu,
        "sell",
        date(2025, 12, 1),
        "10",
        "120",
        paid_currency="GBP",
        paid_total=D("900"),
    )
    summary, _names = await read(data, db, "USD")
    paid = await paid_gains(data, summary, None)
    assert set(paid) == {(ids.a, ids.zzze), (ids.a, ids.zzzj)}


# --- what was sold -------------------------------------------------------------------------


def sold_and_held(db: sessionmaker[Session], fake: FakeProvider) -> tuple[int, int]:
    """The golden A5 with what was left of it sold too, and the golden B7: six still held."""
    account = portfolio(db)
    gone = share(db, "ZZZA", name="Made-up All Sold")
    for side, day, quantity, price, more in (
        ("buy", date(2024, 1, 10), "10", "10", {}),
        ("buy", date(2024, 2, 10), "10", "20", {}),
        ("sell", date(2024, 3, 10), "5", "30", {}),
        ("sell", date(2024, 4, 10), "10", "40", {"fees": D("10")}),
        # The five left, bought at 20, for 50 each: 150 more than they cost.
        ("sell", date(2024, 5, 10), "5", "50", {}),
    ):
        trade(db, account, gone, side, day, quantity, price, **more)
    kept = share(db, "ZZZH", name="Made-up Part Sold")
    trade(
        db, account, kept, "buy", date(2024, 1, 10), "10", "100",
        paid_currency="GBP", paid_total=D("800"),
    )  # fmt: skip
    trade(
        db, account, kept, "sell", date(2024, 6, 10), "4", "150",
        paid_currency="GBP", paid_total=D("500"),
    )  # fmt: skip
    fake.set_quote("ZZZH", D("150"), "USD")
    return gone, kept


async def test_sold_out_holdings_come_last_with_what_they_made(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    gone, kept = sold_and_held(db, fake_provider)
    fake_provider.calls.clear()
    first, last = await table(data, db, "USD")
    # By ticker the one all sold would come first: what is held does.
    assert (first.instrument_id, first.held, last.instrument_id, last.held) == (
        kept,
        True,
        gone,
        False,
    )
    assert first.sold is not None and first.gain is not None
    # Four of ten sold at 150, bought at 100.
    assert (first.quantity, first.sold.total.money.text) == ("6", "US$200.00")
    assert last.sold is not None
    # 340 by first in, first out, and the 150 of the last five.
    assert (last.sold.total.direction, last.sold.total.money.text) == ("up", "US$490.00")
    assert (last.quantity, last.price, last.value, last.cost, last.cost_line) == (
        "0",
        None,
        None,
        None,
        None,
    )
    assert (last.today, last.gain, last.weight, last.problem) == (None, None, None, None)
    # No price was asked for of what is not held.
    assert [call for call in fake_provider.calls if call[0] == "get_quotes"] == [
        ("get_quotes", ("ZZZH",))
    ]

    t = await block(data, db, "USD")
    assert t.sold is not None and t.worth is not None
    assert (t.sold.total.money.text, t.worth.text) == ("US$690.00", "US$900.00")


async def test_the_sold_line_can_be_hidden(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    sold_and_held(db, fake_provider)
    t = await block(data, db, "USD", show_sold=False)
    assert t.sold is None and t.worth is not None
    first, last = await table(data, db, "USD", show_sold=False)
    # The rows stay, the one all sold among them: only the figure is gone.
    assert (first.sold, last.sold, last.held) == (None, None, False)


async def test_a_portfolio_with_everything_sold_still_says_what_that_made(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    account = portfolio(db)
    gone = share(db, "ZZZA")
    trade(db, account, gone, "buy", date(2024, 1, 10), "10", "10")
    trade(db, account, gone, "sell", date(2024, 3, 10), "10", "30")
    t = await block(data, db, "USD")
    # Nothing is held, so nothing is worth anything: what was sold is still said.
    assert (t.worth, t.cost, t.today, t.gain) == (None, None, None, None)
    assert t.sold is not None and t.sold.total.money.text == "US$200.00"


# --- a cost per share ----------------------------------------------------------------------


async def test_the_per_share_cost_is_cut_for_reading(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    account = portfolio(db)
    one = share(db, "ZZZT")
    # The golden A1: twenty at 200, then five for one and three for one.
    trade(db, account, one, "buy", date(2016, 3, 1), "20", "200")
    with db.begin() as session:
        stored = session.get_one(Instrument, one)
        money_data.stored_split(session, stored, date(2020, 8, 31), 1, 5)
        money_data.stored_split(session, stored, date(2022, 8, 25), 1, 3)
    fake_provider.set_quote("ZZZT", D("20"), "USD")
    (row,) = await table(data, db, "USD")
    assert row.cost is not None
    assert (row.quantity, row.cost.text) == ("300", "US$4,000.00")
    # 4,000 over 300 has no last digit: four places to read, eighteen held.
    assert row.each == ("US$13.3333", "US$13.333333333333333333")
    assert row.cost_line == f"US$13.3333 each, {FIFO}"
    assert row.cost_line_in_full == f"US$13.333333333333333333 each, {FIFO}"


async def test_a_pence_share_is_in_pence_a_share_and_in_pounds_in_all(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    account = portfolio(db)
    pence = share(db, "ZZZP", "GBP", mic="XLON", scale=100, name="Made-up Pence plc")
    trade(db, account, pence, "buy", date(2024, 1, 10), "2500", "0.7664")
    fake_provider.set_quote("ZZZP", D("0.742"), "GBP", prev_close=D("0.738"))

    row = (await table(data, db))[3]
    assert row.instrument_id == pence and isinstance(row.price, PriceView)
    # A price per share as its market quotes it.
    assert (row.price.own, row.price.converted, row.price.same_money) == ("74.2p", "£0.742", True)
    assert row.price.change is not None and row.price.change.money.text == "0.4p"
    assert row.each == ("76.64p", "76.64p")
    assert row.cost_line == f"76.64p each, {FIFO}"
    # And every total in pounds.
    assert row.cost is not None and row.value is not None
    assert row.today is not None and row.gain is not None
    assert (row.cost.text, row.value.text) == ("£1,916.00", "£1,855.00")
    assert (row.today.direction, row.today.money.text) == ("up", "£10.00")
    assert (row.gain.total.direction, row.gain.total.money.text) == ("down", "£61.00")
    t = await block(data, db)
    assert t.worth is not None and t.cost is not None
    assert (t.worth.text, t.cost.text) == ("£5,135.00", "£4,686.00")


# --- what the page is told of names --------------------------------------------------------


async def test_the_names_are_those_the_summary_needs(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    summary, names = await read(data, db, "GBP", ids.b)
    portfolios: Mapping[int, str] = names.portfolios
    assert portfolios == {ids.a: "Broker A", ids.b: "Broker B"}
    assert {number: stock.ticker for number, stock in names.instruments.items()} == {
        ids.zzzu: "ZZZU"
    }
    assert summary.holdings[0].instrument_id == ids.zzzu


# --- how much of the dividends is in the gains shown ---------------------------------------


async def test_dividends_of_a_hidden_sold_line_are_not_said_to_be_counted_above(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    received(db, ids, "20")
    # The dollar share paid 12 pounds, and is then all sold.
    with db.begin() as session:
        add_manual(
            session,
            portfolio_id=ids.b,
            instrument_id=ids.zzzu,
            ex_date=date(2025, 6, 2),
            currency="GBP",
            per_share=D("1.2"),
            shares_held=D("10"),
            received_total=D("12"),
            now=NOW,
        )
        user_settings.set_count_dividends_in_gains(session, True)
    trade(
        db, ids.b, ids.zzzu, "sell", date(2025, 12, 1), "10", "120",
        paid_currency="GBP", paid_total=D("900"),
    )  # fmt: skip

    shown = await block(data, db)
    assert shown.dividends is not None and shown.sold is not None
    # 20 in the gain on what is held and 12 in the gain on what was sold: all 32.
    assert (shown.dividends.text, shown.dividends_counted) == ("£32.00", True)
    assert shown.dividends_part_counted is None

    hidden = await block(data, db, show_sold=False)
    assert hidden.dividends is not None and hidden.sold is None
    assert (hidden.dividends.text, hidden.dividends_counted) == ("£32.00", False)
    # Only the 20 are in a line that is there to read.
    assert hidden.dividends_part_counted is not None
    assert hidden.dividends_part_counted.text == "£20.00"


async def test_with_no_gain_shown_no_dividend_is_said_to_be_counted_above(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    received(db, ids, "20")
    with db.begin() as session:
        user_settings.set_count_dividends_in_gains(session, True)
    fake_provider.fail_all(ProviderUnavailable("down"))
    t = await block(data, db)
    assert t.worth is None and t.gain is None and t.dividends is not None
    assert (t.dividends.text, t.dividends_counted, t.dividends_part_counted) == (
        "£20.00",
        False,
        None,
    )


async def test_a_holding_left_out_keeps_its_dividends_out_of_what_is_counted_above(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    received(db, ids, "20")
    with db.begin() as session:
        user_settings.set_count_dividends_in_gains(session, True)
    # The share that paid them has no price: it is in neither gain.
    fake_provider.fail("ZZZE", ProviderUnavailable("down"))
    t = await block(data, db)
    assert t.gain is not None and t.dividends is not None
    assert len(t.gain.parts) == 2
    assert (t.dividends.text, t.dividends_counted, t.dividends_part_counted) == (
        "£20.00",
        False,
        None,
    )


async def test_each_cost_carries_its_own_mark(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    summary, names = await read(data, db)
    euro = summary.holdings[0]
    assert euro.cost_in_quote is not None and euro.gain is not None
    # What it cost in euros went through a rate of the past; what was paid in pounds
    # was typed, and did not. No trade the checks let through comes to this alone, so
    # the holding is made so here.
    marked = replace(euro, cost_in_quote=replace(euro.cost_in_quote, estimated=True))
    prices = price_views_of(summary, names, data=data, locale=LOCALE)

    with_gain = replace(summary, holdings=(marked, *summary.holdings[1:]))
    row = rows(with_gain, names, prices, {}, locale=LOCALE)[0]
    assert row.cost is not None
    # The mark is on the amount it is of, and not on the cost in pounds.
    assert (row.cost.text, row.cost_marks.text) == ("£860.00", "")
    assert row.cost_line == f"€1,000.00 (estimated), €50.00 each, {FIFO}"
    assert row.cost_line_in_full == row.cost_line

    without = replace(summary, holdings=(replace(marked, gain=None), *summary.holdings[1:]))
    row = rows(without, names, prices, {}, locale=LOCALE)[0]
    assert row.cost is not None
    # With no gain the cost shown is the one in euros, and the mark is on it.
    assert (row.cost.text, row.cost_marks.text) == ("€1,000.00", "estimated")
    assert row.cost_line == f"€50.00 each, {FIFO}"
