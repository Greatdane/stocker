"""A stock's own page: its name, whether its exchange is open, and its price.

Every opening time here is a fact about the exchange it names, checked against the
calendar library on 2026-11-19. Times are in UTC. Every symbol is made up.
"""

import asyncio
import json
import re
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from html import unescape
from typing import Any

import pytest
import time_machine
from golden_dashboard import GoldenIds, store_golden_dashboard
from httpx import AsyncClient
from sqlalchemy.orm import Session, sessionmaker

from stocker.datalayer import DataLayer
from stocker.db.models import (
    Alert,
    CorporateAction,
    Instrument,
    PriceBar,
    PriceSeries,
    Transaction,
)
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.exchanges import load_exchange_table
from stocker.domain.types import Bar, BarSeries, Fundamentals
from stocker.providers.fake import FakeProvider
from stocker.providers.registry import Credit
from stocker.services import portfolios, user_settings
from stocker.services.calendars import ExchangeStatus
from stocker.services.watchlists import add_item, create_watchlist
from stocker.web import stock_view
from stocker.web.prices import NoPrice, PriceView
from stocker.web.stock_view import StockHeader, state_line, stock_header, stock_url

NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
TABLE = load_exchange_table()
# A Friday afternoon in New York, after London has closed.
FRIDAY = datetime(2026, 3, 6, 16, 30, tzinfo=UTC)
SATURDAY = datetime(2026, 3, 7, 12, 0, tzinfo=UTC)
# Frankfurt opens at 09:00 its time on Monday the 9th.
MONDAY_OPEN = datetime(2026, 3, 9, 8, 0, tzinfo=UTC)

AddStock = Callable[..., Instrument]


def status(
    mic: str, state: Any, next_change: datetime | None = None, **more: Any
) -> ExchangeStatus:
    values = {"closes_early": False, "unknown": None, **more}
    return ExchangeStatus(mic=mic, state=state, next_change=next_change, **values)


def line(found: ExchangeStatus | None, zone: str, now: datetime) -> str | None:
    exchange = None if found is None else TABLE.get(found.mic)
    return state_line(found, exchange, zone, now, locale="en_GB")


def set_up(db: sessionmaker[Session], *, display: str = "GBP", zone: str | None = None) -> None:
    with db.begin() as session:
        user_settings.set_display_currency(session, display)
        if zone is not None:
            user_settings.set_time_zone(session, zone)


# --- the exchange's state, in one line -----------------------------------------------------


def test_an_open_exchange_says_when_it_closes_there_and_for_you() -> None:
    closes = datetime(2026, 3, 6, 21, 0, tzinfo=UTC)
    assert (
        line(status("XNYS", "open", closes), "Europe/London", FRIDAY)
        == "New York, open. Closes 16:00 there, 21:00 for you."
    )


def test_until_a_time_zone_is_set_the_second_time_is_named_as_utc() -> None:
    closes = datetime(2026, 3, 6, 21, 0, tzinfo=UTC)
    assert (
        line(status("XNYS", "open", closes), "UTC", FRIDAY)
        == "New York, open. Closes 16:00 there, 21:00 UTC."
    )


def test_when_both_zones_give_the_same_time_it_is_said_once() -> None:
    closes = datetime(2026, 3, 6, 21, 0, tzinfo=UTC)
    in_new_york = line(status("XNYS", "open", closes), "America/New_York", FRIDAY)
    assert in_new_york == "New York, open. Closes 16:00 there."
    # London keeps UTC in winter.
    london_closes = datetime(2026, 3, 6, 16, 30, tzinfo=UTC)
    morning = datetime(2026, 3, 6, 9, 0, tzinfo=UTC)
    assert (
        line(status("XLON", "open", london_closes), "UTC", morning)
        == "London, open. Closes 16:30 there."
    )


def test_a_lunch_break_says_when_trading_starts_again() -> None:
    lunch = datetime(2026, 3, 6, 3, 0, tzinfo=UTC)
    reopens = datetime(2026, 3, 6, 3, 30, tzinfo=UTC)
    assert (
        line(status("XTKS", "break", reopens), "Europe/London", lunch)
        == "Tokyo, on its break. Reopens 12:30 there, 03:30 for you."
    )


def test_a_closed_exchange_says_when_it_opens() -> None:
    evening = datetime(2026, 3, 5, 20, 0, tzinfo=UTC)
    opens = datetime(2026, 3, 6, 8, 0, tzinfo=UTC)
    # Tomorrow there, so both times carry their day.
    assert (
        line(status("XETR", "closed", opens), "Europe/London", evening)
        == "Frankfurt (Xetra), closed. Opens Friday 09:00 there, Friday 08:00 for you."
    )
    early = datetime(2026, 3, 6, 6, 0, tzinfo=UTC)
    assert (
        line(status("XETR", "closed", opens), "Europe/London", early)
        == "Frankfurt (Xetra), closed. Opens 09:00 there, 08:00 for you."
    )


def test_over_a_weekend_the_day_it_opens_is_named() -> None:
    assert (
        line(status("XETR", "closed", MONDAY_OPEN), "Europe/London", SATURDAY)
        == "Frankfurt (Xetra), closed. Opens Monday 09:00 there, Monday 08:00 for you."
    )
    assert (
        line(status("XETR", "closed", MONDAY_OPEN), "UTC", SATURDAY)
        == "Frankfurt (Xetra), closed. Opens Monday 09:00 there, Monday 08:00 UTC."
    )


def test_a_holiday_is_named() -> None:
    good_friday = datetime(2026, 4, 3, 10, 0, tzinfo=UTC)
    opens = datetime(2026, 4, 7, 7, 0, tzinfo=UTC)
    assert (
        line(status("XETR", "holiday", opens), "Europe/London", good_friday)
        == "Frankfurt (Xetra), closed for a holiday. "
        "Opens Tuesday 09:00 there, Tuesday 08:00 for you."
    )


def test_each_time_carries_the_day_it_falls_on_in_its_own_zone() -> None:
    # Tokyo opens on Monday morning, which is still Sunday evening in New York.
    opens = datetime(2026, 3, 9, 0, 0, tzinfo=UTC)
    assert (
        line(status("XTKS", "closed", opens), "America/New_York", SATURDAY)
        == "Tokyo, closed. Opens Monday 09:00 there, Sunday 20:00 for you."
    )


def test_a_time_that_is_today_there_and_tomorrow_for_you_carries_its_day() -> None:
    # Monday morning in Tokyo is Sunday evening in New York, and the close is past midnight.
    now = datetime(2026, 3, 9, 1, 0, tzinfo=UTC)
    closes = datetime(2026, 3, 9, 6, 30, tzinfo=UTC)
    assert (
        line(status("XTKS", "open", closes), "America/New_York", now)
        == "Tokyo, open. Closes Monday 15:30 there, Monday 02:30 for you."
    )


def test_a_state_with_no_next_change_in_sight_is_said_alone() -> None:
    assert line(status("XLON", "closed"), "Europe/London", FRIDAY) == "London, closed."
    assert line(status("XLON", "open"), "Europe/London", FRIDAY) == "London, open."
    assert line(status("XTKS", "break"), "UTC", FRIDAY) == "Tokyo, on its break."
    assert line(status("XLON", "holiday"), "UTC", FRIDAY) == "London, closed for a holiday."


def test_unknown_hours_are_said_to_be_unknown() -> None:
    unknown = status("XHAN", "unknown", unknown="no_calendar")
    assert line(unknown, "Europe/London", FRIDAY) == "Hanover: opening hours unknown."
    # An exchange the table does not have goes by its code.
    nowhere = status("ZZZZ", "unknown", unknown="no_calendar")
    assert line(nowhere, "Europe/London", FRIDAY) == "ZZZZ: opening hours unknown."


def test_what_trades_on_no_exchange_has_no_state_line() -> None:
    assert line(None, "Europe/London", FRIDAY) is None


def test_a_stocks_page_is_at_its_number() -> None:
    assert stock_url(12) == "/stocks/12"


# --- the page ------------------------------------------------------------------------------


