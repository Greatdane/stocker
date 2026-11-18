"""A stock's own page: its name, whether its exchange is open, and its price.

Every opening time here is a fact about the exchange it names, checked against the
calendar library on 2026-11-19. Times are in UTC. Every symbol is made up.
"""

import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D
from html import unescape
from typing import Any

import pytest
import time_machine
from httpx import AsyncClient
from sqlalchemy.orm import Session, sessionmaker

from stocker.datalayer import DataLayer
from stocker.db.models import Instrument, Transaction
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.exchanges import load_exchange_table
from stocker.domain.gains import Rate
from stocker.domain.types import Quote
from stocker.providers.fake import FakeProvider
from stocker.providers.registry import Credit
from stocker.services import portfolios, user_settings
from stocker.services.calendars import ExchangeStatus
from stocker.services.holdings import Holding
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


def _holding(instrument_id: int, quote: Quote | None, rate: Rate | None) -> Holding:
    return Holding(
        portfolio_id=1,
        instrument_id=instrument_id,
        quote_currency="EUR",
        method="fifo",
        quantity=D("3"),
        cost_in_quote=None,
        cost_price=None,
        quote=quote,
        live_rate=rate,
        gain=None,
        realised=None,
        problems=(),
    )


async def test_a_header_given_a_holding_asks_no_source_for_a_price(
    data: DataLayer, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    stock = add_stock("ZZZV.DE", "Made-up Wagen AG")
    quote = Quote(
        instrument_id=stock.id,
        price=D("69.36"),
        currency="EUR",
        prev_close=None,
        as_of=NOW,
        market_state=None,
        source="fake",
    )
    held = _holding(stock.id, quote, Rate(D("0.838"), date(2026, 1, 2)))
    header = await stock_header(data, stock, "GBP", "UTC", locale="en_GB", holding=held)
    assert isinstance(header.price, PriceView)
    assert (header.price.own, header.price.converted) == ("€69.36", "£58.12")
    # A holding no price came for says so, and still nobody is asked again.
    unpriced = _holding(stock.id, None, None)
    without = await stock_header(data, stock, "GBP", "UTC", locale="en_GB", holding=unpriced)
    assert without.price == NoPrice("No price could be had for it just now.")
    assert fake_provider.calls == []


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
