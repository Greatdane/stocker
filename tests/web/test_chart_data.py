"""What a stock's chart is drawn from: the points, your trades, your cost, the alerts.

The clock stands at 15:00 UTC on Friday 2 January 2026. Every symbol is made up.
"""

import re
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
import time_machine
from fastapi import FastAPI
from sqlalchemy.orm import Session, sessionmaker

from stocker.datalayer import DataLayer
from stocker.db.models import Alert, CorporateAction, Instrument, Transaction
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.gains import Amount
from stocker.domain.types import Bar, BarSeries, Interval
from stocker.providers.fake import FakeProvider
from stocker.services import portfolios, user_settings
from stocker.services.holdings import Holding
from stocker.web.alert_view import label
from stocker.web.chart_data import (
    RANGES,
    Line,
    chart_data,
    chart_title,
    cost_per_share,
    thin,
)
from stocker.web.pages import STATIC_DIR

NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
TODAY = NOW.date()
CHART_JS = STATIC_DIR / "js" / "chart.js"

AddStock = Callable[..., Instrument]

pytestmark = pytest.mark.usefixtures("frozen")


@pytest.fixture
def frozen(app: FastAPI) -> Iterator[None]:
    """The clock stands still, once the application is up."""
    with time_machine.travel(NOW, tick=False):
        yield


def bar(
    day: date | datetime,
    close: str,
    *,
    open_: str | None = None,
    high: str | None = None,
    low: str | None = None,
    volume: int | None = 100,
) -> Bar:
    ts = day if isinstance(day, datetime) else datetime(day.year, day.month, day.day, tzinfo=UTC)
    return Bar(
        ts=ts,
        open=D(open_ or close),
        high=D(high or close),
        low=D(low or close),
        close=D(close),
        volume=volume,
    )


def serve(
    provider: FakeProvider,
    symbol: str,
    bars: list[Bar],
    *,
    currency: str = "EUR",
    interval: Interval = "1d",
    adjusted_through: date = TODAY,
) -> None:
    provider.set_history(
        symbol,
        BarSeries(
            symbol=symbol,
            interval=interval,
            currency=currency,
            bars=tuple(bars),
            adjusted_through=adjusted_through,
            source="fake",
        ),
    )


def show_in(db: sessionmaker[Session], display: str) -> None:
    with db.begin() as session:
        user_settings.set_display_currency(session, display)


def trade(
    db: sessionmaker[Session],
    instrument: Instrument,
    side: str,
    day: date,
    quantity: str,
    price: str,
    *,
    portfolio: str = "Made-up account",
    method: Any = "fifo",
    fees: str = "0",
) -> int:
    with db.begin() as session:
        found = portfolios.find_portfolio(session, portfolio) or portfolios.create_portfolio(
            session, portfolio, cost_method=method, now=NOW
        )
        session.add(
            Transaction(
                user_id=1,
                portfolio_id=found.id,
                instrument_id=instrument.id,
                side=side,
                trade_date=day,
                quantity=D(quantity),
                price=D(price),
                fees=D(fees),
                fee_currency=instrument.quote_currency,
                paid_currency=instrument.quote_currency,
                created_at=NOW,
            )
        )
        return found.id


def split(db: sessionmaker[Session], instrument: Instrument, day: date, to: int) -> None:
    with db.begin() as session:
        session.add(
            CorporateAction(
                instrument_id=instrument.id,
                type="split",
                ex_date=day,
                ratio_from=1,
                ratio_to=to,
                source="fake",
                status="applied",
                detected_at=NOW,
            )
        )


def alert(
    db: sessionmaker[Session],
    instrument: Instrument,
    direction: str,
    threshold: str,
    status: str = "active",
) -> None:
    with db.begin() as session:
        session.add(
            Alert(
                user_id=1,
                instrument_id=instrument.id,
                direction=direction,
                threshold=D(threshold),
                original_threshold=D(threshold),
                status=status,
                created_at=NOW,
            )
        )


# The last days of 2025 the made-up exchange traded on, and the first of 2026.
DAYS = [
    date(2025, 12, 22),
    date(2025, 12, 23),
    date(2025, 12, 29),
    date(2025, 12, 30),
    date(2026, 1, 2),
]


def a_month(last: str = "69.36") -> list[Bar]:
    closes = ["60", "61", "62", "63", last]
    return [bar(day, close) for day, close in zip(DAYS, closes, strict=True)]


# --- the ranges ----------------------------------------------------------------------------


def test_the_ranges_are_the_eight_of_the_design() -> None:
    assert RANGES == ("1D", "5D", "1M", "6M", "YTD", "1Y", "5Y", "MAX")