async def test_the_stock_page_says_when_the_exchange_opens_in_both_zones(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    set_up(db, zone="Europe/London")
    # The clock is set before the first calendar is read: one is read from 30 days back.
    with time_machine.travel(SATURDAY, tick=False):
        fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR")
        stock = add_stock("ZZZV.DE", "Made-up Wagen AG", mic="XETR")
        r = await client.get(f"/stocks/{stock.id}")
    assert r.status_code == 200
    assert (
        '<p class="state">Frankfurt (Xetra), closed. '
        "Opens Monday 09:00 there, Monday 08:00 for you.</p>" in r.text
    )


async def test_the_page_has_the_stocks_name_as_its_title_and_heading(
    client: AsyncClient, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR")
    stock = add_stock("ZZZV.DE", "Made-up Wagen AG")
    r = await client.get(f"/stocks/{stock.id}")
    assert "<title>Made-up Wagen AG · stocker</title>" in r.text
    assert '<h1>Made-up Wagen AG <span class="tick">ZZZV.DE</span></h1>' in r.text
    # The sheet is ready for the chart, the position and the trades to be put into.
    assert '<div class="sheet">' in r.text and '<div class="head stock">' in r.text


async def test_a_stock_with_no_exchange_has_no_state_line(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock, vow: FakeProvider
) -> None:
    vow.set_quote("ZZZC-USD", D("25000"), "USD")
    # One the exchange table cannot place, and a coin, whatever exchange it was stored with.
    opened = await client.post("/stocks/open", data={"provider": "fake", "symbol": "VOW3.DE"})
    coin = add_stock("ZZZC-USD", "Made-up Coin", currency="USD", kind="crypto", mic="XLON")
    with db() as session:
        (unplaced,) = session.query(Instrument).filter_by(ticker="VOW3.DE")
        assert (unplaced.canonical_id, unplaced.mic) == ("FAKE:VOW3.DE", None)
    for path in (opened.headers["location"], f"/stocks/{coin.id}"):
        r = await client.get(path)
        assert r.status_code == 200
        assert 'class="state"' not in r.text and "opening hours" not in r.text


async def test_an_exchange_whose_hours_are_not_known_says_so(
    client: AsyncClient, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZH.HA", D("5"), "EUR")
    stock = add_stock("ZZZH.HA", mic="XHAN")
    r = await client.get(f"/stocks/{stock.id}")
    assert '<p class="state">Hanover: opening hours unknown.</p>' in r.text


async def test_the_exchanges_state_is_asked_for_off_the_event_loop(
    client: AsyncClient,
    data: DataLayer,
    add_stock: AddStock,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_provider.set_quote("ZZZH.HA", D("5"), "EUR")
    stock = add_stock("ZZZH.HA", mic="XHAN")
    asked_on: list[threading.Thread] = []
    status_of = data.calendars.status_of

    def recording(*args: Any, **more: Any) -> ExchangeStatus | None:
        asked_on.append(threading.current_thread())
        return status_of(*args, **more)

    monkeypatch.setattr(data.calendars, "status_of", recording)
    await client.get(f"/stocks/{stock.id}")
    assert len(asked_on) == 1 and asked_on[0] is not threading.current_thread()


async def test_the_price_is_in_the_stocks_currency_with_the_display_currency_beside_it(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    set_up(db)
    traded = datetime(2026, 1, 2, 16, 35, tzinfo=UTC)
    with time_machine.travel(datetime(2026, 1, 2, 17, 0, tzinfo=UTC), tick=False):
        fake_provider.set_quote(
            "ZZZV.DE",
            D("69.36"),
            "EUR",
            as_of=traded,
            prev_close=D("68.84"),
            market_state="closed",
        )
        fake_provider.set_rate("EUR", "GBP", D("0.838"))
        stock = add_stock("ZZZV.DE", "Made-up Wagen AG", mic="XHAN")
        text = unescape((await client.get(f"/stocks/{stock.id}")).text)
    assert '<span class="now">€69.36</span>' in text
    assert '<span class="mine">≈ £58.12</span>' in text
    assert '<span class="change up">' in text and "€0.52 (0.76%)" in text
    assert "at close 17:35 CET, from Fake" in text


async def test_the_page_prints_no_approximately_sign_between_pence_and_pounds(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    set_up(db)
    fake_provider.set_quote("ZZZP.L", D("74.2"), "GBp", prev_close=D("73.4"))
    stock = add_stock("ZZZP.L", "Made-up Pence plc", currency="GBP", scale=100)
    text = unescape((await client.get(f"/stocks/{stock.id}")).text)
    # Pence first, as its market quotes it, and the same money in pounds beside it.
    assert '<span class="now">74.2p</span>' in text
    assert '<span class="mine">£0.742</span>' in text
    assert "≈" not in text
    assert "0.8p (1.09%)" in text


def an_alert(db: sessionmaker[Session], instrument_id: int, direction: Any, threshold: str) -> None:
    with db.begin() as session:
        session.add(
            Alert(
                user_id=1,
                instrument_id=instrument_id,
                direction=direction,
                threshold=D(threshold),
                original_threshold=D(threshold),
                status="active",
                created_at=NOW,
            )
        )


async def test_a_price_per_share_is_written_the_same_wherever_it_is(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    # Yen are written with no decimals, so a price of 2,790.5 rounded would be 2,790.
    set_up(db, display="JPY")
    fake_provider.set_quote("ZZZJ.T", D("2790.5"), "JPY", prev_close=D("2845.5"))
    stock = add_stock("ZZZJ.T", "Made-up Kabushiki", currency="JPY")
    an_alert(db, stock.id, "rises_to", "2845.5")
    page = (await client.get(f"/stocks/{stock.id}")).text
    assert '<span class="now">JP¥2,790.5</span>' in unescape(page)
    assert figures_of(page)["Previous close"] == "JP¥2,845.5"
    assert "Watch when it rises to JP¥2,845.5 JP¥55 away" in words(page)
    listed = words((await client.get("/alerts")).text)
    # The Alerts page says what it is for and its target, and how far the price is.
    assert "Watch JP¥2,845.5" in listed and "JP¥2,790.5" in listed and "JP¥55" in listed


async def test_how_far_a_price_in_pence_is_from_a_target_is_cut_for_reading(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    set_up(db)
    fake_provider.set_quote("ZZZP.L", D("74.2"), "GBp", prev_close=D("73.4"))
    stock = add_stock("ZZZP.L", "Made-up Pence plc", currency="GBP", scale=100)
    # A target a split of 3 for 1 left with every place it can have.
    an_alert(db, stock.id, "rises_to", "0.753333333333333333")
    text = words((await client.get(f"/stocks/{stock.id}")).text)
    assert "Watch when it rises to 75.3333p 1.13333p away" in text
    assert "333333333" not in text


async def test_a_target_is_the_same_on_the_chart_and_in_the_list_of_alerts(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    set_up(db, display="USD")
    fake_provider.set_quote("ZZZU", D("12.50"), "USD")
    stock = add_stock("ZZZU", "Made-up Inc", currency="USD")
    bars(fake_provider, "ZZZU", {date(2025, 12, 30): "12.40", date(2026, 1, 2): "12.50"}, "USD")
    an_alert(db, stock.id, "rises_to", "13.333333333333333333")
    with time_machine.travel(NOW, tick=False):
        chart = (await client.get(f"/stocks/{stock.id}/chart.json?range=1M")).json()
    (line,) = [line for line in chart["lines"] if line["kind"] == "alert"]
    assert line["label"] == "Watch US$13.3333"
    assert "Watch US$13.3333" in words((await client.get("/alerts")).text)
    assert "Watch when it rises to US$13.3333" in words(
        (await client.get(f"/stocks/{stock.id}")).text
    )


async def test_with_no_rate_the_page_says_so_and_shows_no_second_price(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    set_up(db)
    fake_provider.set_quote("ZZZN", D("12.50"), "CHF")
    stock = add_stock("ZZZN", currency="CHF")
    text = unescape((await client.get(f"/stocks/{stock.id}")).text)
    assert "no exchange rate to GBP just now" in text
    assert "≈" not in text and "£0.00" not in text and 'class="mine"' not in text


async def test_a_source_that_asks_for_a_credit_gets_it_beside_every_price(
    client: AsyncClient,
    data: DataLayer,
    add_stock: AddStock,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR")
    stock = add_stock("ZZZV.DE")
    plain = (await client.get(f"/stocks/{stock.id}")).text
    assert 'class="credit"' not in plain

    credit = Credit("Prices by <Made-up> Data", "https://made-up.example/?a=1&b=2", "beside_prices")
    spec = replace(data.registry.get("fake"), credit=credit)
    monkeypatch.setattr(data.registry, "get", lambda provider_id: spec)
    credited = (await client.get(f"/stocks/{stock.id}")).text
    assert (
        '<a class="credit" href="https://made-up.example/?a=1&amp;b=2" rel="noopener noreferrer">'
        "Prices by &lt;Made-up&gt; Data</a>" in credited
    )


async def test_a_price_from_before_the_open_is_on_the_page(
    client: AsyncClient, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote(
        "ZZZX",
        D("410"),
        "USD",
        as_of=datetime(2026, 1, 2, 21, 0, tzinfo=UTC),
        market_state="pre",
        extended_price=D("412.10"),
        extended_as_of=datetime(2026, 1, 5, 13, 5, tzinfo=UTC),
        extended_session="pre",
    )
    stock = add_stock("ZZZX", currency="USD")
    text = unescape((await client.get(f"/stocks/{stock.id}")).text)
    assert "Before the open: US$412.10 at 13:05" in text


async def test_a_stock_page_without_a_quote_still_renders(
    client: AsyncClient, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    stock = add_stock("ZZZV.DE", "Made-up Wagen AG")
    fake_provider.fail_all(ProviderUnavailable("made-up"))
    r = await client.get(f"/stocks/{stock.id}")
    assert r.status_code == 200 and "No price could be had for it just now." in r.text
    assert "Made-up Wagen AG" in r.text
    assert 'class="now"' not in r.text and "0.00" not in r.text


async def test_a_stock_that_is_not_stored_is_a_404(client: AsyncClient) -> None:
    assert (await client.get("/stocks/999")).status_code == 404
    assert (await client.get("/stocks/nothing")).status_code == 422


# --- a stock that is held ------------------------------------------------------------------


def buy(db: sessionmaker[Session], instrument_id: int, currency: str) -> None:
    with db.begin() as session:
        portfolio = portfolios.find_portfolio(
            session, "Made-up account"
        ) or portfolios.create_portfolio(session, "Made-up account", now=NOW)
        session.add(
            Transaction(
                user_id=1,
                portfolio_id=portfolio.id,
                instrument_id=instrument_id,
                side="buy",
                trade_date=date(2025, 12, 1),
                quantity=D("3"),
                price=D("10"),
                fee_currency=currency,
                paid_currency=currency,
                created_at=NOW,
            )
        )


async def test_the_price_of_a_held_stock_is_the_one_its_holding_was_valued_at(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    add_stock: AddStock,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_up(db)
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR")
    fake_provider.set_rate("EUR", "GBP", D("0.838"))
    fake_provider.set_historical_rate("EUR", "GBP", date(2025, 12, 1), D("0.85"))
    stock = add_stock("ZZZV.DE", "Made-up Wagen AG")
    buy(db, stock.id, "EUR")
    summary = data.holdings.summary
    summaries: list[tuple[Any, ...]] = []

    async def recording(*args: Any, **more: Any) -> Any:
        summaries.append(args)
        answer = await summary(*args, **more)
        # Whatever is asked for after this is not what the holding was valued at.
        fake_provider.set_quote("ZZZV.DE", D("1"), "EUR")
        fake_provider.set_rate("EUR", "GBP", D("2"))
        return answer

    monkeypatch.setattr(data.holdings, "summary", recording)
    text = unescape((await client.get(f"/stocks/{stock.id}")).text)
    assert summaries == [("GBP",)]
    assert '<span class="now">€69.36</span>' in text
    assert '<span class="mine">≈ £58.12</span>' in text
    quotes = [call for call in fake_provider.calls if call[0] == "get_quotes"]
    assert quotes == [("get_quotes", ("ZZZV.DE",))]


async def test_a_stock_nobody_holds_asks_for_no_holdings(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    add_stock: AddStock,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR")
    fake_provider.set_quote("ZZZO", D("5"), "EUR")
    stock = add_stock("ZZZV.DE")
    # Somebody holds another stock, and that is not asked about either.
    buy(db, add_stock("ZZZO").id, "EUR")

    async def never(*args: Any, **more: Any) -> Any:
        raise AssertionError("the holdings were worked out for a stock that is not held")

    monkeypatch.setattr(data.holdings, "summary", never)
    assert (await client.get(f"/stocks/{stock.id}")).status_code == 200


async def test_a_header_is_put_together_from_its_parts(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZH.HA", D("5"), "EUR")
    stock = add_stock("ZZZH.HA", "Made-up Hanover AG", mic="XHAN")
    header = await stock_header(data, stock, "EUR", "UTC", locale="en_GB")
    assert isinstance(header, StockHeader)
    assert (header.instrument_id, header.name, header.ticker) == (
        stock.id,
        "Made-up Hanover AG",
        "ZZZH.HA",
    )
    assert header.state_line == "Hanover: opening hours unknown."
    assert isinstance(header.price, PriceView) and header.price.own == "€5.00"

    unpriced = add_stock("ZZZU.HA", mic="XHAN")
    without = await stock_header(data, unpriced, "EUR", "UTC", locale="en_GB")
    assert without.price == NoPrice("No price could be had for it just now.")


# --- the chart ------------------------------------------------------------------------------


def bars(provider: FakeProvider, symbol: str, closes: dict[date, str], currency: str) -> None:
    provider.set_history(
        symbol,
        BarSeries(
            symbol=symbol,
            interval="1d",
            currency=currency,
            bars=tuple(
                Bar(
                    ts=datetime(day.year, day.month, day.day, tzinfo=UTC),
                    open=D(close),
                    high=D(close),
                    low=D(close),
                    close=D(close),
                    volume=1000,
                )
                for day, close in closes.items()
            ),
            adjusted_through=NOW.date(),
            source="fake",
        ),
    )


TWO_DAYS = {date(2025, 12, 30): "64.20", date(2026, 1, 2): "69.36"}


@pytest.fixture
def charted(
    db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> Instrument:
    """A stored stock with two days of history, shown in pounds."""
    set_up(db)
    fake_provider.set_rate("EUR", "GBP", D("0.838"))
    stock = add_stock("ZZZV.DE", "Made-up Wagen AG")
    bars(fake_provider, "ZZZV.DE", TWO_DAYS, "EUR")
    return stock


async def test_the_chart_is_answered_as_json_with_every_value_a_string(
    client: AsyncClient, charted: Instrument
) -> None:
    with time_machine.travel(NOW, tick=False):
        r = await client.get(f"/stocks/{charted.id}/chart.json", params={"range": "1M"})
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/json"
    answer = r.json()
    assert set(answer) == {
        "range",
        "direction",
        "points",
        "markers",
        "lines",
        "compared",
        "empty",
        "note",
        "title",
        "summary",
    }
    assert (answer["range"], answer["direction"], answer["empty"]) == ("1M", "up", None)
    assert answer["points"][-1] == {
        "t": "2026-01-02",
        "o": "69.36",
        "h": "69.36",
        "l": "69.36",
        "c": "69.36",
        "v": 1000,
        "label": "2 Jan 2026 · €69.36 ≈ £58.12",
        "tick": "2 Jan",
    }
    # No price is ever a number of the kind that cannot hold one exactly.
    assert not re.search(r'"[ohlc]":\s*[0-9]', r.text) and '"price": "' not in r.text


async def test_the_chart_json_carries_your_trades_your_cost_and_the_alerts(
    client: AsyncClient,
    db: sessionmaker[Session],
    charted: Instrument,
    fake_provider: FakeProvider,
) -> None:
    buy(db, charted.id, "EUR")
    bars(fake_provider, "ZZZV.DE", {date(2025, 12, 1): "10", **TWO_DAYS}, "EUR")
    with db.begin() as session:
        session.add(
            Alert(
                user_id=1,
                instrument_id=charted.id,
                direction="rises_to",
                threshold=D("76"),
                original_threshold=D("76"),
                status="active",
                created_at=NOW,
            )
        )
    with time_machine.travel(NOW, tick=False):
        answer = (await client.get(f"/stocks/{charted.id}/chart.json?range=6M")).json()
        assert answer["markers"] == [
            {"t": "2025-12-01", "price": "10", "side": "buy", "label": "Bought 3"}
        ]
        assert answer["lines"] == [
            {"kind": "cost", "price": "10", "label": "Cost €10.00"},
            {"kind": "alert", "price": "76", "label": "Sell €76.00"},
        ]
        # Of a portfolio that is not there, nothing can be said.
        r = await client.get(f"/stocks/{charted.id}/chart.json?range=6M&portfolio=99")
        assert r.status_code == 404


async def test_a_chart_with_no_history_says_so(
    client: AsyncClient, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    stock = add_stock("ZZZV.DE", "Made-up Wagen AG")
    fake_provider.fail_all(ProviderUnavailable("down"))
    r = await client.get(f"/stocks/{stock.id}/chart.json", params={"range": "6M"})
    assert r.status_code == 200
    answer = r.json()
    assert answer["points"] == []
    assert answer["empty"] == "There is no price history to show just now."
    # And the page says the same where the chart would be, with nothing to draw.
    text = unescape((await client.get(f"/stocks/{stock.id}")).text)
    assert "There is no price history to show just now.</p>" in text
    assert re.search(r'<div class="plot"[^>]* hidden>', text)


async def test_chart_labels_cannot_break_out_of_the_page(
    client: AsyncClient, charted: Instrument, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    attack = "</script><script>alert(1)</script>"
    other = add_stock("ZZZX", attack)
    bars(fake_provider, "ZZZX", TWO_DAYS, "EUR")
    with time_machine.travel(NOW, tick=False):
        r = await client.get(f"/stocks/{charted.id}/chart.json?range=1M&compare={other.id}")
        assert r.headers["content-type"] == "application/json"
        assert r.json()["compared"]["name"] == attack
        # A browser is told not to guess that it is anything else.
        assert r.headers["x-content-type-options"] == "nosniff"
        page = (await client.get(f"/stocks/{charted.id}?compare={other.id}")).text
    assert "<script>alert(1)" not in page and attack not in page
    assert "&lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;" in page


async def test_an_unknown_range_is_refused(client: AsyncClient, charted: Instrument) -> None:
    for asked in ("2W", "max", ""):
        r = await client.get(f"/stocks/{charted.id}/chart.json", params={"range": asked})
        assert r.status_code == 422, asked
    assert (await client.get(f"/stocks/{charted.id}?range=2W")).status_code == 422
    assert (await client.get(f"/stocks/{charted.id}?kind=bars")).status_code == 422


async def test_a_chart_of_what_is_not_stored_is_a_404(
    client: AsyncClient, charted: Instrument
) -> None:
    assert (await client.get("/stocks/99/chart.json")).status_code == 404
    r = await client.get(f"/stocks/{charted.id}/chart.json?compare=99")
    assert r.status_code == 404
    assert (await client.get(f"/stocks/{charted.id}?compare=99")).status_code == 404


async def test_the_range_tabs_are_links_that_work_without_scripts(
    client: AsyncClient, charted: Instrument
) -> None:
    with time_machine.travel(NOW, tick=False):
        text = unescape((await client.get(f"/stocks/{charted.id}")).text)
    path = f"/stocks/{charted.id}"
    for range_, label in [
        ("1D", "1D"),
        ("5D", "5D"),
        ("1M", "1M"),
        ("YTD", "YTD"),
        ("1Y", "1Y"),
        ("5Y", "5Y"),
        ("MAX", "Max"),
    ]:
        assert f'<a href="{path}?range={range_}">{label}</a>' in text, range_
    # Six months is what a chart shows until another range is asked for.
    assert f'<a href="{path}?range=6M" class="on" aria-current="true">6M</a>' in text
    assert f'<a href="{path}?range=6M" class="on" aria-current="true">Line</a>' in text
    assert f'<a href="{path}?range=6M&kind=candles">Candles</a>' in text
    assert f'<a href="{path}?range=6M&volume=1">Volume</a>' in text


async def test_candles_and_the_volume_pane_are_remembered_in_the_address(
    client: AsyncClient, charted: Instrument
) -> None:
    path = f"/stocks/{charted.id}"
    with time_machine.travel(NOW, tick=False):
        text = unescape((await client.get(f"{path}?range=1Y&kind=candles&volume=1")).text)
    # Every other choice is kept by each link.
    assert f'<a href="{path}?range=5Y&kind=candles&volume=1">5Y</a>' in text
    assert f'<a href="{path}?range=1Y&volume=1">Line</a>' in text
    on = 'class="on" aria-current="true"'
    assert f'<a href="{path}?range=1Y&kind=candles" {on}>Volume</a>' in text
    plot = re.search(r'<div class="plot"[^>]*>', text)
    assert plot is not None
    assert 'data-kind="candles"' in plot[0] and "data-volume" in plot[0]
    assert f'data-url="{path}/chart.json?range=1Y"' in plot[0]


async def test_the_chart_is_a_picture_with_a_name_and_a_sentence_for_who_cannot_see_it(
    client: AsyncClient, charted: Instrument
) -> None:
    with time_machine.travel(NOW, tick=False):
        text = unescape((await client.get(f"/stocks/{charted.id}?range=1M")).text)
    assert 'role="img" aria-label="Price chart of Made-up Wagen AG over the last month"' in text
    assert '<p class="summary">From €64.20 on 30 Dec 2025 to €69.36 on 2 Jan 2026.</p>' in text
    # The chart is in the left column of the page's body, and its scripts come with it.
    assert re.search(r'<div class="body">\s*<div class="chart" id="chart"', text)
    assert '<script src="/static/vendor/echarts.custom.min.js" defer></script>' in text
    assert '<script src="/static/js/chart.js" defer></script>' in text


async def test_the_chart_script_is_served(client: AsyncClient) -> None:
    r = await client.get("/static/js/chart.js")
    assert r.status_code == 200 and "javascript" in r.headers["content-type"]


async def test_a_change_of_range_with_scripts_on_swaps_the_chart_alone(
    client: AsyncClient, charted: Instrument
) -> None:
    with time_machine.travel(NOW, tick=False):
        r = await client.get(
            f"/stocks/{charted.id}?range=1M",
            headers={"HX-Request": "true", "HX-Target": "chart"},
        )
    assert r.status_code == 200
    assert r.text.lstrip().startswith('<div class="chart" id="chart"')
    assert "<html" not in r.text and "<h1" not in r.text
    # The links say which part of the page they change, once, for all of them.
    assert 'hx-boost="true" hx-target="#chart" hx-select="#chart"' in r.text


async def test_comparing_names_both_and_offers_to_stop(
    client: AsyncClient, charted: Instrument, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    other = add_stock("ZZZDAX", "Made-up Index", kind="index")
    bars(fake_provider, "ZZZDAX", TWO_DAYS, "EUR")
    path = f"/stocks/{charted.id}"
    with time_machine.travel(NOW, tick=False):
        plain = unescape((await client.get(f"{path}?range=1M&volume=1")).text)
        text = unescape((await client.get(f"{path}?range=1M&volume=1&compare={other.id}")).text)
    # The picker is the search, told where to come back to.
    assert f'<input type="hidden" name="then" value="compare:{charted.id}">' in plain
    assert "Stop comparing" not in plain
    assert "Made-up Index</span>" in text
    assert f'<a href="{path}?range=1M&volume=1">Stop comparing</a>' in text
    assert f'data-url="{path}/chart.json?range=1M&compare={other.id}"' in text
    assert f'<a href="{path}?range=1Y&volume=1&compare={other.id}">1Y</a>' in text
    # Two lines of percentages have no candles.
    assert "Candles" not in text
    assert (
        'aria-label="Change of Made-up Wagen AG and Made-up Index over the last month, in percent"'
        in text
    )


async def test_the_chart_uses_the_holdings_the_page_already_has(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    charted: Instrument,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR")
    fake_provider.set_historical_rate("EUR", "GBP", date(2025, 12, 1), D("0.85"))
    buy(db, charted.id, "EUR")
    summary = data.holdings.summary
    asked: list[tuple[Any, ...]] = []

    async def recording(*args: Any, **more: Any) -> Any:
        asked.append(args)
        return await summary(*args, **more)

    monkeypatch.setattr(data.holdings, "summary", recording)
    with time_machine.travel(NOW, tick=False):
        r = await client.get(f"/stocks/{charted.id}?range=1M")
    assert r.status_code == 200 and asked == [("GBP",)]


EMBEDDED = re.compile(r'<script type="application/json" id="chart-data">(.*?)</script>', re.DOTALL)


async def test_the_page_carries_what_its_chart_is_first_drawn_from(
    client: AsyncClient, charted: Instrument
) -> None:
    with time_machine.travel(NOW, tick=False):
        page = (await client.get(f"/stocks/{charted.id}?range=1M")).text
        answer = (await client.get(f"/stocks/{charted.id}/chart.json?range=1M")).json()
        swapped = await client.get(
            f"/stocks/{charted.id}?range=1M", headers={"HX-Request": "true", "HX-Target": "chart"}
        )
    (carried,) = EMBEDDED.findall(page)
    # Exactly what the route would have answered, so nothing need be fetched to draw it.
    assert json.loads(carried) == answer
    assert answer["points"][-1]["label"] == "2 Jan 2026 · €69.36 ≈ £58.12"
    # A chart swapped in later is fetched: the page's copy is of the first one only.
    assert "chart-data" not in swapped.text


async def test_a_stock_name_cannot_break_out_of_the_chart_data_in_the_page(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    set_up(db)
    attack = "</script><script>alert(1)</script>"
    stock = add_stock("ZZZX", attack)
    bars(fake_provider, "ZZZX", TWO_DAYS, "EUR")
    with time_machine.travel(NOW, tick=False):
        page = (await client.get(f"/stocks/{stock.id}?range=1M")).text
    assert "<script>alert(1)" not in page and attack not in page
    (carried,) = EMBEDDED.findall(page)
    assert "<" not in carried and ">" not in carried
    # And it is still the name, for whoever reads the data.
    assert json.loads(carried)["title"] == f"Price chart of {attack} over the last month"


async def test_a_history_that_cannot_be_had_is_asked_for_once_for_a_page(
    client: AsyncClient, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    stock = add_stock("ZZZV.DE", "Made-up Wagen AG")
    fake_provider.fail_all(ProviderUnavailable("down"))
    page = (await client.get(f"/stocks/{stock.id}")).text
    asked = [call for call in fake_provider.calls if call[0] == "get_history"]
    assert len(asked) == 1
    # The page carries the answer, empty as it is, so its script asks nobody again.
    (carried,) = EMBEDDED.findall(page)
    assert json.loads(carried)["points"] == []
    assert json.loads(carried)["empty"] == "There is no price history to show just now."


# --- your position, the alerts and your trades ---------------------------------------------


def golden(db: sessionmaker[Session], fake: FakeProvider) -> GoldenIds:
    set_up(db)
    with db.begin() as session:
        ids = store_golden_dashboard(session, fake, provider="fake")
        session.add(
            Alert(
                user_id=1,
                instrument_id=ids.zzze,
                direction="rises_to",
                threshold=D("66"),
                original_threshold=D("66"),
                status="active",
                created_at=NOW,
            )
        )
        return ids


def second_broker(db: sessionmaker[Session], fake: FakeProvider, ids: GoldenIds) -> None:
    """Ten more of the euro share at the other broker, paid in euros."""
    with db.begin() as session:
        session.add(
            Transaction(
                user_id=1,
                portfolio_id=ids.b,
                instrument_id=ids.zzze,
                side="buy",
                trade_date=date(2024, 1, 10),
                quantity=D("10"),
                price=D("50"),
                fee_currency="EUR",
                paid_currency="EUR",
                created_at=NOW,
            )
        )
    fake.set_historical_rate("EUR", "GBP", date(2024, 1, 10), D("0.86"))


def words(html: str) -> str:
    """What a page says, with its tags taken out and its spaces made single."""
    return " ".join(re.sub(r"<[^>]+>", " ", unescape(html)).split())


async def test_the_page_shows_position_key_figures_alerts_and_trades_in_reading_order(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    page = (await client.get(f"/stocks/{ids.zzze}")).text
    text = words(page)
    order = [
        page.index('class="chart"'),
        page.index("Your position"),
        page.index("Key figures"),
        page.index("<h2>Alerts</h2>"),
        page.index("Your trades"),
    ]
    assert order == sorted(order)
    # The side column holds the three sheets, and the trades are its sibling.
    side = page[page.index('<div class="side">') : page.index('<div class="ledger"')]
    assert side.count("<section") == 3 and 'id="key-figures"' in side

    assert "20 shares, €1,200.00 ≈ £1,080.00" in text
    assert "▲ up £220.00 (25.58%)" in text
    assert "£180.00 from the share price, £40.00 from the exchange rate" in text
    assert "Today ▲ up £10.80 (1.01%)" in text
    assert "Cost £860.00 (€1,000.00, €50.00 each, worked out by: First in, first out)" in text
    assert "You hold none of this." not in text

    assert "Sell when it rises to €66.00 €6.00 away (10%) Active" in text
    assert 'href="/alerts"' in page and "Manage alerts" in text

    assert "10 Jan 2024 Broker A Bought 20 €50.00 £860.00 your real rate: 1 EUR = 0.86 GBP" in text
    assert "Add a trade" in text


async def test_a_page_works_the_holdings_out_once_and_of_its_own_stock_alone(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = golden(db, fake_provider)
    summary = data.holdings.summary
    asked: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def recording(*args: Any, **more: Any) -> Any:
        asked.append((args, more))
        return await summary(*args, **more)

    monkeypatch.setattr(data.holdings, "summary", recording)
    fake_provider.calls.clear()
    assert (await client.get(f"/stocks/{ids.zzze}")).status_code == 200
    assert asked == [(("GBP",), {"instrument_id": ids.zzze})]
    # One price, of this stock: the header, the position and the alerts all read it.
    quotes = [call for call in fake_provider.calls if call[0] == "get_quotes"]
    assert quotes == [("get_quotes", ("ZZZE",))]


async def test_the_portfolio_switch_changes_the_position_only(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    second_broker(db, fake_provider, ids)
    page = (await client.get(f"/stocks/{ids.zzze}")).text
    assert "30 shares, €1,800.00 ≈ £1,620.00" in words(page)
    # Each choice is a link that works as a page, and asks for the position alone.
    assert f'href="/stocks/{ids.zzze}?portfolio={ids.b}"' in page
    assert f'hx-get="/stocks/{ids.zzze}/position?portfolio={ids.b}"' in page
    assert f'hx-get="/stocks/{ids.zzze}/position"' in page
    assert 'hx-target="#position"' in page

    part = await client.get(f"/stocks/{ids.zzze}/position?portfolio={ids.b}")
    assert part.status_code == 200
    assert part.text.lstrip().startswith('<section id="position"')
    text = words(part.text)
    assert "10 shares, €600.00 ≈ £540.00" in text and "▲ up £110.00" in text
    assert "(estimated)" in text
    # Only the position: no page round it, no chart, no trades.
    assert "<html" not in part.text and "Your trades" not in text and "chart" not in part.text
    assert 'aria-current="true">Broker B<' in part.text

    # Without scripts the same choice is the page's, and the trades stay those of all.
    whole = words((await client.get(f"/stocks/{ids.zzze}?portfolio={ids.b}")).text)
    assert "10 shares, €600.00 ≈ £540.00" in whole
    assert "Broker A Bought 20" in whole and "Broker B Bought 10" in whole


async def test_a_position_in_a_portfolio_or_of_a_stock_that_is_not_there_is_a_404(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    assert (await client.get(f"/stocks/{ids.zzze}/position?portfolio=999")).status_code == 404
    assert (await client.get(f"/stocks/{ids.zzze}?portfolio=999")).status_code == 404
    assert (await client.get("/stocks/999/position")).status_code == 404


async def test_a_stock_nobody_holds_says_so_and_still_measures_its_alerts(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    add_stock: AddStock,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_up(db)
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR")
    fake_provider.set_rate("EUR", "GBP", D("0.838"))
    stock = add_stock("ZZZV.DE", "Made-up Wagen AG")
    with db.begin() as session:
        session.add(
            Alert(
                user_id=1,
                instrument_id=stock.id,
                direction="rises_to",
                threshold=D("76"),
                original_threshold=D("76"),
                status="active",
                created_at=NOW,
            )
        )

    async def never(*args: Any, **more: Any) -> Any:
        raise AssertionError("the holdings were worked out for a stock that is not held")

    monkeypatch.setattr(data.holdings, "summary", never)
    fake_provider.calls.clear()
    page = (await client.get(f"/stocks/{stock.id}")).text
    text = words(page)
    assert "Your position You hold none of this." in text
    assert "Watch when it rises to €76.00 €6.64 away (9.57%) Active" in text
    assert "You have no trades in this." in text
    assert '<span class="now">€69.36</span>' in unescape(page)
    # The price was asked for once, for the header and the alerts both.
    assert [call for call in fake_provider.calls if call[0] == "get_quotes"] == [
        ("get_quotes", ("ZZZV.DE",))
    ]
    part = await client.get(f"/stocks/{stock.id}/position")
    assert "You hold none of this." in part.text


async def test_a_stock_with_no_alert_says_so(
    client: AsyncClient, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR")
    stock = add_stock("ZZZV.DE")
    assert "There are no alerts on this." in words((await client.get(f"/stocks/{stock.id}")).text)


async def test_what_could_not_be_worked_out_is_said_in_the_position(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    set_up(db, display="USD")
    fake_provider.set_rate("EUR", "USD", D("1.25"))
    text = words((await client.get(f"/stocks/{ids.zzze}")).text)
    assert "20 shares, €1,200.00 ≈ US$1,500.00" in text
    assert "Made-up Euro Co in Broker A is left out of the gain since you bought." in text
    assert "It is worth US$1,500.00 at today's price, which is not in the total." in text
    assert "Cost €1,000.00, €50.00 each, worked out by: First in, first out" in text


async def test_the_position_is_read_off_the_event_loop(
    client: AsyncClient,
    db: sessionmaker[Session],
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = golden(db, fake_provider)
    loop = threading.get_ident()
    seen: list[bool] = []
    real = stock_view.trade_rows

    def watched(*args: Any, **more: Any) -> Any:
        seen.append(threading.get_ident() == loop)
        return real(*args, **more)

    monkeypatch.setattr(stock_view, "trade_rows", watched)
    assert (await client.get(f"/stocks/{ids.zzze}")).status_code == 200
    assert seen == [False]


# --- the key figures -----------------------------------------------------------------------


def figures_of(html: str) -> dict[str, str]:
    """The rows of the key figures in a page or a part of one: each name and its value."""
    block = html[html.index('id="key-figures"') :]
    block = block[: block.index("</section>")]
    return {
        unescape(label): unescape(value)
        for label, value in re.findall(r"<dt>([^<]*)</dt>\s*<dd>([^<]*)</dd>", block)
    }


def key_block(html: str) -> str:
    start = html.index('<section id="key-figures"')
    return html[start : html.index("</section>", start)]


def count(provider: FakeProvider, method: str) -> int:
    return sum(1 for name, _ in provider.calls if name == method)


def days_bars(provider: FakeProvider, symbol: str, currency: str) -> None:
    """A year's low and high, and today's bar with an open, a range and a volume."""
    provider.set_history(
        symbol,
        BarSeries(
            symbol=symbol,
            interval="1d",
            currency=currency,
            bars=(
                Bar(
                    ts=datetime(2025, 6, 10, tzinfo=UTC),
                    open=D("41"),
                    high=D("75.125"),
                    low=D("40"),
                    close=D("70"),
                    volume=900,
                ),
                Bar(
                    ts=datetime(2026, 1, 2, tzinfo=UTC),
                    open=D("59.5"),
                    high=D("61"),
                    low=D("59"),
                    close=D("60"),
                    volume=1_240_000,
                ),
            ),
            adjusted_through=NOW.date(),
            source="fake",
        ),
    )


@time_machine.travel(NOW, tick=False)
async def test_the_key_figures_are_on_the_page_each_with_its_value(
    client: AsyncClient,
    app: Any,
    db: sessionmaker[Session],
    fake_provider: FakeProvider,
) -> None:
    ids = golden(db, fake_provider)
    days_bars(fake_provider, "ZZZE", "EUR")
    fake_provider.set_fundamentals(
        "ZZZE", market_cap=D("38190000000"), currency="EUR", trailing_pe=D("32.31")
    )
    with db.begin() as session:
        session.add(
            CorporateAction(
                instrument_id=ids.zzze,
                type="dividend",
                ex_date=date(2025, 9, 15),
                amount=D("1.20"),
                currency="EUR",
                source="fake",
                status="applied",
                detected_at=NOW,
            )
        )

    first = await client.get(f"/stocks/{ids.zzze}")
    # The golden price is 60 with a previous close of 59.40; the dividend is 2% of it.
    # Nothing says the market has closed, so the day's volume so far is not shown.
    assert figures_of(first.text) == {
        "Open": "€59.50",
        "Previous close": "€59.40",
        "Today's range": "€59.00 to €61.00",
        "52-week range": "€40.00 to €75.125",
        "Dividend yield": "2%",
    }
    assert "worked out from the dividends stored here" in words(key_block(first.text))
    # The chart fetched the daily bars; the figures read them and asked nobody again.
    assert count(fake_provider, "get_history") == 1

    await app.state.data.fundamentals.settle()
    again = figures_of((await client.get(f"/stocks/{ids.zzze}")).text)
    assert list(again) == [
        "Open",
        "Previous close",
        "Today's range",
        "52-week range",
        "Market value",
        "Price to earnings",
        "Dividend yield",
    ]
    # At the rate the position is valued at: one euro buys 0.90 pounds.
    assert (again["Market value"], again["Price to earnings"]) == ("€38.19B ≈ £34.37B", "32.31")


@time_machine.travel(NOW, tick=False)
async def test_the_first_view_shows_no_market_value_starts_one_fetch_and_the_next_view_has_it(
    client: AsyncClient,
    app: Any,
    charted: Instrument,
    fake_provider: FakeProvider,
) -> None:
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR")
    fake_provider.set_fundamentals(
        "ZZZV.DE", market_cap=D("38190000000"), currency="EUR", trailing_pe=D("32.31")
    )
    i = charted.id

    first = await client.get(f"/stocks/{i}")
    assert "Market value" not in first.text and "Price to earnings" not in first.text
    block = key_block(first.text)
    assert f'hx-get="/stocks/{i}/key-figures?try=1"' in block
    assert 'hx-trigger="load delay:3s"' in block and 'hx-swap="outerHTML"' in block

    await app.state.data.fundamentals.settle()
    again = await client.get(f"/stocks/{i}/key-figures?try=1")
    assert again.status_code == 200
    # The part alone, to be put in the place of the old one.
    assert again.text.lstrip().startswith('<section id="key-figures"') and "<html" not in again.text
    assert "€38.19B ≈ £32B" in words(again.text)
    assert "32.31" in again.text and "hx-trigger" not in again.text and "hx-get" not in again.text
    assert "Market value and price to earnings as of 2 Jan 2026, from Fake." in words(again.text)
    assert count(fake_provider, "get_fundamentals") == 1

    # A page looked at again within the day asks no source, and has nothing to wait for.
    later = await client.get(f"/stocks/{i}")
    assert "€38.19B" in later.text and "hx-trigger" not in key_block(later.text)
    await app.state.data.fundamentals.settle()
    assert count(fake_provider, "get_fundamentals") == 1


@time_machine.travel(NOW, tick=False)
async def test_the_key_figures_keep_asking_while_a_fetch_is_under_way_and_then_stop(
    client: AsyncClient,
    app: Any,
    charted: Instrument,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR")
    answer = asyncio.Event()

    async def slow(symbol: str) -> Fundamentals:
        fake_provider.calls.append(("get_fundamentals", (symbol,)))
        await answer.wait()
        return Fundamentals(
            market_cap=D("38190000000"),
            market_cap_currency="EUR",
            trailing_pe=None,
            as_of=NOW,
            source="fake",
        )

    monkeypatch.setattr(fake_provider, "get_fundamentals", slow)
    i = charted.id

    first = await client.get(f"/stocks/{i}")
    assert f'hx-get="/stocks/{i}/key-figures?try=1"' in first.text
    # Still under way: each answer asks once more, one further on.
    second = await client.get(f"/stocks/{i}/key-figures?try=1")
    assert f'hx-get="/stocks/{i}/key-figures?try=2"' in second.text
    assert 'hx-trigger="load delay:3s"' in second.text and "Market value" not in second.text
    fourth = await client.get(f"/stocks/{i}/key-figures?try=4")
    assert f'hx-get="/stocks/{i}/key-figures?try=5"' in fourth.text
    # The fifth is the last: a source that never answers is not waited for for ever.
    fifth = await client.get(f"/stocks/{i}/key-figures?try=5")
    assert fifth.status_code == 200
    assert "hx-get" not in fifth.text and "hx-trigger" not in fifth.text
    # Nor does a page looked at meanwhile start a second fetch.
    assert "key-figures?try=1" in (await client.get(f"/stocks/{i}")).text
    assert count(fake_provider, "get_fundamentals") == 1

    answer.set()
    await app.state.data.fundamentals.settle()
    settled = await client.get(f"/stocks/{i}/key-figures?try=2")
    assert "€38.19B" in settled.text and "hx-trigger" not in settled.text
    assert count(fake_provider, "get_fundamentals") == 1


@time_machine.travel(NOW, tick=False)
async def test_a_stock_the_source_has_nothing_for_does_not_go_on_asking(
    client: AsyncClient, app: Any, charted: Instrument, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR")
    i = charted.id
    # The fake has no market value and no price to earnings for it: an answer all the same.
    first = await client.get(f"/stocks/{i}")
    assert "key-figures?try=1" in first.text
    await app.state.data.fundamentals.settle()

    part = (await client.get(f"/stocks/{i}/key-figures?try=1")).text
    assert "hx-trigger" not in part and "Market value" not in part
    assert "Market value and price to earnings as of" not in part
    assert "hx-trigger" not in key_block((await client.get(f"/stocks/{i}")).text)
    await app.state.data.fundamentals.settle()
    assert count(fake_provider, "get_fundamentals") == 1


@time_machine.travel(NOW, tick=False)
async def test_a_source_that_fails_for_fundamentals_leaves_the_page_whole(
    client: AsyncClient,
    app: Any,
    db: sessionmaker[Session],
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = golden(db, fake_provider)
    days_bars(fake_provider, "ZZZE", "EUR")

    async def down(symbol: str) -> Fundamentals:
        fake_provider.calls.append(("get_fundamentals", (symbol,)))
        raise ProviderUnavailable("made-up outage")

    monkeypatch.setattr(fake_provider, "get_fundamentals", down)

    first = await client.get(f"/stocks/{ids.zzze}")
    await app.state.data.fundamentals.settle()
    again = await client.get(f"/stocks/{ids.zzze}")
    part = await client.get(f"/stocks/{ids.zzze}/key-figures?try=1")

    for answer in (first, again, part):
        assert answer.status_code == 200
        assert "Market value" not in answer.text
        assert figures_of(answer.text)["Previous close"] == "€59.40"
    assert "20 shares, €1,200.00 ≈ £1,080.00" in words(again.text)
    # Asked once, and left alone for a while: nothing is waited for either.
    assert "hx-trigger" not in key_block(again.text) and "hx-trigger" not in part.text
    assert count(fake_provider, "get_fundamentals") == 1


@time_machine.travel(NOW, tick=False)
async def test_a_stock_with_no_figures_at_all_says_so(
    client: AsyncClient, app: Any, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    stock = add_stock("ZZZQ")
    page = (await client.get(f"/stocks/{stock.id}")).text
    await app.state.data.fundamentals.settle()
    assert figures_of(page) == {}
    assert "There are no key figures for this just now." in key_block(page)


@time_machine.travel(NOW, tick=False)
async def test_a_pence_share_has_its_key_prices_in_pence_and_its_market_value_in_pounds(
    client: AsyncClient, app: Any, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    share = add_stock("ZZZP", currency="GBP", scale=100, mic="XLON")
    # Closed, and the bars are fetched after that: they are the whole day's.
    fake_provider.set_quote(
        "ZZZP",
        D("0.742"),
        "GBP",
        NOW - timedelta(minutes=25),
        D("0.738"),
        market_state="closed",
    )
    fake_provider.set_fundamentals(
        "ZZZP", market_cap=D("20000000000"), currency="GBP", trailing_pe=None
    )
    fake_provider.set_history(
        "ZZZP",
        BarSeries(
            symbol="ZZZP",
            interval="1d",
            currency="GBP",
            bars=(
                Bar(
                    ts=datetime(2026, 1, 2, tzinfo=UTC),
                    open=D("0.74"),
                    high=D("0.746"),
                    low=D("0.739"),
                    close=D("0.742"),
                    volume=950_500,
                ),
            ),
            adjusted_through=NOW.date(),
            source="fake",
        ),
    )
    await client.get(f"/stocks/{share.id}")
    await app.state.data.fundamentals.settle()

    assert figures_of((await client.get(f"/stocks/{share.id}/key-figures")).text) == {
        "Open": "74p",
        "Previous close": "73.8p",
        "Today's range": "73.9p to 74.6p",
        "52-week range": "73.9p to 74.6p",
        "Volume": "950.5K",
        "Market value": "£20B",
    }


async def test_the_key_figures_of_a_stock_that_is_not_stored_are_a_404(
    client: AsyncClient,
) -> None:
    assert (await client.get("/stocks/999/key-figures")).status_code == 404
    assert (await client.get("/stocks/999/key-figures?try=3")).status_code == 404


async def test_a_number_of_tries_that_is_no_number_is_refused(
    client: AsyncClient, add_stock: AddStock
) -> None:
    stock = add_stock("ZZZQ")
    assert (await client.get(f"/stocks/{stock.id}/key-figures?try=many")).status_code == 422
    assert (await client.get(f"/stocks/{stock.id}/key-figures?try=-1")).status_code == 422


@time_machine.travel(NOW, tick=False)
async def test_a_key_figure_cannot_break_out_of_the_page(
    client: AsyncClient,
    app: Any,
    charted: Instrument,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR")
    fake_provider.set_fundamentals(
        "ZZZV.DE", market_cap=D("38190000000"), currency="EUR", trailing_pe=None
    )
    monkeypatch.setattr(
        app.state.data.quotes, "source_name", lambda provider_id: "<script>alert(1)</script>"
    )
    await client.get(f"/stocks/{charted.id}")
    await app.state.data.fundamentals.settle()
    part = (await client.get(f"/stocks/{charted.id}/key-figures")).text
    assert "<script>" not in part and "&lt;script&gt;" in part


@time_machine.travel(NOW, tick=False)
async def test_a_price_above_a_bar_from_earlier_in_the_day_widens_the_days_range(
    client: AsyncClient, app: Any, charted: Instrument, fake_provider: FakeProvider
) -> None:
    days_bars(fake_provider, "ZZZV.DE", "EUR")
    # The market is open, and the price is above the high the bar was fetched with.
    fake_provider.set_quote("ZZZV.DE", D("62"), "EUR", market_state="regular")

    rows = figures_of((await client.get(f"/stocks/{charted.id}")).text)

    assert rows["Today's range"] == "€59.00 to €62.00"
    assert "Volume" not in rows
    await app.state.data.fundamentals.settle()


async def test_on_a_saturday_the_range_is_named_as_fridays(
    client: AsyncClient, app: Any, charted: Instrument, fake_provider: FakeProvider
) -> None:
    days_bars(fake_provider, "ZZZV.DE", "EUR")
    friday_close = datetime(2026, 1, 2, 16, 35, tzinfo=UTC)
    fake_provider.set_quote("ZZZV.DE", D("60"), "EUR", friday_close, market_state="closed")

    with time_machine.travel(datetime(2026, 1, 3, 12, 0, tzinfo=UTC), tick=False):
        rows = figures_of((await client.get(f"/stocks/{charted.id}")).text)
        await app.state.data.fundamentals.settle()

    assert "Today's range" not in rows
    assert rows["Range on Friday 2 January"] == "€59.00 to €61.00"
    assert rows["Open on Friday 2 January"] == "€59.50"
    # Fetched after the close: the day's own volume.
    assert rows["Volume"] == "1.24M"


async def test_the_key_figures_asked_for_again_ask_no_source_for_a_price(
    client: AsyncClient, app: Any, charted: Instrument, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR", prev_close=D("68"))
    with time_machine.travel(NOW, tick=False) as clock:
        await client.get(f"/stocks/{charted.id}")
        await app.state.data.fundamentals.settle()
        asked = count(fake_provider, "get_quotes")
        # Long after the price would be asked for again by a page.
        clock.shift(timedelta(minutes=10))

        part = await client.get(f"/stocks/{charted.id}/key-figures?try=1")

    assert figures_of(part.text)["Previous close"] == "€68.00"
    assert count(fake_provider, "get_quotes") == asked


# --- the alerts: the track, a row each, and changing them in place -------------------------

HX = {"HX-Request": "true"}
# Each mark of the track: what it is, where along the line, and what it says.
MARKS = re.compile(
    r'<(?:line|circle) class="(cost|target|price)" (?:x1|cx)="([0-9.]+)%"[^>]*>'
    r"<title>([^<]*)</title>"
)
# Wednesday 4 March 2026: New York opens at 14:30 UTC.
SPLIT_DAY = date(2026, 3, 4)
BEFORE_THE_OPEN = datetime(2026, 3, 4, 13, 0, tzinfo=UTC)
AFTER_THE_OPEN = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)
OLD_PRICE = (
    "Made-up Inc split today. Until a price from today arrives, the price shown is from before "
    "the split."
)


def alert_on(db: sessionmaker[Session], instrument_id: int, **more: Any) -> int:
    """An alert put straight into the table: rises to 76 unless told otherwise."""
    values: dict[str, Any] = {"direction": "rises_to", "threshold": D("76"), "created_at": NOW}
    values |= more
    values.setdefault("original_threshold", values["threshold"])
    with db.begin() as session:
        row = Alert(user_id=1, instrument_id=instrument_id, **values)
        session.add(row)
        session.flush()
        return row.id


def bought(
    db: sessionmaker[Session], instrument_id: int, quantity: str, price: str, currency: str = "EUR"
) -> None:
    with db.begin() as session:
        portfolio = portfolios.find_portfolio(
            session, "Made-up account"
        ) or portfolios.create_portfolio(session, "Made-up account", now=NOW)
        session.add(
            Transaction(
                user_id=1,
                portfolio_id=portfolio.id,
                instrument_id=instrument_id,
                side="buy",
                trade_date=date(2025, 12, 1),
                quantity=D(quantity),
                price=D(price),
                fee_currency=currency,
                paid_currency=currency,
                created_at=NOW,
            )
        )


def alert_lines_of(chart: dict[str, Any]) -> list[tuple[str, str]]:
    return [(line["price"], line["label"]) for line in chart["lines"] if line["kind"] == "alert"]


@pytest.fixture
def wagen(
    db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> Instrument:
    """A share in euros at 69.36 as of ``NOW``, with two days of history, shown in euros."""
    set_up(db, display="EUR")
    fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR", NOW, prev_close=D("68"))
    stock = add_stock("ZZZV.DE", "Made-up Wagen AG")
    bars(fake_provider, "ZZZV.DE", TWO_DAYS, "EUR")
    return stock


async def test_the_track_and_its_sentence_are_on_the_page(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    """G23, with the sentence of G1."""
    bought(db, wagen.id, "20", "50")
    alert_on(db, wagen.id, direction="falls_to", threshold=D("60"))
    alert_on(db, wagen.id)
    page = unescape((await client.get(f"/stocks/{wagen.id}")).text)
    section = page[page.index('<section id="stock-alerts"') :]
    section = section[: section.index("</section>")]
    assert MARKS.findall(section) == [
        ("cost", "0", "Cost €50.00"),
        ("target", "38.5", "Warn me €60.00"),
        ("price", "74.5", "Price €69.36"),
        ("target", "100", "Sell €76.00"),
    ]
    # The price and the cost are named on the line itself, for a screen with no pointer.
    assert '<text class="lab now" x="74.5%" y="10" text-anchor="middle">Price €69.36</text>' in (
        section
    )
    assert '<text class="lab" x="0%" y="45" text-anchor="start">Cost €50.00</text>' in section
    assert section.count("<text") == 2
    # No inline style: the drawing is the server's, in the page's own colours.
    assert "<svg" in section and "style=" not in section
    text = words(section)
    assert "€6.64 to go before your sell reminder (9.57%)" in text
    # The same marks, in words, for whoever cannot see the line.
    assert "Cost €50.00 Warn me €60.00 Price €69.36 Sell €76.00" in text
    assert "Warn me when it falls to €60.00 €9.36 away (13.49%) Active" in text
    assert "Sell when it rises to €76.00 €6.64 away (9.57%) Active" in text
    # The track is under the heading and over the rows.
    order = [section.index("<h2>"), section.index("<svg"), section.index("to go before")]
    assert order == sorted(order) and order[-1] < section.index("Warn me when it falls")


async def test_a_stock_with_no_price_target_has_no_track(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    alert_on(db, wagen.id, kind="pct_day", direction="moves", threshold=D("5"))
    with time_machine.travel(NOW, tick=False):
        page = (await client.get(f"/stocks/{wagen.id}")).text
    section = page[page.index('<section id="stock-alerts"') :]
    assert "<svg" not in section[: section.index("</section>")]
    # 69.36 less 68, over 68, is 2%, of the 5% it waits for.
    assert "Moves 5% in a day moved 2% of 5% today Active" in words(page)


async def test_adding_an_alert_in_place_redraws_the_section_and_the_chart(
    client: AsyncClient, wagen: Instrument
) -> None:
    with time_machine.travel(NOW, tick=False):
        page = unescape((await client.get(f"/stocks/{wagen.id}?range=1M&kind=candles")).text)
        # The chart asks for itself again, as it is, when the alerts of the page change.
        assert (
            f'id="chart" hx-get="/stocks/{wagen.id}?range=1M&kind=candles" '
            'hx-trigger="alerts-changed from:body"' in page
        )
        chart = f"/stocks/{wagen.id}/chart.json?range=1M"
        assert alert_lines_of((await client.get(chart)).json()) == []

        r = await client.post(
            "/alerts",
            data={
                "instrument_id": str(wagen.id),
                "where": "stock",
                "direction": "rises_to",
                "price": "76",
            },
            headers=HX,
        )
        assert r.status_code == 200 and r.headers["HX-Trigger"] == "alerts-changed"
        assert r.headers["HX-Retarget"] == "#stock-alerts"
        section = unescape(r.text)
        assert '<section id="stock-alerts"' in section and "<html" not in section
        assert "Watch when it rises to €76.00 €6.64 away (9.57%) Active" in words(section)
        assert MARKS.findall(section) == [
            ("price", "0", "Price €69.36"),
            ("target", "100", "Watch €76.00"),
        ]
        assert "€6.64 to go before your watch alert (9.57%)" in words(section)

        # What the chart is then answered with has the new line.
        again = await client.get(
            f"/stocks/{wagen.id}?range=1M&kind=candles",
            headers={**HX, "HX-Target": "chart"},
        )
        assert again.text.lstrip().startswith('<div class="chart" id="chart"')
        assert alert_lines_of((await client.get(chart)).json()) == [("76", "Watch €76.00")]


async def test_each_alert_can_be_changed_from_its_row(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    one = alert_on(db, wagen.id)
    page = unescape((await client.get(f"/stocks/{wagen.id}")).text)
    assert f'action="/alerts/{one}/pause" hx-post="/alerts/{one}/pause"' in page
    assert '<input type="hidden" name="where" value="stock">' in page
    editing = f"/alerts/form?alert_id={one}&where=stock"
    assert f'href="{editing}" hx-get="{editing}" hx-target="#stock-alert-{one} .alert-form"' in page
    assert f'hx-delete="/alerts/{one}?where=stock"' in page
    assert 'hx-confirm="Delete this alert?"' in page
    text = words(page)
    for wording in ("Pause", "Edit", "Delete", "Add an alert", "Manage alerts"):
        assert wording in text, wording

    # The form opens in the row's own place, and what it saves is answered with its row.
    form = await client.get(editing, headers=HX)
    assert form.status_code == 200 and 'value="76"' in form.text
    r = await client.post(
        f"/alerts/{one}",
        data={"where": "stock", "direction": "rises_to", "price": "80"},
        headers=HX,
    )
    assert r.status_code == 200 and r.headers["HX-Trigger"] == "alerts-changed"
    assert "Watch when it rises to €80.00" in words(r.text)


async def test_pausing_from_the_stock_page_keeps_its_line_on_the_chart(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    one = alert_on(db, wagen.id)
    chart = f"/stocks/{wagen.id}/chart.json?range=1M"
    with time_machine.travel(NOW, tick=False):
        # The page it is paused on: every distance is measured from the price it showed.
        await client.get(f"/stocks/{wagen.id}")
        r = await client.post(f"/alerts/{one}/pause", data={"where": "stock"}, headers=HX)
        assert r.status_code == 200
        # Its row, for the place its button asked for, and the track for its own: not
        # the section, so that a form open in it stays open.
        assert "HX-Retarget" not in r.headers
        assert r.headers["HX-Trigger"] == "alerts-changed"
        assert r.text.lstrip().startswith(f'<div id="stock-alert-row-{one}"')
        assert '<div id="stock-alerts-track" hx-swap-oob="true">' in r.text
        assert '<section id="stock-alerts"' not in r.text and "<tr" not in r.text
        text = words(r.text)
        assert "Watch when it rises to €76.00 €6.64 away (9.57%) Paused" in text
        assert f'hx-post="/alerts/{one}/resume"' in r.text and "Resume" in text
        # A paused target is still a target: on the track and on the chart.
        assert ("target", "100", "Watch €76.00") in MARKS.findall(unescape(r.text))
        assert alert_lines_of((await client.get(chart)).json()) == [("76", "Watch €76.00")]

        r = await client.post(f"/alerts/{one}/resume", data={"where": "stock"}, headers=HX)
        assert "€6.64 away (9.57%) Active" in words(r.text)

    # Without scripts the browser is sent back to the stock's page, at its alerts.
    r = await client.post(f"/alerts/{one}/pause", data={"where": "stock"})
    assert r.status_code == 303
    assert r.headers["location"] == f"/stocks/{wagen.id}#stock-alerts"
    # From the Alerts page it is answered as it was: with the row of its table.
    r = await client.post(f"/alerts/{one}/resume", headers=HX)
    assert (
        r.status_code == 200 and r.text.lstrip().startswith("<tr") and "HX-Trigger" not in r.headers
    )
    assert (await client.post("/alerts/999/pause", data={"where": "stock"})).status_code == 404


async def test_a_fired_alert_has_no_line_and_can_be_switched_back_on(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    one = alert_on(db, wagen.id, status="fired", last_fired_at=NOW)
    chart = f"/stocks/{wagen.id}/chart.json?range=1M"
    with time_machine.travel(NOW, tick=False):
        page = unescape((await client.get(f"/stocks/{wagen.id}")).text)
        section = page[page.index('<section id="stock-alerts"') :]
        section = section[: section.index("</section>")]
        # Nothing is waited for: no line on the chart, and no track.
        assert "<svg" not in section
        assert alert_lines_of((await client.get(chart)).json()) == []
        assert "Watch when it rises to €76.00 €6.64 away (9.57%) Fired 2 Jan 2026, 15:00 UTC" in (
            words(section)
        )
        assert f'hx-post="/alerts/{one}/switch_on"' in section
        assert "Switch back on" in words(section)

        r = await client.post(f"/alerts/{one}/switch_on", data={"where": "stock"}, headers=HX)
        assert r.status_code == 200 and r.headers["HX-Trigger"] == "alerts-changed"
        assert "€6.64 away (9.57%) Active" in words(r.text)
        assert alert_lines_of((await client.get(chart)).json()) == [("76", "Watch €76.00")]


async def test_deleting_from_the_stock_page_answers_with_its_alerts(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    one = alert_on(db, wagen.id)
    other = alert_on(db, wagen.id, direction="falls_to", threshold=D("60"))
    chart = f"/stocks/{wagen.id}/chart.json?range=1M"
    with time_machine.travel(NOW, tick=False):
        r = await client.delete(f"/alerts/{one}?where=stock", headers=HX)
        assert r.status_code == 200 and r.headers["HX-Trigger"] == "alerts-changed"
        # Its row is taken out and the track drawn again: no other row is sent, and
        # nothing of what adds an alert.
        assert "HX-Retarget" not in r.headers
        assert r.text.lstrip().startswith('<div id="stock-alerts-track" hx-swap-oob="true">')
        assert "stock-alert-row-" not in r.text and "<section" not in r.text
        assert alert_lines_of((await client.get(chart)).json()) == [("60", "Buy €60.00")]
        r = await client.delete(f"/alerts/{other}?where=stock", headers=HX)
        # The last one: the track and the rows, which say there is none.
        assert r.headers["HX-Retarget"] == "#stock-alerts-list"
        assert "There are no alerts on this." in words(r.text)
    # One that is not there is a 404 from here too, and from the Alerts page nothing changed.
    assert (await client.delete(f"/alerts/{one}?where=stock", headers=HX)).status_code == 404
    with db() as session:
        assert session.get(Alert, one) is None and session.get(Alert, other) is None


async def test_a_followed_cost_is_a_line_and_a_days_move_is_not(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    """G16: 20 at €50 and 20 at €70 cost €60 each, and 20% above that is €72."""
    bought(db, wagen.id, "20", "50")
    bought(db, wagen.id, "20", "70")
    alert_on(db, wagen.id, kind="pct_cost", threshold=D("72"), follow_pct=D("20"))
    alert_on(db, wagen.id, kind="pct_day", direction="moves", threshold=D("5"))
    # One that waits for a cost has no price to be drawn at.
    alert_on(
        db,
        wagen.id,
        kind="pct_cost",
        direction="falls_to",
        threshold=D("54"),
        follow_pct=D("10"),
        target_known=False,
    )
    with time_machine.travel(NOW, tick=False):
        chart = (await client.get(f"/stocks/{wagen.id}/chart.json?range=1M")).json()
        assert alert_lines_of(chart) == [("72", "Sell €72.00")]
        page = unescape((await client.get(f"/stocks/{wagen.id}")).text)
    text = words(page)
    # Each row is one whole sentence of its own (pre-flight ruling 119).
    assert "Sell when it rises to €72.00, 20% above your cost €2.64 away (3.81%) Active" in text
    assert "Moves 5% in a day moved 2% of 5% today Active" in text
    assert (
        "Warn me when it falls 10% below your cost No cost to follow just now: nothing is held, "
        "or its cost cannot be worked out" in text
    )
    assert [(kind, label) for kind, _at, label in MARKS.findall(page)] == [
        ("cost", "Cost €60.00"),
        ("price", "Price €69.36"),
        ("target", "Sell €72.00"),
    ]


async def test_a_target_a_split_made_reads_the_same_on_the_line_the_row_and_the_form(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    """G29: US$40 after a 3-for-1."""
    set_up(db, display="USD")
    fake_provider.set_quote("ZZZU", D("12.50"), "USD")
    stock = add_stock("ZZZU", "Made-up Inc", currency="USD")
    bars(fake_provider, "ZZZU", {date(2025, 12, 30): "12.40", date(2026, 1, 2): "12.50"}, "USD")
    one = alert_on(db, stock.id, threshold=D("13.333333"), original_threshold=D("40"))
    with time_machine.travel(NOW, tick=False):
        chart = (await client.get(f"/stocks/{stock.id}/chart.json?range=1M")).json()
        assert alert_lines_of(chart) == [("13.333333", "Watch US$13.3333")]
        page = unescape((await client.get(f"/stocks/{stock.id}")).text)
        assert "Watch when it rises to US$13.3333 US$0.833333 away (6.67%) Active" in words(page)
        assert ("target", "100", "Watch US$13.3333") in MARKS.findall(page)
        form = await client.get(f"/alerts/form?alert_id={one}&where=stock", headers=HX)
    # The field holds the target as it is stored: saved unchanged, it is no new target.
    found = re.search(r'<input[^>]*\bname="price"[^>]*>', form.text)
    assert found is not None and 'value="13.333333"' in found[0]
    assert "13.3333333" not in page


def split_today(db: sessionmaker[Session], instrument_id: int) -> None:
    with db.begin() as session:
        session.add(
            CorporateAction(
                instrument_id=instrument_id,
                type="split",
                ex_date=SPLIT_DAY,
                ratio_from=1,
                ratio_to=3,
                source="fake",
                status="applied",
                detected_at=NOW,
            )
        )


async def test_before_the_open_on_a_splits_day_the_page_says_the_price_is_old(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    set_up(db, display="USD")
    # The clock is set before the first calendar is read.
    with time_machine.travel(BEFORE_THE_OPEN, tick=False):
        # The last price of the day before, as shares were counted then.
        fake_provider.set_quote("ZZZU", D("330"), "USD", datetime(2026, 3, 3, 21, 0, tzinfo=UTC))
        stock = add_stock("ZZZU", "Made-up Inc", currency="USD", mic="XNYS")
        bought(db, stock.id, "3", "100", "USD")
        alert_on(db, stock.id, direction="falls_to", threshold=D("100"))
        split_today(db, stock.id)
        page = unescape((await client.get(f"/stocks/{stock.id}")).text)
        position = page[page.index('<section id="position"') :]
        assert OLD_PRICE in words(position[: position.index("</section>")])
        alerts = page[page.index('<section id="stock-alerts"') :]
        assert OLD_PRICE in words(alerts[: alerts.index("</section>")])
        assert words(page).count(OLD_PRICE) == 2

        # And in each part when it is answered alone.
        part = await client.get(f"/stocks/{stock.id}/position")
        assert OLD_PRICE in words(unescape(part.text))
        (one,) = [row.id for row in _alerts_of(db)]
        r = await client.post(f"/alerts/{one}/pause", data={"where": "stock"}, headers=HX)
        assert OLD_PRICE in words(unescape(r.text))


def _alerts_of(db: sessionmaker[Session]) -> list[Alert]:
    with db() as session:
        return list(session.query(Alert).order_by(Alert.id))


async def test_after_the_open_it_is_said_until_a_price_of_today_arrives(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    set_up(db, display="USD")
    with time_machine.travel(AFTER_THE_OPEN, tick=False):
        # The exchange is open, and the latest price is still the close of the day before.
        fake_provider.set_quote("ZZZU", D("330"), "USD", datetime(2026, 3, 3, 21, 0, tzinfo=UTC))
        stock = add_stock("ZZZU", "Made-up Inc", currency="USD", mic="XNYS")
        bought(db, stock.id, "3", "100", "USD")
        alert_on(db, stock.id, direction="falls_to", threshold=D("100"))
        split_today(db, stock.id)
        page = words(unescape((await client.get(f"/stocks/{stock.id}")).text))
        assert page.count(OLD_PRICE) == 2 and "Until its exchange opens" not in page


async def test_after_the_open_it_says_nothing(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    set_up(db, display="USD")
    with time_machine.travel(AFTER_THE_OPEN, tick=False):
        fake_provider.set_quote("ZZZU", D("110"), "USD", datetime(2026, 3, 4, 14, 31, tzinfo=UTC))
        stock = add_stock("ZZZU", "Made-up Inc", currency="USD", mic="XNYS")
        bought(db, stock.id, "3", "100", "USD")
        alert_on(db, stock.id, direction="falls_to", threshold=D("100"))
        split_today(db, stock.id)
        page = words(unescape((await client.get(f"/stocks/{stock.id}")).text))
        assert "split today" not in page and "from before the split" not in page
        assert "Warn me when it falls to US$100.00 US$10.00 away (9.09%) Active" in page


@pytest.mark.parametrize("prev_close", ["330", "110"])
async def test_on_the_day_of_a_split_every_page_measures_today_across_the_split(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
    prev_close: str,
) -> None:
    # T14-c5: three bought, three for one today, and a price of 112.20. The source's
    # previous close is 330, as shares were counted yesterday, or 110 already. Either
    # way the price is 2% up, and nine shares are US$19.80 up: never 66% down.
    set_up(db, display="USD")
    with time_machine.travel(AFTER_THE_OPEN, tick=False):
        fake_provider.set_quote(
            "ZZZU",
            D("112.20"),
            "USD",
            datetime(2026, 3, 4, 14, 31, tzinfo=UTC),
            prev_close=D(prev_close),
        )
        stock = add_stock("ZZZU", "Made-up Inc", currency="USD", mic="XNYS")
        bought(db, stock.id, "3", "100", "USD")
        split_today(db, stock.id)
        with db.begin() as session:
            tech = create_watchlist(session, "Tech", now=AFTER_THE_OPEN).id
            add_item(session, tech, stock.id, now=AFTER_THE_OPEN)

        own = words(unescape((await client.get(f"/stocks/{stock.id}")).text))
        assert "US$112.20 ▲ up US$2.20 (2%) at 09:31 New York time, from Fake" in own
        assert "Your position 9 shares, US$1,009.80" in own
        assert "Today ▲ up US$19.80 (2%) Cost" in own
        assert "Previous close US$110.00" in own

        lists = words(unescape((await client.get(f"/watchlists?list={tech}")).text))
        assert "US$112.20 ▲ up US$2.20 (2%) at 09:31 New York time, from Fake ▲ up 2%" in lists

        held = words(unescape((await client.get("/holdings")).text))
        assert "Today ▲ up US$19.80 (2%) Since you bought" in held
        assert "US$112.20 ▲ up US$2.20 (2%) at 09:31 New York time, from Fake US$1,009.80" in held

        home = words(unescape((await client.get("/")).text))
        assert "Your holdings are worth US$1,009.80 Today ▲ up US$19.80 (2%)" in home
        assert "Made-up Inc ZZZU US$112.20 ▲ up 2% at 09:31 New York time, from Fake" in home

        for page in (own, lists, held, home):
            assert "▼" not in page and "66" not in page


@pytest.mark.parametrize("prev_close", ["330", "110"])
async def test_on_the_day_of_a_split_a_large_fall_is_a_fall_on_every_page(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
    prev_close: str,
) -> None:
    # G3 review M2: three for one today, and yesterday's close of 330 is stored, which is
    # 110 for a share of today. The price is 66, a real fall of 40%. With the source's
    # previous close already 110, the smaller reading alone (36.67 to 66) would call it
    # a rise of 80%.
    set_up(db, display="USD")
    with time_machine.travel(AFTER_THE_OPEN, tick=False):
        fake_provider.set_quote(
            "ZZZU",
            D("66"),
            "USD",
            datetime(2026, 3, 4, 14, 31, tzinfo=UTC),
            prev_close=D(prev_close),
        )
        stock = add_stock("ZZZU", "Made-up Inc", currency="USD", mic="XNYS")
        bought(db, stock.id, "3", "100", "USD")
        split_today(db, stock.id)
        with db.begin() as session:
            tech = create_watchlist(session, "Tech", now=AFTER_THE_OPEN).id
            add_item(session, tech, stock.id, now=AFTER_THE_OPEN)
            session.add(
                PriceSeries(
                    instrument_id=stock.id,
                    interval="1d",
                    adjusted_through=date(2026, 3, 3),
                    provider="fake",
                    fetched_at=AFTER_THE_OPEN,
                )
            )
            session.add(
                PriceBar(
                    instrument_id=stock.id,
                    interval="1d",
                    ts=datetime(2026, 3, 3, tzinfo=UTC),
                    open=D("330"),
                    high=D("330"),
                    low=D("330"),
                    close=D("330"),
                    volume=None,
                )
            )
        alert_on(db, stock.id, kind="pct_day", direction="moves", threshold=D("50"))

        own = words(unescape((await client.get(f"/stocks/{stock.id}")).text))
        lists = words(unescape((await client.get(f"/watchlists?list={tech}")).text))
        held = words(unescape((await client.get("/holdings")).text))
        home = words(unescape((await client.get("/")).text))
        listed = words(unescape((await client.get("/alerts")).text))

    assert "US$66.00 ▼ down US$44.00 (40%) at 09:31 New York time, from Fake" in own
    assert "Today ▼ down US$396.00 (40%) Cost" in own
    assert "Previous close US$110.00" in own
    assert "US$66.00 ▼ down US$44.00 (40%) at 09:31 New York time, from Fake ▼ down 40%" in lists
    assert "Today ▼ down US$396.00 (40%) Since you bought" in held
    assert "Your holdings are worth US$594.00 Today ▼ down US$396.00 (40%)" in home
    assert "Made-up Inc ZZZU US$66.00 ▼ down 40% at 09:31 New York time, from Fake" in home
    # And the alert reads the same move.
    for page in (own, home, listed):
        assert "moved 40% of 50% today" in page


async def test_a_day_with_no_split_says_nothing_of_an_old_price(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    set_up(db, display="USD")
    with time_machine.travel(BEFORE_THE_OPEN, tick=False):
        fake_provider.set_quote("ZZZU", D("330"), "USD", datetime(2026, 3, 3, 21, 0, tzinfo=UTC))
        stock = add_stock("ZZZU", "Made-up Inc", currency="USD", mic="XNYS")
        alert_on(db, stock.id, direction="falls_to", threshold=D("100"))
        page = words(unescape((await client.get(f"/stocks/{stock.id}")).text))
        assert "split today" not in page
