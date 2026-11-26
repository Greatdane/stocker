"""What a stock's page says of your position in it, your trades and its alerts.

The position is the golden dashboard's (``tests/services/golden_dashboard.py``): every
figure here was worked out by hand there. Every symbol, name and price is made up.
"""

from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D
from typing import Any

import money_data
import pytest
import time_machine
from fastapi import FastAPI
from golden_dashboard import GoldenIds, store_golden_dashboard
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.datalayer import DataLayer
from stocker.db.models import Alert, CorporateAction, Instrument, Portfolio, Transaction
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.gains import Amount, Gain, Rate
from stocker.domain.types import Fundamentals, Quote
from stocker.providers.fake import FakeProvider
from stocker.providers.registry import Credit
from stocker.services import user_settings
from stocker.services.dividends import add_manual
from stocker.services.holdings import Holding
from stocker.services.key_figures import KeyFigures
from stocker.services.portfolios import PortfolioError
from stocker.web import figures, holdings_view, stock_view
from stocker.web.stock_view import (
    PositionView,
    StockAlert,
    alert_lines,
    alerts_view,
    fundamentals_note,
    key_figure_rows,
    key_figures_view,
    position_view,
    price_before_split,
    trade_rows,
)

NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
TODAY = NOW.date()
BOUGHT = date(2024, 1, 10)
FIFO = "First in, first out"

AddStock = Callable[..., Instrument]

pytestmark = pytest.mark.usefixtures("frozen")


@pytest.fixture
def frozen(app: FastAPI) -> Iterator[None]:
    """The clock stands still, once the application is up."""
    with time_machine.travel(NOW, tick=False):
        yield


def golden(db: sessionmaker[Session], fake: FakeProvider, *, usd: bool = False) -> GoldenIds:
    with db.begin() as session:
        return store_golden_dashboard(session, fake, provider="fake", usd=usd)


def stock(db: sessionmaker[Session], instrument_id: int) -> Instrument:
    with db() as session:
        return session.get_one(Instrument, instrument_id)


def trade(
    db: sessionmaker[Session],
    portfolio_id: int,
    instrument_id: int,
    side: Any,
    day: date,
    quantity: str,
    price: str,
    **more: Any,
) -> int:
    with db.begin() as session:
        return money_data.trade(
            session,
            session.get_one(Portfolio, portfolio_id),
            session.get_one(Instrument, instrument_id),
            side,
            day,
            quantity,
            price,
            **more,
        ).id


def portfolio(db: sessionmaker[Session], name: str = "Made-up account") -> int:
    with db.begin() as session:
        return money_data.portfolio(session, name).id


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


def alert(
    db: sessionmaker[Session],
    instrument_id: int,
    direction: str,
    threshold: str,
    status: str = "active",
) -> None:
    with db.begin() as session:
        session.add(
            Alert(
                user_id=1,
                instrument_id=instrument_id,
                direction=direction,
                threshold=D(threshold),
                original_threshold=D(threshold),
                status=status,
                created_at=NOW,
                last_fired_at=NOW if status == "fired" else None,
            )
        )


def split(db: sessionmaker[Session], instrument_id: int, day: date, to: int) -> None:
    with db.begin() as session:
        session.add(
            CorporateAction(
                instrument_id=instrument_id,
                type="split",
                ex_date=day,
                ratio_from=1,
                ratio_to=to,
                source="fake",
                status="applied",
                detected_at=NOW,
            )
        )


def quote(price: str, currency: str = "EUR") -> Quote:
    return Quote(
        instrument_id=1,
        price=D(price),
        currency=currency,
        prev_close=None,
        as_of=NOW,
        market_state=None,
        source="fake",
    )


async def position(
    data: DataLayer, db: sessionmaker[Session], instrument_id: int, display: str, **more: Any
) -> PositionView:
    return await position_view(
        data, stock(db, instrument_id), display, more.pop("portfolio", None), locale="en_GB", **more
    )


# --- your position -------------------------------------------------------------------------