async def test_six_months_of_daily_bars_with_labels_in_both_currencies(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_rate("EUR", "GBP", D("0.838"))
    vow = add_stock("ZZZV.DE", "Made-up Wagen AG")
    # The day before the six months begin, the day they begin, and days since.
    serve(
        fake_provider,
        "ZZZV.DE",
        [bar(date(2025, 7, 1), "50"), bar(date(2025, 7, 2), "64.20"), *a_month()],
    )
    d = await chart_data(data, vow, "6M", "GBP", locale="en_GB")
    assert d.range == "6M"
    assert [p.t for p in d.points] == ["2025-07-02", *(day.isoformat() for day in DAYS)]
    assert d.points[0].label == "2 Jul 2025 · €64.20 ≈ £53.80"
    assert d.points[-1].label == "2 Jan 2026 · €69.36 ≈ £58.12" and d.points[-1].c == "69.36"
    assert d.points[-1].v == 100
    assert d.empty is None and d.compared is None
    assert d.title == "Price chart of Made-up Wagen AG over the last 6 months"
    assert d.summary == "From €64.20 on 2 Jul 2025 to €69.36 on 2 Jan 2026."


async def test_a_label_has_one_price_when_the_display_currency_is_the_stocks_own(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    serve(fake_provider, "ZZZV.DE", a_month())
    d = await chart_data(data, vow, "1M", "EUR", locale="en_GB")
    assert d.points[-1].label == "2 Jan 2026 · €69.36"


async def test_a_label_has_one_price_when_there_is_no_rate(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    swiss = add_stock("ZZZN", currency="CHF")
    serve(fake_provider, "ZZZN", a_month(), currency="CHF")
    d = await chart_data(data, swiss, "1M", "GBP", locale="en_GB")
    assert d.points[-1].label == "2 Jan 2026 · CHF69.36"


async def test_the_direction_is_the_last_close_against_the_first(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    serve(fake_provider, "ZZZV.DE", a_month())
    assert (await chart_data(data, vow, "1M", "EUR", locale="en_GB")).direction == "up"
    await data.history.discard(vow.id)
    serve(fake_provider, "ZZZV.DE", a_month(last="59.99"))
    assert (await chart_data(data, vow, "1M", "EUR", locale="en_GB")).direction == "down"
    await data.history.discard(vow.id)
    serve(fake_provider, "ZZZV.DE", a_month(last="60"))
    assert (await chart_data(data, vow, "1M", "EUR", locale="en_GB")).direction == "flat"


async def test_a_month_a_year_and_the_year_so_far_begin_where_they_say(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    days = [
        date(2025, 1, 1),
        date(2025, 1, 2),
        date(2025, 12, 1),
        date(2025, 12, 2),
        date(2025, 12, 31),
        date(2026, 1, 1),
        date(2026, 1, 2),
    ]
    serve(fake_provider, "ZZZV.DE", [bar(day, "10") for day in days])

    async def first(range_: Any) -> str:
        return (await chart_data(data, vow, range_, "EUR", locale="en_GB")).points[0].t

    assert await first("1M") == "2025-12-02"
    assert await first("1Y") == "2025-01-02"
    assert await first("YTD") == "2026-01-01"


async def test_the_year_so_far_begins_on_the_first_of_january_at_the_exchange(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    # In New York it is still 2026 while UTC is already in 2027.
    stock = add_stock("ZZZN", currency="USD", mic="XNYS")
    serve(
        fake_provider,
        "ZZZN",
        [bar(date(2025, 12, 31), "8"), bar(date(2026, 1, 2), "9"), bar(date(2026, 12, 31), "10")],
        currency="USD",
    )
    with time_machine.travel(datetime(2027, 1, 1, 2, 0, tzinfo=UTC), tick=False):
        d = await chart_data(data, stock, "YTD", "USD", locale="en_GB")
    assert [p.t for p in d.points] == ["2026-01-02", "2026-12-31"]


async def test_five_years_is_a_bar_a_week_and_max_a_bar_a_month_from_the_first_stored(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    old = [bar(date(2015, 3, 2), "5"), bar(date(2015, 3, 3), "6"), bar(date(2020, 6, 1), "7")]
    serve(fake_provider, "ZZZV.DE", [*old, *a_month()])
    weekly = await chart_data(data, vow, "5Y", "EUR", locale="en_GB")
    # 22 and 23 December are one week, 29 and 30 the next, 2 January in that one too.
    assert [p.t for p in weekly.points] == ["2025-12-23", "2026-01-02"]
    assert (weekly.points[-1].o, weekly.points[-1].c) == ("62", "69.36")
    monthly = await chart_data(data, vow, "MAX", "EUR", locale="en_GB")
    assert [p.t for p in monthly.points] == [
        "2015-03-03",
        "2020-06-01",
        "2025-12-30",
        "2026-01-02",
    ]
    assert monthly.points[0].label == "3 Mar 2015 · €6.00"


def test_weeks_and_months_are_thinned_to_one_bar_each() -> None:
    bars = [
        bar(date(2025, 12, 29), "11", open_="10", high="12", low="9", volume=100),
        bar(date(2025, 12, 30), "13", open_="11", high="15", low="10", volume=200),
        bar(date(2026, 1, 2), "12", open_="13", high="14", low="8", volume=300),
        bar(date(2026, 1, 5), "20", open_="19", high="21", low="18", volume=None),
        bar(date(2026, 1, 6), "22", open_="20", high="23", low="19", volume=50),
    ]
    weeks = thin(bars, "week")
    # The open of the first, the highest high, the lowest low, the close of the last.
    assert weeks[0] == Bar(
        ts=bars[2].ts, open=D("10"), high=D("15"), low=D("8"), close=D("12"), volume=600
    )
    # A week with a day of unknown volume has no volume: a part of it would be a wrong sum.
    assert weeks[1] == Bar(
        ts=bars[4].ts, open=D("19"), high=D("23"), low=D("18"), close=D("22"), volume=None
    )
    months = thin(bars, "month")
    assert [(b.ts.date(), b.open, b.close, b.volume) for b in months] == [
        (date(2025, 12, 30), D("10"), D("13"), 300),
        (date(2026, 1, 6), D("13"), D("22"), None),
    ]
    assert thin([], "week") == []


async def test_a_missing_bar_is_not_a_zero(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    # Nothing for Wednesday the 24th, though the days around it are there.
    serve(
        fake_provider,
        "ZZZV.DE",
        [bar(date(2025, 12, 23), "61"), bar(date(2025, 12, 25), "62", volume=None)],
    )
    d = await chart_data(data, vow, "1M", "EUR", locale="en_GB")
    assert [p.t for p in d.points] == ["2025-12-23", "2025-12-25"]
    assert all(D(value) > 0 for p in d.points for value in (p.o, p.h, p.l, p.c))
    # A volume nobody gave is not one of nothing either.
    assert d.points[1].v is None


async def test_a_chart_with_no_history_says_so(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE", "Made-up Wagen AG")
    fake_provider.fail_all(ProviderUnavailable("down"))
    d = await chart_data(data, vow, "6M", "EUR", locale="en_GB")
    assert d.points == () and d.markers == () and d.lines == ()
    assert d.empty == "There is no price history to show just now."
    assert d.direction == "flat" and d.summary is None
    # And one the source has no bars for at all.
    fake_provider.fail_all(None)
    assert (await chart_data(data, vow, "1D", "EUR", locale="en_GB")).empty == d.empty


async def test_no_value_is_written_as_a_power_of_ten(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    coin = add_stock("ZZZ-COIN", currency="USD", kind="crypto")
    serve(
        fake_provider,
        "ZZZ-COIN",
        [bar(date(2025, 12, 30), "1E+3"), bar(date(2026, 1, 2), "0.00000042")],
        currency="USD",
    )
    d = await chart_data(data, coin, "1M", "USD", locale="en_GB")
    assert [p.c for p in d.points] == ["1000", "0.00000042"]


# --- within a day --------------------------------------------------------------------------


def minutes(day: date, start_hour: int, count: int, step: int, first: str) -> list[Bar]:
    opened = datetime(day.year, day.month, day.day, start_hour, tzinfo=UTC)
    return [
        bar(opened + timedelta(minutes=step * n), str(D(first) + n), volume=10 + n)
        for n in range(count)
    ]


async def test_one_day_has_the_previous_close_and_no_trade_markers(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE", "Made-up Wagen AG", mic="XETR")
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR", prev_close=D("68.84"))
    fake_provider.set_rate("EUR", "GBP", D("0.838"))
    serve(
        fake_provider,
        "ZZZV.DE",
        # The session before, and today's: only today's is the latest session.
        [*minutes(date(2025, 12, 30), 8, 3, 5, "60"), *minutes(TODAY, 8, 3, 5, "67.36")],
        interval="5m",
    )
    serve(fake_provider, "ZZZV.DE", a_month())
    trade(db, vow, "buy", TODAY, "40", "64.20")
    d = await chart_data(data, vow, "1D", "GBP", locale="en_GB")
    assert [p.t for p in d.points] == [
        "2026-01-02T08:00:00+00:00",
        "2026-01-02T08:05:00+00:00",
        "2026-01-02T08:10:00+00:00",
    ]
    # The time is the exchange's own, and says so.
    assert d.points[-1].label == "2 Jan 2026, 09:10 CET · €69.36 ≈ £58.12"
    assert [p.tick for p in d.points] == ["09:00", "09:05", "09:10"]
    assert d.markers == ()
    assert Line("previous_close", "68.84", "Previous close €68.84") in d.lines
    assert [line.kind for line in d.lines] == ["cost", "previous_close"]
    assert d.direction == "up"
    assert d.title == "Price chart of Made-up Wagen AG over the last day"


async def test_one_day_is_up_or_down_against_the_previous_close_not_the_open(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    # It rose through the day, and is still below where it closed the day before.
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR", prev_close=D("80"))
    serve(fake_provider, "ZZZV.DE", minutes(TODAY, 8, 3, 5, "67.36"), interval="5m")
    assert (await chart_data(data, vow, "1D", "EUR", locale="en_GB")).direction == "down"


async def test_one_day_with_no_previous_close_goes_by_its_first_bar_and_draws_no_line(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR")
    serve(fake_provider, "ZZZV.DE", minutes(TODAY, 8, 3, 5, "67.36"), interval="5m")
    d = await chart_data(data, vow, "1D", "EUR", locale="en_GB")
    assert d.direction == "up" and d.lines == ()


async def test_five_days_are_the_last_five_sessions_of_half_hour_bars_named_once_a_day(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    coin = add_stock("ZZZ-COIN", currency="USD", kind="crypto")
    days = [date(2025, 12, 26) + timedelta(days=n) for n in range(7)]
    bars = [b for day in days for b in minutes(day, 23, 2, 30, "100")]
    serve(fake_provider, "ZZZ-COIN", bars, currency="USD", interval="30m")
    d = await chart_data(data, coin, "5D", "USD", locale="en_GB")
    # A coin's day is the day of UTC.
    assert [p.t[:10] for p in d.points[::2]] == [day.isoformat() for day in days[2:]]
    assert len(d.points) == 10
    assert [p.tick for p in d.points[:4]] == ["28 Dec", "", "29 Dec", ""]
    assert d.points[1].label == "28 Dec 2025, 23:30 UTC · US$101.00"
    assert d.markers == ()


# --- your trades ---------------------------------------------------------------------------


async def test_a_buy_before_a_split_is_marked_at_its_price_as_shares_count_today(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    serve(fake_provider, "ZZZV.DE", a_month())
    # Bought 20 at 200 before a 5-for-1 and a 3-for-1.
    trade(db, vow, "buy", date(2025, 12, 22), "20", "200")
    split(db, vow, date(2025, 12, 23), 5)
    split(db, vow, date(2025, 12, 30), 3)
    d = await chart_data(data, vow, "1M", "EUR", locale="en_GB")
    (m,) = d.markers
    assert (m.label, D(m.price).quantize(D("0.0001"))) == ("Bought 300", D("13.3333"))
    assert (m.t, m.side) == ("2025-12-22", "buy")


async def test_bars_a_split_is_not_worked_into_yet_are_drawn_as_shares_count_today(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    # The bars were adjusted through the 29th: the 3-for-1 of the 30th is not in them.
    stored = [
        bar(DAYS[0], "60", open_="57", high="63", low="54", volume=100),
        bar(DAYS[1], "61"),
        bar(DAYS[2], "62"),
        bar(DAYS[3], "63"),
        bar(DAYS[4], "69.36", volume=None),
    ]
    serve(fake_provider, "ZZZV.DE", stored, adjusted_through=date(2025, 12, 29))
    trade(db, vow, "buy", date(2025, 12, 22), "20", "200")
    split(db, vow, date(2025, 12, 23), 5)
    split(db, vow, date(2025, 12, 30), 3)
    alert(db, vow, "rises_to", "30")
    d = await chart_data(data, vow, "1M", "EUR", locale="en_GB")
    # Every bar is a third of what is stored, and its volume three times.
    first = d.points[0]
    assert (first.o, first.h, first.l, first.c, first.v) == ("19", "21", "18", "20", 300)
    assert d.points[-1].c == "23.12" and d.points[-1].v is None
    assert d.points[-1].label == "2 Jan 2026 · €23.12"
    assert d.summary == "From €20.00 on 22 Dec 2025 to €23.12 on 2 Jan 2026."
    # The trade is where today's shares put it: 200 over both splits.
    (m,) = d.markers
    assert (m.label, D(m.price).quantize(D("0.0001"))) == ("Bought 300", D("13.3333"))
    # The cost and the alert are the user's own numbers, as every other page has them.
    (cost, target) = d.lines
    assert (cost.kind, cost.label) == ("cost", "Cost €13.3333")
    assert D(cost.price).quantize(D("0.0001")) == D("13.3333")
    assert target == Line("alert", "30", "Sell €30.00")


async def test_the_previous_close_of_a_quote_is_already_on_todays_basis(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    # After a 3-for-1 the quote is as shares count today; the bars still lag behind it.
    fake_provider.set_quote("ZZZV.DE", D("23.12"), "EUR", prev_close=D("20"))
    serve(
        fake_provider,
        "ZZZV.DE",
        minutes(TODAY, 8, 3, 5, "67.36"),
        interval="5m",
        adjusted_through=date(2025, 12, 29),
    )
    split(db, vow, date(2025, 12, 30), 3)
    d = await chart_data(data, vow, "1D", "EUR", locale="en_GB")
    # Only what is stored is brought onto today's basis: 69.36 over three.
    assert d.points[-1].c == "23.12"
    # The quote's previous close is drawn where it is, never divided a second time.
    assert d.lines == (Line("previous_close", "20", "Previous close €20.00"),)
    assert d.direction == "up"
    # And it is that 20 the day is measured from: a last close under it is a fall.
    await data.history.discard(vow.id)
    serve(
        fake_provider,
        "ZZZV.DE",
        minutes(TODAY, 8, 3, 5, "55"),
        interval="5m",
        adjusted_through=date(2025, 12, 29),
    )
    down = await chart_data(data, vow, "1D", "EUR", locale="en_GB")
    assert down.points[-1].c == "19" and down.direction == "down"
    assert down.lines == (Line("previous_close", "20", "Previous close €20.00"),)


@pytest.mark.parametrize("prev_close", ["60", "20"])
async def test_on_the_day_of_a_split_the_previous_close_is_drawn_as_shares_count_today(
    data: DataLayer,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
    prev_close: str,
) -> None:
    # T14-c5: three for one today. The source's previous close is 60, as shares were
    # counted yesterday, or 20 already: either way the day is measured from 20.
    vow = add_stock("ZZZV.DE")
    fake_provider.set_quote("ZZZV.DE", D("23.12"), "EUR", prev_close=D(prev_close))
    serve(fake_provider, "ZZZV.DE", minutes(TODAY, 8, 3, 5, "22.36"), interval="5m")
    split(db, vow, TODAY, 3)
    d = await chart_data(data, vow, "1D", "EUR", locale="en_GB")
    assert d.lines == (Line("previous_close", "20", "Previous close €20.00"),)
    assert d.direction == "up"


@pytest.mark.parametrize(
    ("range_", "title", "versus"),
    [
        ("1D", "the last day", "the last day"),
        ("5D", "the last 5 days", "the last 5 days"),
        ("1M", "the last month", "the last month"),
        ("6M", "the last 6 months", "the last 6 months"),
        ("1Y", "the last year", "the last year"),
        ("5Y", "the last 5 years", "the last 5 years"),
    ],
)
def test_each_range_has_its_own_whole_title(range_: Any, title: str, versus: str) -> None:
    assert chart_title("Volkswagen", None, range_) == f"Price chart of Volkswagen over {title}"
    assert (
        chart_title("Volkswagen", "DAX", range_)
        == f"Change of Volkswagen and DAX over {versus}, in percent"
    )


def test_the_titles_of_the_year_so_far_and_of_everything() -> None:
    assert chart_title("Volkswagen", None, "YTD") == (
        "Price chart of Volkswagen since the start of the year"
    )
    assert chart_title("Volkswagen", "DAX", "YTD") == (
        "Change of Volkswagen and DAX since the start of the year, in percent"
    )
    assert chart_title("Volkswagen", None, "MAX") == (
        "Price chart of Volkswagen over all the time there are prices for"
    )
    assert chart_title("Volkswagen", "DAX", "MAX") == (
        "Change of Volkswagen and DAX over all the time there are prices for, in percent"
    )


def test_no_range_is_put_into_a_title_as_a_fragment() -> None:
    source = (STATIC_DIR.parent / "chart_data.py").read_text(encoding="utf-8")
    assert "{range}" not in source
    # Sixteen whole sentences: eight ranges, alone and compared.
    assert len(re.findall(r'_\(\s*"Price chart of \{name\} ', source)) == 8
    assert len(re.findall(r'_\(\s*"Change of \{name\} and \{other\} ', source)) == 8


async def test_a_split_that_has_not_begun_moves_nothing(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    serve(fake_provider, "ZZZV.DE", a_month())
    trade(db, vow, "buy", date(2025, 12, 22), "20", "200")
    split(db, vow, date(2026, 1, 5), 5)
    d = await chart_data(data, vow, "1M", "EUR", locale="en_GB")
    (m,) = d.markers
    assert (m.label, m.price) == ("Bought 20", "200")


async def test_a_marker_before_the_range_is_left_out_and_one_in_a_thinned_week_sits_on_its_week(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    serve(fake_provider, "ZZZV.DE", [bar(date(2025, 11, 3), "55"), *a_month()])
    trade(db, vow, "buy", date(2025, 11, 3), "40", "55")
    trade(db, vow, "sell", date(2025, 12, 22), "5", "60.5")
    trade(db, vow, "received", date(2025, 12, 29), "2", "0")
    month = await chart_data(data, vow, "1M", "EUR", locale="en_GB")
    assert [(m.t, m.side, m.label) for m in month.markers] == [
        ("2025-12-22", "sell", "Sold 5"),
        ("2025-12-29", "received", "Received 2"),
    ]
    weekly = await chart_data(data, vow, "5Y", "EUR", locale="en_GB")
    # Each week's point is its last bar: the trade of the 22nd sits on the 23rd.
    assert [(m.t, m.label) for m in weekly.markers] == [
        ("2025-11-03", "Bought 40"),
        ("2025-12-23", "Sold 5"),
        ("2026-01-02", "Received 2"),
    ]


async def test_a_trade_on_a_day_with_no_bar_sits_on_the_next_one_and_one_after_the_last_is_left(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    serve(fake_provider, "ZZZV.DE", a_month()[:-1])
    trade(db, vow, "buy", date(2025, 12, 24), "1", "62")
    trade(db, vow, "buy", date(2026, 1, 2), "1", "69")
    d = await chart_data(data, vow, "1M", "EUR", locale="en_GB")
    assert [(m.t, m.label) for m in d.markers] == [("2025-12-29", "Bought 1")]


async def test_only_the_trades_of_the_portfolio_shown_are_marked(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    serve(fake_provider, "ZZZV.DE", a_month())
    first = trade(db, vow, "buy", date(2025, 12, 22), "40", "60")
    second = trade(db, vow, "buy", date(2025, 12, 23), "10", "70", portfolio="Another")
    both = await chart_data(data, vow, "1M", "EUR", locale="en_GB")
    assert [m.label for m in both.markers] == ["Bought 40", "Bought 10"]
    assert Line("cost", "62", "Cost €62.00") in both.lines
    one = await chart_data(data, vow, "1M", "EUR", portfolio_id=second, locale="en_GB")
    assert [m.label for m in one.markers] == ["Bought 10"]
    assert Line("cost", "70", "Cost €70.00") in one.lines
    assert first != second


# --- your cost -----------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "label"), [("fifo", "US$20.00"), ("average", "US$15.00")])
async def test_the_cost_line_is_total_cost_over_total_shares(
    data: DataLayer,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
    method: str,
    label: str,
) -> None:
    stock = add_stock("ZZZU", currency="USD")
    serve(fake_provider, "ZZZU", a_month(), currency="USD")
    fake_provider.set_quote("ZZZU", D("69.36"), "USD")
    # The trades of golden case A5: held first in, first out, 5 shares that cost 100.
    for side, day, quantity, price, fees in [
        ("buy", date(2024, 1, 10), "10", "10", "0"),
        ("buy", date(2024, 2, 10), "10", "20", "0"),
        ("sell", date(2024, 3, 10), "5", "30", "0"),
        ("sell", date(2024, 4, 10), "10", "40", "10"),
    ]:
        trade(db, stock, side, day, quantity, price, method=method, fees=fees)
    d = await chart_data(data, stock, "1M", "USD", locale="en_GB")
    (cost,) = d.lines
    assert (cost.kind, cost.label) == ("cost", f"Cost {label}")
    assert D(cost.price) == D(label.removeprefix("US$"))
    # Every trade was before the range.
    assert d.markers == ()


def holding(quantity: str, cost: str | None, **more: Any) -> Holding:
    values: dict[str, Any] = {
        "portfolio_id": 1,
        "instrument_id": 1,
        "quote_currency": "EUR",
        "method": "fifo",
        "quantity": D(quantity),
        "cost_in_quote": None if cost is None else Amount(D(cost), "EUR"),
        "cost_price": None,
        "quote": None,
        "live_rate": None,
        "gain": None,
        "realised": None,
        "problems": (),
    }
    return Holding(**{**values, **more})


def test_cost_per_share_is_over_every_holding_together() -> None:
    assert cost_per_share([holding("40", "2568"), holding("10", "700")]) == D("65.36")
    # One sold out of long ago has nothing to say.
    assert cost_per_share([holding("40", "2568"), holding("0", None)]) == D("64.2")
    assert cost_per_share([]) is None
    assert cost_per_share([holding("0", None)]) is None


def test_no_cost_line_when_a_cost_cannot_be_worked_out() -> None:
    assert cost_per_share([holding("40", "2568"), holding("10", None)]) is None


async def test_nothing_held_has_no_cost_line(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    serve(fake_provider, "ZZZV.DE", a_month())
    trade(db, vow, "buy", date(2025, 12, 22), "5", "60")
    trade(db, vow, "sell", date(2025, 12, 23), "5", "61")
    d = await chart_data(data, vow, "1M", "EUR", locale="en_GB")
    assert d.lines == () and len(d.markers) == 2


# --- the alerts ----------------------------------------------------------------------------


async def test_alert_lines_carry_the_derived_label(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    assert [
        label("price", d_, h)
        for d_, h in (
            ("rises_to", True),
            ("falls_to", False),
            ("falls_to", True),
            ("rises_to", False),
        )
    ] == ["Sell", "Buy", "Warn me", "Watch"]
    vow = add_stock("ZZZV.DE")
    serve(fake_provider, "ZZZV.DE", a_month())
    alert(db, vow, "rises_to", "76")
    alert(db, vow, "falls_to", "58.5", status="paused")
    # One that has fired and waits is no line.
    alert(db, vow, "rises_to", "70", status="fired")
    watched = await chart_data(data, vow, "1M", "EUR", locale="en_GB")
    assert watched.lines == (
        Line("alert", "76", "Watch €76.00"),
        Line("alert", "58.5", "Buy €58.50"),
    )
    trade(db, vow, "buy", date(2025, 12, 22), "40", "64.20")
    held = await chart_data(data, vow, "1M", "EUR", locale="en_GB")
    assert held.lines == (
        Line("cost", "64.2", "Cost €64.20"),
        Line("alert", "76", "Sell €76.00"),
        Line("alert", "58.5", "Warn me €58.50"),
    )


async def test_a_followed_cost_is_drawn_at_its_target_and_a_days_move_never(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    """G16: 20 at €50 and 20 at €70 cost €60 each; 20% above that is €72."""
    vow = add_stock("ZZZV.DE")
    serve(fake_provider, "ZZZV.DE", a_month())
    trade(db, vow, "buy", date(2025, 12, 22), "20", "50")
    trade(db, vow, "buy", date(2025, 12, 23), "20", "70")
    follow = {"user_id": 1, "instrument_id": vow.id, "kind": "pct_cost", "created_at": NOW}
    with db.begin() as session:
        session.add(
            Alert(
                direction="rises_to",
                threshold=D("72"),
                original_threshold=D("72"),
                follow_pct=D("20"),
                **follow,
            )
        )
        # A percentage is no price: it would be a line at €5.
        session.add(
            Alert(
                user_id=1,
                instrument_id=vow.id,
                kind="pct_day",
                direction="moves",
                threshold=D("5"),
                original_threshold=D("5"),
                created_at=NOW,
            )
        )
        # With no cost to follow, the target stored is from before, and is not drawn.
        session.add(
            Alert(
                direction="falls_to",
                threshold=D("54"),
                original_threshold=D("54"),
                follow_pct=D("10"),
                target_known=False,
                **follow,
            )
        )
        # Paused, it is still waited for; fired, it is not.
        session.add(
            Alert(
                direction="falls_to",
                threshold=D("48"),
                original_threshold=D("48"),
                follow_pct=D("20"),
                status="paused",
                **follow,
            )
        )
        session.add(
            Alert(
                direction="rises_to",
                threshold=D("66"),
                original_threshold=D("66"),
                follow_pct=D("10"),
                status="fired",
                **follow,
            )
        )
    chart = await chart_data(data, vow, "1M", "EUR", locale="en_GB")
    assert chart.lines == (
        Line("cost", "60", "Cost €60.00"),
        Line("alert", "72", "Sell €72.00"),
        Line("alert", "48", "Warn me €48.00"),
    )


# --- a share quoted in pence ---------------------------------------------------------------


async def test_a_share_quoted_in_pence_is_charted_in_pence(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_rate("GBP", "USD", D("1.27"))
    penny = add_stock("ZZZP.L", "Made-up Pennies plc", currency="GBP", scale=100)
    serve(
        fake_provider,
        "ZZZP.L",
        [bar(date(2025, 12, 30), "0.8"), bar(TODAY, "0.742", high="0.75", low="0.7")],
        currency="GBP",
    )
    trade(db, penny, "buy", date(2025, 12, 30), "1000", "0.7664")
    alert(db, penny, "rises_to", "0.9")
    in_dollars = await chart_data(data, penny, "1M", "USD", locale="en_GB")
    last = in_dollars.points[-1]
    assert (last.o, last.h, last.l, last.c) == ("74.2", "75", "70", "74.2")
    assert last.label == "2 Jan 2026 · 74.2p ≈ US$0.9423"
    assert in_dollars.points[0].label == "30 Dec 2025 · 80p ≈ US$1.02"
    assert in_dollars.markers[0].price == "76.64"
    assert in_dollars.lines == (
        Line("cost", "76.64", "Cost 76.64p"),
        Line("alert", "90", "Sell 90p"),
    )
    assert in_dollars.summary == "From 80p on 30 Dec 2025 to 74.2p on 2 Jan 2026."
    in_pounds = await chart_data(data, penny, "1M", "GBP", locale="en_GB")
    assert in_pounds.points[-1].label == "2 Jan 2026 · 74.2p · £0.742"


# --- comparing -----------------------------------------------------------------------------


async def test_comparing_shows_both_as_percent_from_the_first_shared_point(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE", "Made-up Wagen")
    dax = add_stock("ZZZDAX", "Made-up Index", kind="index")
    serve(
        fake_provider,
        "ZZZV.DE",
        [bar(DAYS[0], "90"), bar(DAYS[1], "100"), bar(DAYS[2], "110"), bar(DAYS[3], "121")],
    )
    serve(fake_provider, "ZZZDAX", [bar(DAYS[1], "50"), bar(DAYS[2], "51")])
    trade(db, vow, "buy", DAYS[1], "40", "100")
    alert(db, vow, "rises_to", "130")
    d = await chart_data(data, vow, "1M", "EUR", compare_id=dax.id, locale="en_GB")
    assert d.compared is not None
    assert d.compared.name == "Made-up Index"
    # Before the other has a bar, this stock is measured from the same first shared point.
    assert d.compared.own == ("-10.00", "0.00", "10.00", "21.00")
    assert d.compared.other == (None, "0.00", "2.00", None)
    assert d.compared.labels == (
        "22 Dec 2025 · Made-up Wagen ▼ 10%",
        "23 Dec 2025 · Made-up Wagen 0% · Made-up Index 0%",
        "29 Dec 2025 · Made-up Wagen ▲ 10% · Made-up Index ▲ 2%",
        "30 Dec 2025 · Made-up Wagen ▲ 21%",
    )
    # While comparing, the axis is percent: no trade and no price line belongs on it.
    assert d.markers == () and d.lines == ()
    assert len(d.points) == 4


async def test_a_comparison_label_has_an_arrow_and_a_percentage_to_two_places(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE", "Volkswagen")
    dax = add_stock("ZZZDAX", "DAX", kind="index")
    serve(fake_provider, "ZZZV.DE", [bar(DAYS[0], "100"), bar(DAYS[1], "104.12")])
    serve(fake_provider, "ZZZDAX", [bar(DAYS[0], "20000"), bar(DAYS[1], "20396")])
    d = await chart_data(data, vow, "1M", "EUR", compare_id=dax.id, locale="en_GB")
    assert d.compared is not None
    assert d.compared.labels[-1] == "23 Dec 2025 · Volkswagen ▲ 4.12% · DAX ▲ 1.98%"


async def test_weeks_are_compared_week_with_week_though_their_last_days_differ(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE", "Made-up Wagen")
    dax = add_stock("ZZZDAX", "Made-up Index", kind="index")
    serve(fake_provider, "ZZZV.DE", [bar(DAYS[1], "100"), bar(DAYS[3], "110")])
    # The other's weeks end a day earlier.
    serve(fake_provider, "ZZZDAX", [bar(DAYS[0], "50"), bar(DAYS[2], "51")])
    d = await chart_data(data, vow, "5Y", "EUR", compare_id=dax.id, locale="en_GB")
    assert d.compared is not None
    assert d.compared.other == ("0.00", "2.00")


async def test_comparing_with_something_that_has_no_history_says_so_and_charts_the_stock(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE", "Made-up Wagen")
    other = add_stock("ZZZNONE", "Made-up Nothing")
    serve(fake_provider, "ZZZV.DE", a_month())
    trade(db, vow, "buy", DAYS[1], "40", "100")
    d = await chart_data(data, vow, "1M", "EUR", compare_id=other.id, locale="en_GB")
    assert d.compared is None
    assert d.note == "There is no price history of Made-up Nothing to compare with just now."
    # The chart is then the stock's own, whole.
    assert len(d.points) == 5 and len(d.markers) == 1 and d.lines != ()


async def test_a_stock_is_not_compared_with_itself_or_with_one_that_is_not_stored(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    vow = add_stock("ZZZV.DE")
    serve(fake_provider, "ZZZV.DE", a_month())
    for other in (vow.id, 999):
        d = await chart_data(data, vow, "1M", "EUR", compare_id=other, locale="en_GB")
        assert d.compared is None and d.note is None and len(d.points) == 5


# --- the script ----------------------------------------------------------------------------

_COMMENT = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)
_LITERAL = re.compile(r""""(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`""")


def literals(script: str) -> list[str]:
    """Every string the script holds, its comments left out."""
    return [found[1:-1] for found in _LITERAL.findall(_COMMENT.sub("", script))]


def test_the_guard_reads_strings_and_not_the_code_between_them() -> None:
    script = "const kind = 'line'; // it's a line\nconst said = \"Price of it\" + `a${kind}`;"
    assert literals(script) == ["line", "Price of it", "a${kind}"]


def test_the_chart_script_holds_no_text() -> None:
    held = literals(CHART_JS.read_text(encoding="utf-8"))
    assert len(held) > 10
    # Two words with a space between them are something said to a person.
    assert [text for text in held if re.search(r"[A-Za-z]{3,} [a-z]{2,}", text)] == []
    # And so is a word written as a sentence begins.
    assert [text for text in held if re.fullmatch(r"[A-Z][a-z]+[.!?:]?", text)] == []


def test_the_chart_library_is_given_nothing_of_its_own_to_say() -> None:
    script = _COMMENT.sub("", CHART_JS.read_text(encoding="utf-8"))
    # The hover is ours, built from what the server wrote: never the library's own.
    assert re.search(r"tooltip:\s*\{[^}]*formatter:", script)
    # What the pointer would print on an axis is the library's writing of a value.
    assert re.search(r"axisPointer:\s*\{[^}]*label:\s*\{\s*show:\s*false", script)
    # The axes are named by the server, tick by tick, or by the browser's own numbers.
    assert script.count("formatter:") >= 4
    # The library's description of a chart in words, its legend and its tools stay off.
    for off in ("aria", "legend", "toolbox", "dataZoom", "title:"):
        assert off not in script, off
    # The hover is filled as text, never as markup.
    assert "textContent" in script and "innerHTML" not in script


def test_the_chart_script_takes_its_colours_from_the_page() -> None:
    script = CHART_JS.read_text(encoding="utf-8")
    assert "getComputedStyle" in script and "prefers-color-scheme" in script
    for token in ("--color-up", "--color-down", "--color-alert", "--color-soft"):
        assert token in script, token
    # No colour of its own: red for a rise and the dark theme are the page's to say.
    assert re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", _COMMENT.sub("", script)) is None


def test_the_chart_script_draws_first_from_what_the_page_carries() -> None:
    script = CHART_JS.read_text(encoding="utf-8")
    # The page's own copy is read once and taken away; only a later chart is fetched.
    assert "getElementById('chart-data')" in script and "JSON.parse" in script
    assert script.index("getElementById('chart-data')") < script.index("fetch(")
