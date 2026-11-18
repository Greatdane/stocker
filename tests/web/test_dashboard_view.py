"""What the watchlists and the dashboard show beside a price: a small chart, and the
alert the price is nearest to.

Every symbol and price is made up.
"""

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D
from typing import Literal

import money_data
import pytest
import time_machine
from fastapi import FastAPI
from golden_dashboard import GoldenIds, store_golden_dashboard
from sqlalchemy.orm import Session, sessionmaker

from stocker.datalayer import DataLayer
from stocker.db.models import Alert, Instrument, NotificationLog, Portfolio
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.exact import divide
from stocker.domain.types import Quote
from stocker.providers.fake import FakeProvider
from stocker.providers.registry import Credit
from stocker.services.pins import add_pin
from stocker.services.watchlists import add_item, create_watchlist
from stocker.web.dashboard_view import (
    FiredLine,
    NearAlert,
    alerts_near,
    fired_recently,
    movers,
    nearest_alert,
    pin_cards,
    portfolio_rows,
    sparkline,
)
from stocker.web.prices import NoPrice, PriceView

NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)


def alert(
    alert_id: int,
    direction: Literal["rises_to", "falls_to"],
    threshold: str,
    status: Literal["active", "paused", "fired"] = "active",
) -> Alert:
    return Alert(
        id=alert_id,
        user_id=1,
        instrument_id=1,
        kind="price",
        direction=direction,
        threshold=D(threshold),
        original_threshold=D(threshold),
        status=status,
        created_at=NOW,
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


# --- the small chart -----------------------------------------------------------------------


def test_a_sparkline_runs_left_to_right_and_low_to_high() -> None:
    assert sparkline([D("10"), D("20"), D("15")]) == "0.0,34.0 55.0,2.0 110.0,18.0"
    assert sparkline([D("10")]) is None and sparkline([D("5"), D("5")]) == "0.0,18.0 110.0,18.0"


def test_a_sparkline_with_nothing_to_draw_is_none() -> None:
    assert sparkline([]) is None


def test_a_sparkline_fits_the_room_it_is_given_and_rounds_to_one_place() -> None:
    assert sparkline([D("1"), D("2"), D("4"), D("3")], width=100, height=20) == (
        "0.0,18.0 33.3,12.7 66.7,2.0 100.0,7.3"
    )
    # Prices of any size, and of many places: only their shape is drawn.
    assert sparkline([D("0.000001234"), D("0.000001236"), D("0.000001235")]) == (
        "0.0,34.0 55.0,2.0 110.0,18.0"
    )


# --- the nearest alert ---------------------------------------------------------------------


def test_the_nearest_alert_is_the_closest_active_one() -> None:
    alerts = [
        alert(1, "rises_to", "76"),
        alert(2, "falls_to", "65"),
        # Nearer than either, and not counted: it is not waiting for anything.
        alert(3, "rises_to", "70", "paused"),
        alert(4, "falls_to", "69", "fired"),
    ]
    price = quote("69.36")
    assert nearest_alert(alerts, price, False, 1, locale="en_GB") == NearAlert(
        label="Buy",
        target="€65.00",
        away="€4.36 away (6.29%)",
        fraction=divide(D("4.36"), D("69.36")),
    )
    held = nearest_alert(alerts, price, True, 1, locale="en_GB")
    assert held is not None and held.label == "Warn me"
    above = nearest_alert(alerts[:1], price, True, 1, locale="en_GB")
    assert above is not None
    assert (above.label, above.target, above.away) == ("Sell", "€76.00", "€6.64 away (9.57%)")


def test_there_is_no_nearest_alert_without_an_active_one_or_without_a_price() -> None:
    assert nearest_alert([], quote("69.36"), False, 1, locale="en_GB") is None
    paused = [alert(1, "rises_to", "70", "paused")]
    assert nearest_alert(paused, quote("69.36"), False, 1, locale="en_GB") is None
    assert nearest_alert([alert(1, "rises_to", "76")], None, False, 1, locale="en_GB") is None


def test_two_alerts_as_near_as_each_other_give_the_one_made_first() -> None:
    alerts = [alert(2, "falls_to", "68"), alert(1, "rises_to", "72")]
    near = nearest_alert(alerts, quote("70"), False, 1, locale="en_GB")
    assert near is not None and (near.label, near.target) == ("Watch", "€72.00")


def test_a_pence_share_has_its_target_and_its_distance_in_pence() -> None:
    near = nearest_alert(
        [alert(1, "rises_to", "0.80")], quote("0.742", "GBP"), True, 100, locale="en_GB"
    )
    assert near is not None
    assert (near.label, near.target, near.away) == ("Sell", "80p", "5.8p away (7.82%)")


def test_a_distance_smaller_than_a_cent_is_not_rounded_away() -> None:
    near = nearest_alert(
        [alert(1, "rises_to", "69.3604")], quote("69.36"), False, 1, locale="en_GB"
    )
    assert near is not None
    assert (near.target, near.away) == ("€69.3604", "€0.0004 away (0%)")


# --- the dashboard's sections --------------------------------------------------------------
#
# The holdings are the golden dashboard's (``tests/services/golden_dashboard.py``). The
# alerts are the mockup's three, on made-up stocks: 400 against 390.84, 2700 against
# 2845, 76 against 69.36.


@pytest.fixture
def frozen(app: FastAPI) -> Iterator[None]:
    """The clock stands still, once the application is up."""
    with time_machine.travel(NOW, tick=False):
        yield


def golden(db: sessionmaker[Session], fake: FakeProvider, *, usd: bool = False) -> GoldenIds:
    with db.begin() as session:
        return store_golden_dashboard(session, fake, provider="fake", usd=usd)


def stock(
    db: sessionmaker[Session],
    fake: FakeProvider,
    ticker: str,
    currency: str,
    price: str,
    prev_close: str | None = None,
    *,
    name: str | None = None,
) -> int:
    with db.begin() as session:
        stored = money_data.instrument(session, currency=currency, ticker=ticker, provider="fake")
        stored.name = name or f"Made-up {ticker}"
        instrument_id = stored.id
    fake.set_quote(
        ticker, D(price), currency, prev_close=None if prev_close is None else D(prev_close)
    )
    return instrument_id


def stored_alert(
    db: sessionmaker[Session],
    instrument_id: int,
    direction: Literal["rises_to", "falls_to"],
    threshold: str,
    status: Literal["active", "paused", "fired"] = "active",
) -> int:
    with db.begin() as session:
        row = Alert(
            user_id=1,
            instrument_id=instrument_id,
            direction=direction,
            threshold=D(threshold),
            original_threshold=D(threshold),
            status=status,
            created_at=NOW,
        )
        session.add(row)
        session.flush()
        return row.id


def logged(
    db: sessionmaker[Session],
    alert_id: int | None,
    title: str,
    sent_at: datetime,
    *,
    channel: str = "in_app",
    cause: str = "target_reached",
    price: str | None = None,
) -> None:
    with db.begin() as session:
        session.add(
            NotificationLog(
                alert_id=alert_id,
                sent_at=sent_at,
                cause=cause,
                price=None if price is None else D(price),
                channel=channel,
                title=title,
                body="",
                delivered=True,
            )
        )


def mockup_alerts(db: sessionmaker[Session], fake: FakeProvider) -> tuple[int, int, int]:
    # Stored furthest first, so that the order is the distance's and not the order made.
    vw = stock(db, fake, "ZZZV", "EUR", "69.36", name="Made-up Motors")
    toyo = stock(db, fake, "ZZZY", "JPY", "2845", name="Made-up Cars")
    tesla = stock(db, fake, "ZZZT", "USD", "390.84", name="Made-up Electric")
    stored_alert(db, vw, "rises_to", "76")
    stored_alert(db, toyo, "falls_to", "2700")
    stored_alert(db, tesla, "rises_to", "400")
    return tesla, toyo, vw


@pytest.mark.usefixtures("frozen")
async def test_the_portfolio_rows_are_as_worked_and_the_total_row_is_the_top_figure(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    t, rows = await portfolio_rows(data, "GBP", locale="en_GB")
    assert [
        (
            r.name,
            r.worth and r.worth.text,
            r.today and r.today.money.text,
            r.today and r.today.percent,
            r.gain and r.gain.money.text,
            r.gain and r.gain.percent,
        )
        for r in rows
    ] == [
        ("Broker A", "£2,380.00", "£5.60", "0.24%", "£415.00", "21.12%"),
        ("Broker B", "£900.00", "£15.00", "1.69%", "£95.00", "11.8%"),
        ("All portfolios", "£3,280.00", "£20.60", "0.63%", "£510.00", "18.41%"),
    ]
    assert t.gain is not None and rows[-1].gain is not None
    assert rows[-1].worth == t.worth and rows[-1].gain.money == t.gain.total.money
    assert rows[-1].today == t.today and rows[-1].id is None
    assert (rows[0].count, rows[0].method) == ("2 stocks", "First in, first out")
    assert (rows[1].count, rows[1].method) == ("1 stock", "Average cost")
    assert (rows[-1].count, rows[-1].method) == (None, None)


@pytest.mark.usefixtures("frozen")
async def test_in_dollars_each_row_carries_its_gains_mark(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider, usd=True)
    t, rows = await portfolio_rows(data, "USD", locale="en_GB")
    assert t.gain is not None and t.gain.total.money.text == "US$815.25"
    assert rows[-1].gain_marks == t.gain.marks and t.gain.marks.text == "estimated"
    # Broker B's dollar share was paid for in pounds at a rate of its day: nothing in it
    # is estimated.
    assert [row.gain_marks.text for row in rows] == ["estimated", "", "estimated"]


@pytest.mark.usefixtures("frozen")
async def test_a_holding_left_out_is_named_in_its_portfolios_row(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    fake_provider.fail("ZZZU", ProviderUnavailable("down"))
    t, rows = await portfolio_rows(data, "GBP", locale="en_GB")
    sentence = (
        "Made-up Dollar Co in Broker B is left out of the gain since you bought. "
        "No price could be had for it just now. It is not in today's change either."
    )
    assert t.left_out == (sentence,)
    a, b, total = rows
    assert a.left_out == () and b.left_out == (sentence,)
    # Nothing of Broker B is in a total: no figure stands for it, not even a nought.
    assert (b.worth, b.today, b.gain) == (None, None, None)
    assert total.worth is not None and total.worth.text == "£2,380.00"


@pytest.mark.usefixtures("frozen")
async def test_the_rows_carry_the_credit_of_their_prices(
    data: DataLayer,
    db: sessionmaker[Session],
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    golden(db, fake_provider)
    credit = Credit("Prices by Made-up Data", "https://made-up.example/", "beside_prices")
    spec = replace(data.registry.get("fake"), credit=credit)
    monkeypatch.setattr(data.registry, "get", lambda provider_id: spec)
    t, rows = await portfolio_rows(data, "GBP", locale="en_GB")
    assert t.credits == (credit,)
    assert [row.credits for row in rows] == [(credit,), (credit,), (credit,)]


@pytest.mark.usefixtures("frozen")
async def test_alerts_are_sorted_by_how_close_they_are(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    tesla, toyo, vw = mockup_alerts(db, fake_provider)
    # Paused: not waiting for anything, and counted among all the alerts all the same.
    stored_alert(db, tesla, "rises_to", "391", "paused")
    near, count, _waiting = await alerts_near(data, locale="en_GB")
    assert count == 4
    assert [(a.name, a.label, a.target, a.away, a.percent) for a in near] == [
        ("Made-up Electric", "Watch", "at US$400.00", "US$9.16 away", "2.34%"),
        ("Made-up Cars", "Buy", "at JP¥2,700", "JP¥145 away", "5.1%"),
        ("Made-up Motors", "Watch", "at €76.00", "€6.64 away", "9.57%"),
    ]
    assert [a.url for a in near] == [f"/stocks/{tesla}", f"/stocks/{toyo}", f"/stocks/{vw}"]
    assert [a.ticker for a in near] == ["ZZZT", "ZZZY", "ZZZV"]
    two, _count, _waiting = await alerts_near(data, limit=2, locale="en_GB")
    assert [a.name for a in two] == ["Made-up Electric", "Made-up Cars"]


@pytest.mark.usefixtures("frozen")
async def test_an_alert_on_a_stock_held_is_to_sell_and_one_with_no_price_is_not_near(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    stored_alert(db, ids.zzzu, "rises_to", "125")
    gone = stock(db, fake_provider, "ZZZN", "USD", "10")
    stored_alert(db, gone, "rises_to", "11")
    fake_provider.fail("ZZZN", ProviderUnavailable("down"))
    near, count, _waiting = await alerts_near(data, locale="en_GB")
    assert count == 2
    assert [(a.name, a.label, a.target, a.away, a.percent) for a in near] == [
        ("Made-up Dollar Co", "Sell", "at US$125.00", "US$5.00 away", "4.17%")
    ]
    # Both are waiting for a price, though only one could be had.
    assert (await alerts_near(data, locale="en_GB")).waiting == 2


@pytest.mark.usefixtures("frozen")
async def test_a_pence_share_is_near_its_alert_in_pence(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    with db.begin() as session:
        stored = money_data.instrument(session, currency="GBP", ticker="ZZZP", provider="fake")
        stored.quote_unit_scale = 100
        pence = stored.id
    fake_provider.set_quote("ZZZP", D("74.2"), "GBp")
    stored_alert(db, pence, "rises_to", "0.80")
    near, _count, _waiting = await alerts_near(data, locale="en_GB")
    assert [(a.target, a.away, a.percent) for a in near] == [("at 80p", "5.8p away", "7.82%")]


@pytest.mark.usefixtures("frozen")
async def test_a_fired_alert_is_listed_under_fired_recently_and_not_among_the_near(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    _tesla, toyo, _vw = mockup_alerts(db, fake_provider)
    fired = stored_alert(db, toyo, "falls_to", "2850", "fired")
    earlier = datetime(2026, 1, 1, 16, 42, tzinfo=UTC)
    # Sent to the phone and shown in the app: one firing, listed once.
    logged(db, fired, "Made-up Cars fell to ¥2,845", earlier, channel="ntfy")
    logged(db, fired, "Made-up Cars fell to ¥2,845", earlier, price="2845")
    # A split's notice is no alert's.
    logged(db, None, "Made-up Cars split", NOW, cause="split_applied")
    # An older firing, with no price kept: never shown as a nought.
    logged(db, fired, "Made-up Cars fell to ¥2,900", datetime(2025, 12, 30, 9, 5, tzinfo=UTC))
    near, count, _waiting = await alerts_near(data, locale="en_GB")
    assert count == 4 and fired not in [a.alert_id for a in near]
    with db() as session:
        lines = fired_recently(session, locale="en_GB")
    assert lines == [
        FiredLine("Made-up Cars fell to ¥2,845", "1 Jan 2026, 16:42 UTC", f"/stocks/{toyo}"),
        FiredLine("Made-up Cars fell to ¥2,900", "30 Dec 2025, 09:05 UTC", f"/stocks/{toyo}"),
    ]
    with db() as session:
        assert len(fired_recently(session, limit=1, locale="en_GB")) == 1


@pytest.mark.usefixtures("frozen")
async def test_the_movers_are_the_biggest_moves_either_way_each_stock_once(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    moves = {
        "ZZA": ("102", "100"),  # 2% up
        "ZZB": ("97", "100"),  # 3% down
        "ZZC": ("100.5", "100"),  # half a percent up
        "ZZD": ("101", "100"),  # 1% up
        "ZZE": ("98.5", "100"),  # 1.5% down
        "ZZF": ("100.1", "100"),  # a tenth: the sixth, not shown
    }
    ids = {
        ticker: stock(db, fake_provider, ticker, "USD", now, before)
        for ticker, (now, before) in moves.items()
    }
    # No previous close: no move to put in order.
    ids["ZZG"] = stock(db, fake_provider, "ZZG", "USD", "50")
    with db.begin() as session:
        tech = create_watchlist(session, "Tech", now=NOW).id
        other = create_watchlist(session, "Other", now=NOW).id
        for ticker in ("ZZA", "ZZB", "ZZC", "ZZG"):
            add_item(session, tech, ids[ticker], now=NOW)
        # On both lists: shown once.
        for ticker in ("ZZB", "ZZD", "ZZE", "ZZF"):
            add_item(session, other, ids[ticker], now=NOW)
    fake_provider.calls.clear()
    rows = await movers(data, "USD", locale="en_GB")
    assert [row.ticker for row in rows] == ["ZZB", "ZZA", "ZZE", "ZZD", "ZZC"]
    first = rows[0]
    assert isinstance(first.price, PriceView) and first.change is not None
    assert (first.price.own, first.change.direction, first.change.percent) == (
        "US$97.00",
        "down",
        "3%",
    )
    assert first.url == f"/stocks/{ids['ZZB']}" and first.name == "Made-up ZZB"
    # Quotes alone: one call for every stock, and nothing else asked for.
    assert [call[0] for call in fake_provider.calls] == ["get_quotes"]
    assert len(await movers(data, "USD", limit=2, locale="en_GB")) == 2


async def test_with_no_list_there_are_no_movers(data: DataLayer) -> None:
    assert await movers(data, "USD", locale="en_GB") == []


@pytest.mark.usefixtures("frozen")
async def test_a_price_past_its_target_has_reached_it_and_is_not_away(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    up = stock(db, fake_provider, "ZZZR", "USD", "102", name="Made-up Risen")
    down = stock(db, fake_provider, "ZZZF", "USD", "48", name="Made-up Fallen")
    near = stock(db, fake_provider, "ZZZQ", "USD", "99", name="Made-up Near")
    # Not yet fired: the price passed the target since the alerts were last looked at.
    stored_alert(db, up, "rises_to", "100")
    stored_alert(db, down, "falls_to", "50")
    # Below a rises-to target: still on its way, however near.
    stored_alert(db, near, "rises_to", "99.5")
    found = await alerts_near(data, locale="en_GB")
    assert [(a.name, a.away, a.percent) for a in found.near] == [
        ("Made-up Risen", "Target reached", None),
        ("Made-up Fallen", "Target reached", None),
        ("Made-up Near", "US$0.50 away", "0.51%"),
    ]


# --- the pinned stocks ---------------------------------------------------------------------


def pin(db: sessionmaker[Session], *instrument_ids: int) -> None:
    with db.begin() as session:
        for instrument_id in instrument_ids:
            add_pin(session, instrument_id)


@pytest.mark.usefixtures("frozen")
async def test_a_card_for_a_held_stock_and_one_only_watched(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    watched = stock(db, fake_provider, "ZZZW", "USD", "10", "9", name="Made-up Watched")
    stored_alert(db, watched, "rises_to", "11")
    pin(db, ids.zzze, watched)
    cards = await pin_cards(data, "GBP", locale="en_GB")
    assert [card.instrument_id for card in cards] == [ids.zzze, watched]
    held, only_watched = cards
    assert (held.name, held.ticker, held.url) == ("Made-up Euro Co", "ZZZE", f"/stocks/{ids.zzze}")
    assert held.position == "You hold 20, up £220.00" and held.marks.text == ""
    assert isinstance(held.price, PriceView) and held.price.own == "€60.00"
    assert held.price.converted == "£54.00"
    assert held.market is not None and held.open is not None and held.state is not None
    assert held.alert is None
    assert only_watched.position == "Watching"
    assert only_watched.alert is not None
    assert (only_watched.alert.label, only_watched.alert.target) == ("Watch", "US$11.00")
    # Nothing is stored of its closes: no chart, and nothing was asked for to draw one.
    assert only_watched.spark is None and only_watched.direction == "flat"
    assert only_watched.market is None and only_watched.open is None
    assert not any("history" in call[0] for call in fake_provider.calls)


@pytest.mark.usefixtures("frozen")
async def test_a_card_sums_the_holdings_of_every_portfolio(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    with db.begin() as session:
        money_data.trade(
            session,
            session.get_one(Portfolio, ids.b),
            session.get_one(Instrument, ids.zzze),
            "buy",
            date(2024, 1, 10),
            5,
            50,
            paid_currency="GBP",
            paid_total=D("215.00"),
        )
    pin(db, ids.zzze)
    (card,) = await pin_cards(data, "GBP", locale="en_GB")
    # 25 at 60 euros, at 0.90: 1,350.00 pounds, for 1,075.00.
    assert card.position == "You hold 25, up £275.00"


@pytest.mark.usefixtures("frozen")
async def test_a_loss_is_worded_as_down(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    fake_provider.set_quote("ZZZE", D("40"), "EUR", prev_close=D("41"))
    pin(db, ids.zzze)
    (card,) = await pin_cards(data, "GBP", locale="en_GB")
    # 20 at 40 euros, at 0.90: 720.00 pounds, for 860.00.
    assert card.position == "You hold 20, down £140.00"


@pytest.mark.usefixtures("frozen")
async def test_a_gain_of_a_rate_of_the_past_is_marked(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider, usd=True)
    pin(db, ids.zzze)
    (card,) = await pin_cards(data, "USD", locale="en_GB")
    assert card.position.startswith("You hold 20, up US$") and card.marks.text == "estimated"


@pytest.mark.usefixtures("frozen")
async def test_a_card_with_no_price_still_shows_and_says_so(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    fake_provider.fail("ZZZE", ProviderUnavailable("down"))
    stored_alert(db, ids.zzze, "rises_to", "65")
    pin(db, ids.zzze)
    (card,) = await pin_cards(data, "GBP", locale="en_GB")
    assert isinstance(card.price, NoPrice) and card.price.sentence
    # No gain can be had: the quantity alone, and no alert is near a price there isn't.
    assert card.position == "You hold 20"
    assert card.alert is None


@pytest.mark.usefixtures("frozen")
async def test_a_coin_card_has_no_exchange(
    data: DataLayer, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    with db.begin() as session:
        coin = money_data.instrument(session, "crypto", "USD", "ZZC-USD", provider="fake")
        coin.name = "Made-up Coin"
        coin_id = coin.id
    fake_provider.set_quote("ZZC-USD", D("0.000123456789"), "USD")
    pin(db, coin_id)
    (card,) = await pin_cards(data, "USD", locale="en_GB")
    assert (card.market, card.open, card.state) == (None, None, None)
    assert card.moving


async def test_with_nothing_pinned_there_are_no_cards(data: DataLayer) -> None:
    assert await pin_cards(data, "USD", locale="en_GB") == []