async def test_the_golden_position_in_pounds(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    p = await position(data, db, ids.zzze, "GBP")
    assert (p.headline, p.converted) == ("20 shares, €1,200.00", "£1,080.00")
    assert p.gain is not None and p.today is not None
    assert (p.gain.total.direction, p.gain.total.money.text, p.gain.total.percent) == (
        "up",
        "£220.00",
        "25.58%",
    )
    assert [(x.kind, x.money.text) for x in p.gain.parts] == [
        ("price", "£180.00"),
        ("fx", "£40.00"),
    ]
    assert (p.today.direction, p.today.money.text, p.today.percent) == ("up", "£10.80", "1.01%")
    # What was paid first, in the currency of the gain, so that value less cost is the gain.
    assert (
        p.cost_line == f"Cost £860.00 (€1,000.00, €50.00 each, worked out by: {FIFO})"
        and p.cost_marks.text == ""
    )
    assert (p.sold, p.dividends, p.problems, p.empty) == (None, None, (), None)
    # One portfolio has it: there is nothing to switch between.
    assert (p.portfolio_id, p.options, p.instrument_id) == (None, (), ids.zzze)


async def test_the_golden_position_in_dollars_is_estimated(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider, usd=True)
    p = await position(data, db, ids.zzze, "USD")
    assert p.gain is not None
    assert (p.converted, p.gain.total.money.text, p.gain.total.percent, p.gain.marks.text) == (
        "US$1,500.00",
        "US$400.00",
        "36.36%",
        "estimated",
    )
    # The cost in dollars went through the rate of the day it was bought, and says so.
    assert p.cost_line == f"Cost US$1,100.00 (€1,000.00, €50.00 each, worked out by: {FIFO})"
    assert p.cost_marks.text == "estimated"


async def test_in_the_stocks_own_currency_there_are_no_parts(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    p = await position(data, db, ids.zzze, "EUR")
    assert p.gain is not None
    assert (p.headline, p.converted) == ("20 shares, €1,200.00", None)
    assert (p.gain.total.direction, p.gain.total.money.text, p.gain.parts) == ("up", "€200.00", ())
    # One currency, so the cost is said once.
    assert p.cost_line == f"Cost €1,000.00, €50.00 each, worked out by: {FIFO}"


async def test_two_portfolios_add_up_and_the_switch_shows_one(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    # Ten more of the euro share at the other broker, paid in euros.
    trade(db, ids.b, ids.zzze, "buy", BOUGHT, "10", "50")
    fake_provider.set_historical_rate("EUR", "GBP", BOUGHT, D("0.86"))

    everything = await position(data, db, ids.zzze, "GBP")
    assert everything.options == (
        (None, "All portfolios"),
        (ids.a, "Broker A"),
        (ids.b, "Broker B"),
    )
    assert (everything.headline, everything.converted) == ("30 shares, €1,800.00", "£1,620.00")
    assert everything.gain is not None and everything.today is not None
    # 220 at the one and 110 at the other: 1,620 less 860 and 430.
    assert (everything.gain.total.money.text, everything.gain.marks.text) == (
        "£330.00",
        "estimated",
    )
    assert everything.today.money.text == "£16.20"
    # Each portfolio has its own way of working out cost, so none is named for both.
    assert everything.cost_line == "Cost £1,290.00 (€1,500.00, €50.00 each)"

    a = await position(data, db, ids.zzze, "GBP", portfolio=ids.a)
    assert a.gain is not None and (a.portfolio_id, a.options) == (ids.a, everything.options)
    assert (a.headline, a.gain.total.money.text, a.gain.marks.text) == (
        "20 shares, €1,200.00",
        "£220.00",
        "",
    )
    b = await position(data, db, ids.zzze, "GBP", portfolio=ids.b)
    assert b.gain is not None and b.today is not None
    assert (b.headline, b.converted, b.gain.total.money.text, b.today.money.text) == (
        "10 shares, €600.00",
        "£540.00",
        "£110.00",
        "£5.40",
    )
    assert b.cost_line == "Cost £430.00 (€500.00, €50.00 each, worked out by: Average cost)"
    assert b.cost_marks.text == "estimated"


async def test_a_position_worked_out_in_part_shows_the_part_and_names_the_rest(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    # Ten more at the other broker, paid in euros on a day no source has a rate for.
    trade(db, ids.b, ids.zzze, "buy", date(2024, 5, 1), "10", "50")
    p = await position(data, db, ids.zzze, "GBP")
    # Everything held is counted and valued: only the current rate is in that.
    assert (p.headline, p.converted) == ("30 shares, €1,800.00", "£1,620.00")
    # The gain is of the twenty at the first broker alone.
    assert p.gain is not None
    assert (p.gain.total.money.text, p.gain.marks.text) == ("£220.00", "")
    # No cost in pounds stands beside it: that would be of a part, over all the shares.
    assert (p.cost_line, p.cost_marks.text) == ("Cost €1,500.00, €50.00 each", "")
    (problem,) = p.problems
    assert "Made-up Euro Co in Broker B is left out of the gain since you bought." in problem
    assert "It is worth £540.00 at today's price, which is not in the total." in problem
    assert "for 1 May 2024" in problem


async def test_a_portfolio_that_is_not_there_is_refused(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    with pytest.raises(PortfolioError):
        await position(data, db, ids.zzze, "GBP", portfolio=ids.b + 100)


async def test_a_portfolio_without_it_holds_none(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    p = await position(data, db, ids.zzze, "GBP", portfolio=ids.b)
    assert (p.headline, p.gain, p.empty) == (None, None, "You hold none of this.")


async def test_one_share_is_one_share(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    account = portfolio(db)
    one = add_stock("ZZZO")
    part = add_stock("ZZZH")
    coin = add_stock("ZZZC-USD", currency="USD", kind="crypto")
    trade(db, account, one.id, "buy", BOUGHT, "1", "50")
    trade(db, account, part.id, "buy", BOUGHT, "0.5", "50")
    trade(db, account, coin.id, "buy", BOUGHT, "0.25", "40000")
    fake_provider.set_quote("ZZZO", D("60"), "EUR")
    fake_provider.set_quote("ZZZH", D("60"), "EUR")
    fake_provider.set_quote("ZZZC-USD", D("50000"), "USD")
    assert (await position(data, db, one.id, "EUR")).headline == "1 share, €60.00"
    # A part of a share is not one share.
    assert (await position(data, db, part.id, "EUR")).headline == "0.5 shares, €30.00"
    # A coin is not a share at all.
    assert (await position(data, db, coin.id, "USD")).headline == "0.25 held, US$12,500.00"


async def test_without_a_price_the_headline_is_how_many_alone(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    fake_provider.fail("ZZZE", ProviderUnavailable("down"))
    p = await position(data, db, ids.zzze, "GBP")
    assert (p.headline, p.converted, p.gain, p.today) == ("20 shares", None, None, None)
    # What it cost is known all the same, in its own currency.
    assert p.cost_line == f"Cost €1,000.00, €50.00 each, worked out by: {FIFO}"
    assert len(p.problems) == 1 and "No price could be had for it just now." in p.problems[0]
    assert "Made-up Euro Co in Broker A is left out" in p.problems[0]


async def test_a_position_without_a_historical_rate_shows_its_value_and_says_why_there_is_no_gain(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    # What a euro buys of dollars now, and not what it bought on the day of the trade.
    fake_provider.set_rate("EUR", "USD", D("1.25"))
    p = await position(data, db, ids.zzze, "USD")
    assert p.headline == "20 shares, €1,200.00"
    assert p.converted == "US$1,500.00" and p.gain is None and p.today is None
    assert "is worth US$1,500.00" in p.problems[0]
    assert "for 10 Jan 2024" in p.problems[0]
    assert p.cost_line == f"Cost €1,000.00, €50.00 each, worked out by: {FIFO}"


async def test_dividends_are_a_line_of_their_own_or_a_third_part(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    received(db, ids, "20")
    beside = await position(data, db, ids.zzze, "GBP")
    assert beside.gain is not None and beside.dividends is not None
    assert (beside.dividends.text, beside.dividends_marks.text) == ("£20.00", "")
    assert (beside.gain.total.money.text, len(beside.gain.parts)) == ("£220.00", 2)

    with db.begin() as session:
        user_settings.set_count_dividends_in_gains(session, True)
    counted = await position(data, db, ids.zzze, "GBP")
    assert counted.gain is not None and counted.dividends is None
    assert (counted.gain.total.money.text, counted.gain.total.percent) == ("£240.00", "27.91%")
    assert [(x.kind, x.money.text) for x in counted.gain.parts] == [
        ("price", "£180.00"),
        ("fx", "£40.00"),
        ("dividends", "£20.00"),
    ]


async def test_the_sold_line_can_be_hidden(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    received(db, ids, "20")
    # All twenty sold at 60 euros, for 1,080 pounds: 220 more than they cost.
    trade(
        db,
        ids.a,
        ids.zzze,
        "sell",
        date(2025, 12, 1),
        "20",
        "60",
        paid_currency="GBP",
        paid_total=D("1080"),
    )
    p = await position(data, db, ids.zzze, "GBP")
    assert p.sold is not None and p.dividends is not None
    assert (p.sold.total.direction, p.sold.total.money.text, p.sold.dividends) == (
        "up",
        "£220.00",
        None,
    )
    assert (p.headline, p.gain, p.cost_line, p.dividends.text) == (None, None, None, "£20.00")
    assert p.empty == "You hold none of this."

    with db.begin() as session:
        user_settings.set_count_dividends_in_gains(session, True)
    counted = await position(data, db, ids.zzze, "GBP")
    assert counted.sold is not None and counted.sold.dividends is not None
    assert (counted.sold.total.money.text, counted.sold.dividends.text, counted.dividends) == (
        "£240.00",
        "£20.00",
        None,
    )

    with db.begin() as session:
        user_settings.set_hide_sold_line(session, True)
    hidden = await position(data, db, ids.zzze, "GBP")
    # The line is gone, and what was received is not lost with it.
    assert hidden.sold is None and hidden.dividends is not None
    assert hidden.dividends.text == "£20.00"


async def test_no_trade_says_you_hold_none(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    lonely = add_stock("ZZZV.DE")
    fake_provider.calls.clear()
    p = await position(data, db, lonely.id, "GBP", holdings=())
    assert p.empty == "You hold none of this."
    assert (p.headline, p.converted, p.gain, p.today, p.cost_line) == (None, None, None, None, None)
    assert (p.sold, p.dividends, p.problems, p.options) == (None, None, (), ())
    # Nothing was held, so nobody was asked anything.
    assert fake_provider.calls == []


# --- your trades ---------------------------------------------------------------------------


def test_a_trade_is_shown_as_traded_with_what_it_is_now(
    db: sessionmaker[Session], add_stock: AddStock
) -> None:
    account = portfolio(db)
    share = add_stock("ZZZU", currency="USD")
    first = trade(db, account, share.id, "buy", date(2024, 2, 1), "20", "200")
    split(db, share.id, date(2024, 6, 3), 3)
    split(db, share.id, date(2025, 6, 2), 5)
    later = trade(db, account, share.id, "sell", date(2025, 9, 1), "30", "15")
    with db() as session:
        rows = trade_rows(session, share, None, today=TODAY, locale="en_GB")
    # The newest first.
    assert [row.id for row in rows] == [later, first]
    row = rows[1]
    assert (row.quantity, row.price, row.now) == (
        "20",
        "US$200.00",
        "now 300 at US$13.3333, after splits",
    )
    assert (row.portfolio, row.date, row.what, row.paid, row.rate) == (
        "Made-up account",
        "1 Feb 2024",
        "Bought",
        "US$4,000.00",
        None,
    )
    # No split came after the sale.
    assert (rows[0].what, rows[0].quantity, rows[0].price, rows[0].now) == (
        "Sold",
        "30",
        "US$15.00",
        None,
    )


def test_a_split_that_has_not_begun_changes_no_trade(
    db: sessionmaker[Session], add_stock: AddStock
) -> None:
    account = portfolio(db)
    share = add_stock("ZZZU", currency="USD")
    trade(db, account, share.id, "buy", date(2024, 2, 1), "20", "200")
    split(db, share.id, date(2026, 1, 5), 3)
    with db() as session:
        (row,) = trade_rows(session, share, None, today=TODAY, locale="en_GB")
        (after,) = trade_rows(session, share, None, today=date(2026, 1, 5), locale="en_GB")
    assert row.now is None
    assert after.now == "now 60 at US$66.6667, after splits"


def test_the_real_rate_is_shown_when_another_currency_was_paid(
    db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    other = trade(db, ids.b, ids.zzze, "buy", date(2024, 5, 1), "3", "10", fees=D("1.5"))
    with db() as session:
        euro = trade_rows(session, session.get_one(Instrument, ids.zzze), None, **AT)
        dollar = trade_rows(session, session.get_one(Instrument, ids.zzzu), None, **AT)
        only_b = trade_rows(session, session.get_one(Instrument, ids.zzze), ids.b, **AT)
    # B1: 860 pounds for 1,000 euros of shares.
    assert (euro[1].paid, euro[1].rate) == ("£860.00", "your real rate: 1 EUR = 0.86 GBP")
    # Paid in the stock's own currency, with nothing typed for the total: worked out, fees in.
    assert (euro[0].paid, euro[0].rate, euro[0].portfolio) == (
        "€31.50 incl. €1.50 fees",
        None,
        "Broker B",
    )
    # B4: 805 pounds, 5 of them fees, for 1,000 dollars of shares.
    assert (dollar[0].paid, dollar[0].rate) == (
        "£805.00 incl. £5.00 fees",
        "your real rate: 1 USD = 0.80 GBP",
    )
    assert [row.id for row in only_b] == [other]


AT: dict[str, Any] = {"today": TODAY, "locale": "en_GB"}


def test_a_sale_says_what_came_in_after_its_fees(
    db: sessionmaker[Session], add_stock: AddStock
) -> None:
    account = portfolio(db)
    share = add_stock("ZZZU", currency="USD")
    trade(db, account, share.id, "buy", date(2024, 2, 1), "20", "200")
    trade(db, account, share.id, "sell", date(2024, 3, 1), "5", "210", fees=D("2"))
    trade(db, account, share.id, "received", date(2024, 4, 1), "1", "190")
    with db() as session:
        got, sold, _bought = trade_rows(session, share, None, **AT)
    assert (sold.what, sold.paid) == ("Sold", "US$1,048.00 after US$2.00 fees")
    assert (got.what, got.paid) == ("Received", "US$190.00")


def test_fees_in_another_currency_with_no_rate_typed_stand_beside_what_the_shares_came_to(
    db: sessionmaker[Session], add_stock: AddStock
) -> None:
    account = portfolio(db)
    share = add_stock("ZZZU", currency="USD")
    with db.begin() as session:
        for side, day in (("buy", date(2024, 2, 1)), ("sell", date(2024, 3, 1))):
            # Stored as it is, past the checks of a typed trade: paid in pounds, its
            # fees in pounds, and neither a total nor a rate to say what a pound bought.
            session.add(
                Transaction(
                    user_id=1,
                    portfolio_id=account,
                    instrument_id=share.id,
                    side=side,
                    trade_date=day,
                    quantity=D("10"),
                    price=D("100"),
                    fees=D("5"),
                    fee_currency="GBP",
                    paid_currency="GBP",
                    created_at=NOW,
                )
            )
    with db() as session:
        sold, bought = trade_rows(session, share, None, **AT)
    # The total cannot be said in one currency, and the shares are not left out of it.
    assert (bought.paid, bought.rate) == ("US$1,000.00 plus £5.00 fees", None)
    assert (sold.paid, sold.rate) == ("US$1,000.00 less £5.00 fees", None)


# --- the alerts ----------------------------------------------------------------------------


def lines(
    db: sessionmaker[Session],
    share: Instrument,
    price: Quote | None,
    held: bool,
    now: datetime = NOW,
) -> list[StockAlert]:
    with db() as session:
        return alert_lines(session, share, price, held, now=now, exchanges=None, locale="en_GB")


def test_alerts_say_how_far_away_they_are(db: sessionmaker[Session], add_stock: AddStock) -> None:
    share = add_stock("ZZZV.DE")
    alert(db, share.id, "rises_to", "76")
    alert(db, share.id, "falls_to", "60", "paused")
    alert(db, share.id, "rises_to", "69.3604", "fired")
    found = lines(db, share, quote("69.36"), held=False)
    assert [(line.said, line.progress, line.status, line.action) for line in found] == [
        ("Watch when it rises to €76.00", "€6.64 away (9.57%)", "Active", "pause"),
        ("Buy when it falls to €60.00", "€9.36 away (13.49%)", "Paused", "resume"),
        # A distance smaller than a cent is not rounded away.
        (
            "Watch when it rises to €69.3604",
            "€0.0004 away (0%)",
            "Fired 2 Jan 2026, 15:00 UTC",
            "switch_on",
        ),
    ]
    # Each row is its alert's: what changes it is addressed by its id.
    with db() as session:
        assert [line.id for line in found] == list(session.scalars(select(Alert.id)))
    assert [line.said for line in lines(db, share, quote("69.36"), held=True)] == [
        "Sell when it rises to €76.00",
        "Warn me when it falls to €60.00",
        "Sell when it rises to €69.3604",
    ]


def test_a_price_at_or_past_a_target_has_reached_it(
    db: sessionmaker[Session], add_stock: AddStock
) -> None:
    # Pre-flight ruling 84: one rule, taking the direction, on every page.
    share = add_stock("ZZZV.DE")
    alert(db, share.id, "rises_to", "60")
    alert(db, share.id, "falls_to", "69.36")
    alert(db, share.id, "falls_to", "60")
    assert [line.progress for line in lines(db, share, quote("69.36"), held=False)] == [
        "Target reached",
        "Target reached",
        "€9.36 away (13.49%)",
    ]


def test_an_alert_without_a_price_says_so(db: sessionmaker[Session], add_stock: AddStock) -> None:
    share = add_stock("ZZZV.DE")
    alert(db, share.id, "rises_to", "76")
    assert [line.progress for line in lines(db, share, None, held=False)] == ["No price just now"]
    # A price in a currency the stock is not stored in is no price to measure from.
    assert [line.progress for line in lines(db, share, quote("69.36", "USD"), held=False)] == [
        "No price just now"
    ]
    assert lines(db, add_stock("ZZZO"), quote("69.36"), held=False) == []


def percent_alert(db: sessionmaker[Session], instrument_id: int, **values: Any) -> None:
    with db.begin() as session:
        session.add(
            Alert(
                user_id=1,
                instrument_id=instrument_id,
                original_threshold=values["threshold"],
                created_at=NOW,
                **values,
            )
        )


def test_every_kind_of_alert_is_one_whole_sentence(
    db: sessionmaker[Session], add_stock: AddStock
) -> None:
    # Pre-flight ruling 119: no target written for another place is put into a row.
    share = add_stock("ZZZV.DE")
    percent_alert(db, share.id, kind="pct_day", direction="moves", threshold=D("5"))
    follow = {"kind": "pct_cost", "follow_pct": D("20")}
    percent_alert(db, share.id, direction="rises_to", threshold=D("72"), **follow)
    percent_alert(db, share.id, direction="falls_to", threshold=D("48"), **follow)
    waiting = follow | {"target_known": False}
    percent_alert(db, share.id, direction="rises_to", threshold=D("72"), **waiting)
    percent_alert(db, share.id, direction="falls_to", threshold=D("48"), **waiting)
    price = quote("69.36").model_copy(update={"prev_close": D("68")})
    no_cost = "No cost to follow just now: nothing is held, or its cost cannot be worked out"
    found = lines(db, share, price, held=True)
    assert [(line.said, line.progress) for line in found] == [
        ("Moves 5% in a day", "moved 2% of 5% today"),
        ("Sell when it rises to €72.00, 20% above your cost", "€2.64 away (3.81%)"),
        ("Warn me when it falls to €48.00, 20% below your cost", "€21.36 away (30.8%)"),
        ("Sell when it rises 20% above your cost", no_cost),
        ("Warn me when it falls 20% below your cost", no_cost),
    ]
    assert [line.said for line in lines(db, share, price, held=False)] == [
        "Moves 5% in a day",
        "Watch when it rises to €72.00, 20% above your cost",
        "Buy when it falls to €48.00, 20% below your cost",
        "Watch when it rises 20% above your cost",
        "Buy when it falls 20% below your cost",
    ]


def test_a_days_move_is_read_as_the_alert_reads_it(
    db: sessionmaker[Session], add_stock: AddStock
) -> None:
    """G11: on the day of a 3-for-1 a price of 104 against a previous close of 300 has
    moved 4%, not 65%; and a price of another day is not said of today."""
    share = add_stock("ZZZO", currency="USD", mic="XNYS")
    percent_alert(db, share.id, kind="pct_day", direction="moves", threshold=D("5"))
    price = quote("104", "USD").model_copy(update={"prev_close": D("300")})
    assert [line.progress for line in lines(db, share, price, held=False)] == [
        "moved 65.33% of 5% today"
    ]
    split(db, share.id, TODAY, 3)
    assert [line.progress for line in lines(db, share, price, held=False)] == [
        "moved 4% of 5% today"
    ]
    monday = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    assert [line.progress for line in lines(db, share, price, held=False, now=monday)] == [
        "moved 65.33% of 5% on 2 Jan 2026"
    ]


async def test_the_track_is_of_every_portfolio_and_marks_what_a_share_cost(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    """G23: cost 50, falls to 60, price 69.36, rises to 76."""
    account = portfolio(db)
    share = add_stock("ZZZV.DE")
    trade(db, account, share.id, "buy", BOUGHT, "20", "50")
    fake_provider.set_historical_rate("EUR", "GBP", BOUGHT, D("0.86"))
    alert(db, share.id, "falls_to", "60")
    alert(db, share.id, "rises_to", "76")
    alert(db, share.id, "rises_to", "90", "fired")
    # No price is asked for: the cost needs none.
    holdings = (await data.holdings.summary("GBP", instrument_id=share.id, priced=False)).holdings

    def view(price: Quote | None, held: Any = holdings) -> Any:
        with db() as session:
            return alerts_view(
                session, share, price, held, now=NOW, exchanges=data.exchanges, locale="en_GB"
            )

    found = view(quote("69.36"))
    assert found.instrument_id == share.id and found.notice is None
    assert [(mark.kind, mark.at, mark.label) for mark in found.track.marks] == [
        ("cost", "0", "Cost €50.00"),
        ("target", "38.5", "Warn me €60.00"),
        ("price", "74.5", "Price €69.36"),
        ("target", "100", "Sell €76.00"),
    ]
    # A label at either end of the line stays within it.
    assert [mark.anchor for mark in found.track.marks] == ["start", "middle", "middle", "end"]
    assert found.track.sentence == "€6.64 to go before your sell reminder (9.57%)"
    assert [row.said for row in found.rows] == [
        "Warn me when it falls to €60.00",
        "Sell when it rises to €76.00",
        "Sell when it rises to €90.00",
    ]
    # Without a price there is nowhere to put the targets; nothing held, no cost.
    assert view(None).track is None
    bare = view(quote("69.36"), ())
    assert [mark.label for mark in bare.track.marks] == [
        "Buy €60.00",
        "Price €69.36",
        "Watch €76.00",
    ]


def test_a_price_from_before_todays_split_is_said_to_be(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    """Decision 12: a split begins at midnight where the stock trades."""
    share = add_stock("ZZZO", "Made-up Inc", currency="USD", mic="XNYS")
    coin = add_stock("ZZZC", "Made-up Coin", currency="USD", kind="crypto")
    # 08:00 in New York on Wednesday 4 March 2026, an hour and a half before the open.
    now = datetime(2026, 3, 4, 13, 0, tzinfo=UTC)
    yesterday = quote("330", "USD").model_copy(
        update={"as_of": datetime(2026, 3, 3, 21, 0, tzinfo=UTC)}
    )
    today = quote("110", "USD").model_copy(
        update={"as_of": datetime(2026, 3, 4, 14, 31, tzinfo=UTC)}
    )
    sentence = (
        "Made-up Inc split today. Until a price from today arrives, the price shown is from "
        "before the split."
    )

    def said(stock: Instrument, price: Quote | None, at: datetime = now) -> str | None:
        with db() as session:
            return price_before_split(session, stock, price, now=at, exchanges=data.exchanges)

    assert said(share, yesterday) is None
    split(db, share.id, date(2026, 3, 4), 3)
    split(db, coin.id, date(2026, 3, 4), 3)
    assert said(share, yesterday) == sentence
    after_the_open = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)
    # After the open it is still so, until a price of today has come.
    assert said(share, yesterday, after_the_open) == sentence
    assert said(share, today, after_the_open) is None
    assert said(share, None) is None
    # 03:30 UTC on the 4th is still the 3rd in New York: the split has not begun.
    assert said(share, yesterday, datetime(2026, 3, 4, 3, 30, tzinfo=UTC)) is None
    # The day after, the split is no longer today's.
    assert said(share, yesterday, datetime(2026, 3, 5, 13, 0, tzinfo=UTC)) is None
    # What cannot split has none.
    assert said(coin, yesterday) is None
    with db() as session:
        view = alerts_view(
            session, share, yesterday, (), now=now, exchanges=data.exchanges, locale="en_GB"
        )
    assert view.notice == sentence


# --- a share quoted in pence ---------------------------------------------------------------


async def test_a_pence_share_is_in_pence_a_share_and_in_pounds_in_all(
    data: DataLayer, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    account = portfolio(db)
    share = add_stock("ZZZP", currency="GBP", scale=100, mic="XLON")
    trade(db, account, share.id, "buy", BOUGHT, "2500", "0.7664")
    alert(db, share.id, "rises_to", "0.80")
    fake_provider.set_quote("ZZZP", D("0.742"), "GBP", prev_close=D("0.738"))

    p = await position(data, db, share.id, "GBP")
    assert p.gain is not None and p.today is not None
    assert (p.headline, p.converted) == ("2,500 shares, £1,855.00", None)
    assert (p.gain.total.money.text, p.gain.total.direction) == ("£61.00", "down")
    assert (p.today.money.text, p.today.direction) == ("£10.00", "up")
    assert p.cost_line == f"Cost £1,916.00, 76.64p each, worked out by: {FIFO}"

    with db() as session:
        (bought,) = trade_rows(session, share, None, **AT)
        (line,) = alert_lines(
            session, share, quote("0.742", "GBP"), True, now=NOW, exchanges=None, locale="en_GB"
        )
    assert (bought.price, bought.paid) == ("76.64p", "£1,916.00")
    assert (line.said, line.progress) == ("Sell when it rises to 80p", "5.8p away (7.82%)")


# --- the key figures -----------------------------------------------------------------------

NO_FIGURES = KeyFigures(
    open=None,
    previous_close=None,
    day_low=None,
    day_high=None,
    year_low=None,
    year_high=None,
    volume=None,
    dividend_yield=None,
)
ALL_FIGURES = KeyFigures(
    open=D("59.5"),
    previous_close=D("59.40"),
    day_low=D("59"),
    day_high=D("61"),
    year_low=D("40"),
    year_high=D("75.125"),
    volume=1_240_000,
    dividend_yield=D("0.0213"),
    day=TODAY,
    day_is_today=True,
)
FETCHED = datetime(2026, 11, 17, 9, 0, tzinfo=UTC)
ZZZE_WORTH = Fundamentals(
    market_cap=D("38190000000"),
    market_cap_currency="EUR",
    trailing_pe=D("32.31"),
    as_of=FETCHED,
    source="fake",
)
TO_POUNDS = Rate(D("0.90"), TODAY)


def a_stock(currency: str = "EUR", scale: int = 1, kind: str = "share") -> Instrument:
    return Instrument(
        id=7,
        kind=kind,
        mic=None,
        ticker="ZZZE",
        name="Made-up Euro Co",
        quote_currency=currency,
        quote_unit_scale=scale,
        created_at=NOW,
    )


def test_every_key_figure_has_its_row_in_order() -> None:
    rows = key_figure_rows(ALL_FIGURES, ZZZE_WORTH, a_stock(), "GBP", TO_POUNDS, locale="en_GB")
    assert rows == [
        ("Open", "€59.50"),
        ("Previous close", "€59.40"),
        ("Today's range", "€59.00 to €61.00"),
        ("52-week range", "€40.00 to €75.125"),
        ("Volume", "1.24M"),
        ("Market value", "€38.19B ≈ £34.37B"),
        ("Price to earnings", "32.31"),
        ("Dividend yield", "2.13%"),
    ]


def test_a_range_of_another_day_than_today_is_named_by_its_day() -> None:
    # Looked at on a Saturday: the last day there are figures of was Friday.
    friday = replace(ALL_FIGURES, day=date(2025, 11, 14), day_is_today=False)
    rows = dict(key_figure_rows(friday, None, a_stock(), "GBP", None, locale="en_GB"))
    assert "Today's range" not in rows and "Open" not in rows
    assert rows["Range on Friday 14 November"] == "€59.00 to €61.00"
    # The open is of the same day, and says so the same way.
    assert rows["Open on Friday 14 November"] == "€59.50"
    # A range nobody can say the day of is not shown as today's.
    undated = replace(ALL_FIGURES, day=None, day_is_today=False)
    labels = [
        label for label, _ in key_figure_rows(undated, None, a_stock(), "GBP", None, locale="en_GB")
    ]
    assert "Today's range" not in labels and not any("Range on" in label for label in labels)


def test_key_figures_leave_out_what_is_missing() -> None:
    assert key_figure_rows(NO_FIGURES, None, a_stock(), "GBP", TO_POUNDS, locale="en_GB") == []
    # A range needs both of its ends.
    some = KeyFigures(
        open=None,
        previous_close=D("59.40"),
        day_low=D("59"),
        day_high=None,
        year_low=None,
        year_high=D("75"),
        volume=None,
        dividend_yield=None,
    )
    nothing_said = Fundamentals(
        market_cap=None, market_cap_currency=None, trailing_pe=None, as_of=FETCHED, source="fake"
    )
    rows = key_figure_rows(some, nothing_said, a_stock(), "GBP", None, locale="en_GB")
    assert rows == [("Previous close", "€59.40")]
    # Never a nought, and never a word for nothing.
    assert not any(value in ("0", "n/a", "") for _label, value in rows)


def test_market_value_is_compact_in_its_own_currency_with_the_display_currency_beside_it() -> None:
    rows = dict(
        key_figure_rows(NO_FIGURES, ZZZE_WORTH, a_stock(), "GBP", TO_POUNDS, locale="en_GB")
    )
    assert (rows["Market value"], rows["Price to earnings"]) == ("€38.19B ≈ £34.37B", "32.31")


def test_market_value_in_its_own_currency_or_without_a_rate_stands_alone() -> None:
    shown_in_euros = dict(
        key_figure_rows(NO_FIGURES, ZZZE_WORTH, a_stock(), "EUR", None, locale="en_GB")
    )
    assert shown_in_euros["Market value"] == "€38.19B"
    no_rate = dict(key_figure_rows(NO_FIGURES, ZZZE_WORTH, a_stock(), "GBP", None, locale="en_GB"))
    assert no_rate["Market value"] == "€38.19B"


def test_a_market_value_in_another_currency_than_the_stocks_stands_alone() -> None:
    # The page's rate is from the stock's currency: it says nothing of dollars.
    in_dollars = ZZZE_WORTH.model_copy(update={"market_cap_currency": "USD"})
    rows = dict(
        key_figure_rows(NO_FIGURES, in_dollars, a_stock(), "GBP", TO_POUNDS, locale="en_GB")
    )
    assert rows["Market value"] == "US$38.19B"
    # Nor is it turned into the display currency when that is what it is in already.
    in_pounds = ZZZE_WORTH.model_copy(update={"market_cap_currency": "GBP"})
    rows = dict(key_figure_rows(NO_FIGURES, in_pounds, a_stock(), "GBP", TO_POUNDS, locale="en_GB"))
    assert rows["Market value"] == "£38.19B"


def test_a_missing_market_value_or_pe_is_no_row_at_all() -> None:
    no_pe = ZZZE_WORTH.model_copy(update={"trailing_pe": None})
    labels = [
        label
        for label, _value in key_figure_rows(
            NO_FIGURES, no_pe, a_stock(), "GBP", TO_POUNDS, locale="en_GB"
        )
    ]
    assert labels == ["Market value"]
    no_cap = ZZZE_WORTH.model_copy(update={"market_cap": None, "market_cap_currency": None})
    assert key_figure_rows(NO_FIGURES, no_cap, a_stock(), "GBP", TO_POUNDS, locale="en_GB") == [
        ("Price to earnings", "32.31")
    ]
    # A value nobody named the currency of is no amount of money.
    unnamed = ZZZE_WORTH.model_copy(update={"market_cap_currency": None, "trailing_pe": None})
    assert key_figure_rows(NO_FIGURES, unnamed, a_stock(), "GBP", TO_POUNDS, locale="en_GB") == []


def test_the_market_value_of_a_pence_share_is_in_pounds() -> None:
    pence = a_stock("GBP", 100)
    figures = KeyFigures(
        open=D("0.74"),
        previous_close=D("0.742"),
        day_low=D("0.739"),
        day_high=D("0.746"),
        year_low=D("0.6"),
        year_high=D("0.8125"),
        volume=None,
        dividend_yield=None,
        day=TODAY,
        day_is_today=True,
    )
    worth = Fundamentals(
        market_cap=D("20000000000"),
        market_cap_currency="GBP",
        trailing_pe=None,
        as_of=FETCHED,
        source="fake",
    )
    assert key_figure_rows(figures, worth, pence, "GBP", None, locale="en_GB") == [
        ("Open", "74p"),
        ("Previous close", "74.2p"),
        ("Today's range", "73.9p to 74.6p"),
        ("52-week range", "60p to 81.25p"),
        ("Market value", "£20B"),
    ]


def test_a_price_in_the_key_figures_is_not_cut_to_the_currencys_decimals() -> None:
    # A third of 40 dollars, as a split left it, and a coin of a fraction of a cent.
    figures = KeyFigures(
        open=D("13.333333333333333333333333333333"),
        previous_close=D("0.0004"),
        day_low=None,
        day_high=None,
        year_low=None,
        year_high=None,
        volume=None,
        dividend_yield=None,
    )
    rows = dict(key_figure_rows(figures, None, a_stock("USD"), "GBP", None, locale="en_GB"))
    assert (rows["Open"], rows["Previous close"]) == ("US$13.3333", "US$0.0004")


def test_the_note_gives_the_date_the_source_and_its_credit() -> None:
    credit = Credit(text="Made-up credit", url="https://example.com", where="beside_prices")
    assert fundamentals_note(ZZZE_WORTH, "Fake", credit, locale="en_GB") == (
        "Market value and price to earnings as of 17 Nov 2026, from Fake.",
        credit,
    )
    assert fundamentals_note(ZZZE_WORTH, "Fake", None, locale="en_GB") == (
        "Market value and price to earnings as of 17 Nov 2026, from Fake.",
        None,
    )
    # With neither figure shown there is nothing to date.
    nothing_said = ZZZE_WORTH.model_copy(
        update={"market_cap": None, "market_cap_currency": None, "trailing_pe": None}
    )
    assert fundamentals_note(nothing_said, "Fake", credit, locale="en_GB") is None
    assert fundamentals_note(None, "Fake", credit, locale="en_GB") is None


def test_the_notes_date_is_the_readers_own_day() -> None:
    late = ZZZE_WORTH.model_copy(update={"as_of": datetime(2026, 11, 17, 23, 30, tzinfo=UTC)})
    said = fundamentals_note(late, "Fake", None, locale="en_GB", zone="Asia/Tokyo")
    assert said is not None and "as of 18 Nov 2026" in said[0]


def view(**changed: Any) -> Any:
    given: dict[str, Any] = {
        "source_name": "Fake",
        "credit": None,
        "pending": False,
        "tries": 0,
        "zone": "UTC",
        "locale": "en_GB",
    }
    figures = changed.pop("figures", NO_FIGURES)
    worth = changed.pop("worth", ZZZE_WORTH)
    given.update(changed)
    return key_figures_view(figures, worth, a_stock(), "GBP", TO_POUNDS, **given)


def test_the_key_figures_ask_again_only_while_a_fetch_is_under_way() -> None:
    assert view().poll is None
    assert view(pending=True).poll == "/stocks/7/key-figures?try=1"
    assert view(pending=True, tries=4).poll == "/stocks/7/key-figures?try=5"
    # Five times asked and still nothing: it stops.
    assert view(pending=True, tries=5).poll is None
    assert view(pending=True, tries=99).poll is None


def test_a_yield_says_where_it_comes_from() -> None:
    with_yield = view(figures=ALL_FIGURES)
    assert with_yield.yield_note == (
        "The dividend yield is worked out from the dividends stored here: those of the"
        " last 365 days, over the price."
    )
    assert view().yield_note is None


def test_the_view_carries_the_rows_the_note_and_what_to_say_of_nothing() -> None:
    whole = view(figures=ALL_FIGURES)
    assert whole.instrument_id == 7 and len(whole.rows) == 8 and whole.empty is None
    assert whole.note == "Market value and price to earnings as of 17 Nov 2026, from Fake."
    bare = view(worth=None)
    assert bare.rows == () and bare.note is None
    assert bare.empty == "There are no key figures for this just now."


def test_each_cost_carries_its_own_marks_on_both_pages() -> None:
    # Not a case stored trades make (a cost in the stock's own currency is estimated only
    # when the one in the currency shown is too), but the two figures are marked apart:
    # the pounds as the gain has them, the euros beside them as they are themselves.
    zzze = Instrument(kind="share", mic="XETR", ticker="ZZZE", name="Made-up", quote_currency="EUR")
    zzze.quote_unit_scale = 1
    held = Holding(
        portfolio_id=1,
        instrument_id=1,
        quote_currency="EUR",
        method="fifo",
        quantity=D(20),
        cost_in_quote=Amount(D("1000"), "EUR", estimated=True),
        cost_price=D(50),
        quote=None,
        live_rate=None,
        gain=None,
        realised=None,
        problems=(),
    )
    gain = figures.gain_view(
        Gain("GBP", value=D("1080"), cost=D("860"), cost_at_live=D("900")),
        in_parts=True,
        locale="en_GB",
    )
    line, marks = stock_view._cost([held], gain, zzze, "GBP", "en_GB")
    assert (line, marks.text) == (
        f"Cost £860.00 (€1,000.00 (estimated), €50.00 each, worked out by: {FIFO})",
        "",
    )
    cost, cost_marks, _each, under, _in_full = holdings_view._cost(held, gain, zzze, "GBP", "en_GB")
    assert cost is not None and (cost.text, cost_marks.text) == ("£860.00", "")
    assert under == f"€1,000.00 (estimated), €50.00 each, {FIFO}"

    # The other way round, which trades do make: the pounds are marked, the euros not.
    estimated = figures.gain_view(
        Gain("GBP", value=D("1080"), cost=D("860"), cost_at_live=D("900"), estimated=True),
        in_parts=True,
        locale="en_GB",
    )
    exact = replace(held, cost_in_quote=Amount(D("1000"), "EUR"))
    line, marks = stock_view._cost([exact], estimated, zzze, "GBP", "en_GB")
    assert (line, marks.text) == (
        f"Cost £860.00 (€1,000.00, €50.00 each, worked out by: {FIFO})",
        "estimated",
    )
