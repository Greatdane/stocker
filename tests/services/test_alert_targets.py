"""The target of an alert that follows what the shares held cost.

The provider is the fake one. Every symbol, price and split is made up. The clock
stands at noon on Thursday 12 March 2026.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import money_data
import pytest
from money_data import LOCALE, NOW
from sqlalchemy.orm import Session, sessionmaker

from stocker import after_trade
from stocker.config import Settings
from stocker.datalayer import DataLayer, build_data_layer
from stocker.db.models import Alert, AlertDirection, Instrument, Portfolio
from stocker.domain.lots import Side
from stocker.services import alerts
from stocker.services.alert_targets import FollowTargets, follow_target
from stocker.services.alerts import NewAlert
from stocker.services.portfolios import delete_portfolio, set_cost_method

# When the alerts here were made: an hour before the clock's noon.
TYPED = NOW - timedelta(hours=1)
JANUARY = date(2026, 1, 12)
FEBRUARY = date(2026, 2, 12)
MARCH = date(2026, 3, 2)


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


def share(data: DataLayer, ticker: str = "ZZZT") -> Instrument:
    """A stored share in euros, which the fake provider prices at 65."""
    assert data.fake is not None
    data.fake.set_quote(ticker, D("65"), "EUR")
    with data.session_factory.begin() as session:
        stored = money_data.instrument(session, currency="EUR", ticker=ticker, provider="fake")
        session.expunge(stored)
        return stored


def broker(data: DataLayer, name: str = "Broker A") -> Portfolio:
    with data.session_factory.begin() as session:
        stored = money_data.portfolio(session, name)
        session.expunge(stored)
        return stored


def trade(
    data: DataLayer,
    portfolio: Portfolio,
    instrument: Instrument,
    side: Side,
    day: date,
    quantity: int,
    price: int,
    **more: Any,
) -> None:
    with data.session_factory.begin() as session:
        money_data.trade(session, portfolio, instrument, side, day, quantity, price, **more)


def following(
    data: DataLayer,
    instrument: Instrument,
    pct: str = "20",
    direction: AlertDirection = "rises_to",
    portfolio: Portfolio | None = None,
    threshold: str = "1",
    **more: Any,
) -> int:
    """An alert that follows the cost, stored with ``threshold`` as its target."""
    with data.session_factory.begin() as session:
        return alerts.create_alert(
            session,
            NewAlert(
                instrument_id=instrument.id,
                kind="pct_cost",
                direction=direction,
                threshold=D(threshold),
                follow_pct=D(pct),
                portfolio_id=None if portfolio is None else portfolio.id,
                **more,
            ),
            TYPED,
        ).id


def stored(data: DataLayer, alert_id: int) -> Alert:
    with data.session_factory() as session:
        return session.get_one(Alert, alert_id)


def change(data: DataLayer, alert_id: int, **values: Any) -> None:
    with data.session_factory.begin() as session:
        alert = session.get_one(Alert, alert_id)
        for name, value in values.items():
            setattr(alert, name, value)


# --- the arithmetic ------------------------------------------------------------------------


def test_twenty_percent_above_what_a_share_cost() -> None:
    # G15: 1000 / 20 = 50; x 1.20
    assert follow_target(D("1000"), D("20"), "rises_to", D("20")) == D("60")
    # G16: 2400 / 40 = 60; x 1.20
    assert follow_target(D("2400"), D("40"), "rises_to", D("20")) == D("72")
    # G16: 60 x 0.90
    assert follow_target(D("2400"), D("40"), "falls_to", D("10")) == D("54")


def test_a_cost_that_does_not_divide_is_cut_at_six_places() -> None:
    # 33.333... x 1.10 = 36.6666...
    target = follow_target(D("100"), D("3"), "rises_to", D("10"))
    assert target == D("36.666667") and str(target) == "36.666667"


def test_a_target_is_written_without_zeros_at_its_end() -> None:
    assert str(follow_target(D("1000.00"), D("20"), "rises_to", D("20.0"))) == "60"
    assert str(follow_target(D("1000"), D("400"), "rises_to", D("20"))) == "3"
    assert str(follow_target(D("101"), D("2"), "falls_to", D("1"))) == "49.995"


def test_a_target_is_only_for_rises_to_and_falls_to() -> None:
    with pytest.raises(ValueError):
        follow_target(D("1000"), D("20"), "moves", D("20"))


# --- from what is held ---------------------------------------------------------------------


async def test_buying_more_moves_the_target(data: DataLayer) -> None:
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    # G15
    assert await data.follow_targets.target_for(zzzt.id, None, "rises_to", D("20")) == D("60")
    alert = following(data, zzzt, threshold="60")
    # It has fired and waits: a refresh that finds the same target is no change.
    change(data, alert, armed=False)
    assert await data.follow_targets.refresh() == 0
    assert stored(data, alert).armed is False

    trade(data, a, zzzt, "buy", FEBRUARY, 20, 70)
    # G16
    assert await data.follow_targets.refresh() == 1
    now = stored(data, alert)
    assert (now.threshold, now.original_threshold) == (D("72"), D("72"))
    # Ruling R-F1: a target that moved arms nothing. The alert waits for the price.
    assert now.target_known is True and now.armed is False
    # When it was typed is not the refresh's to say.
    assert now.target_typed_at == TYPED and now.created_at == TYPED
    assert await data.follow_targets.target_for(zzzt.id, None, "falls_to", D("10")) == D("54")


async def test_a_target_follows_its_own_portfolio(data: DataLayer) -> None:
    # G17
    zzzt, a, b = share(data), broker(data), broker(data, "Broker B")
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    trade(data, b, zzzt, "buy", FEBRUARY, 20, 70)
    of_a = following(data, zzzt, portfolio=a)
    of_b = following(data, zzzt, portfolio=b)
    of_all = following(data, zzzt)
    assert await data.follow_targets.refresh() == 3
    assert [stored(data, one).threshold for one in (of_a, of_b, of_all)] == [
        D("60"),
        D("84"),
        D("72"),
    ]


async def test_selling_everything_leaves_the_alert_waiting(data: DataLayer) -> None:
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    trade(data, a, zzzt, "buy", FEBRUARY, 20, 70)
    alert = following(data, zzzt)
    await data.follow_targets.refresh()
    assert stored(data, alert).threshold == D("72")

    trade(data, a, zzzt, "sell", MARCH, 40, 80)
    assert await data.follow_targets.target_for(zzzt.id, None, "rises_to", D("20")) is None
    assert await data.follow_targets.refresh() == 1
    now = stored(data, alert)
    assert now.target_known is False
    assert (now.threshold, now.original_threshold) == (D("72"), D("72"))
    assert now.status == "active" and now.target_typed_at == TYPED
    assert await data.follow_targets.refresh() == 0


async def test_buying_again_makes_the_target_known_and_arms_nothing(data: DataLayer) -> None:
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    alert = following(data, zzzt, threshold="60")
    trade(data, a, zzzt, "sell", FEBRUARY, 20, 80)
    await data.follow_targets.refresh()
    change(data, alert, armed=False)
    assert stored(data, alert).target_known is False

    # At another price: 70 x 1.20 is a new target. An alert that has fired and waits
    # still waits (ruling R-F1): only a price back across the new target arms it.
    trade(data, a, zzzt, "buy", MARCH, 10, 70)
    assert await data.follow_targets.refresh() == 1
    now = stored(data, alert)
    assert (now.threshold, now.target_known, now.armed) == (D("84"), True, False)


async def test_a_target_known_again_at_the_same_price_arms_nothing(data: DataLayer) -> None:
    # A cost can be unknown for a moment. An alert that fired and waits for the price
    # to move back must not fire again for that alone.
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    alert = following(data, zzzt, threshold="60", after_fire="keep")
    change(data, alert, armed=False, target_known=False)
    assert await data.follow_targets.refresh() == 1
    now = stored(data, alert)
    assert (now.threshold, now.target_known, now.armed) == (D("60"), True, False)

    # And after everything was sold and bought again at the price of the first time.
    trade(data, a, zzzt, "sell", FEBRUARY, 20, 80)
    assert await data.follow_targets.refresh() == 1
    trade(data, a, zzzt, "buy", MARCH, 10, 50)
    assert await data.follow_targets.refresh() == 1
    now = stored(data, alert)
    assert (now.threshold, now.target_known, now.armed) == (D("60"), True, False)


async def test_a_split_leaves_a_followed_target_on_todays_shares(data: DataLayer) -> None:
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    alert = following(data, zzzt)
    with data.session_factory.begin() as session:
        money_data.stored_split(session, session.get_one(Instrument, zzzt.id), FEBRUARY, 1, 2)
    # 1000 / 40 = 25; x 1.20
    assert await after_trade.alerts_follow(data, zzzt.id) == 1
    now = stored(data, alert)
    assert (now.threshold, now.original_threshold) == (D("30"), D("30"))
    # A split is worked into a typed target, never into one that follows the cost.
    assert now.split_adjusted_through is None


async def test_a_split_does_not_arm_a_followed_alert_that_waits(data: DataLayer) -> None:
    # Ruling R-F1. 20% above a cost of 50 is 60. The alert fired at 61 and waits. A
    # 2-for-1 split halves the cost and the target, and the price with them: nothing
    # has moved back, and the alert must not fire again at 30.50.
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    alert = following(data, zzzt, threshold="60", after_fire="keep")
    change(data, alert, armed=False)
    with data.session_factory.begin() as session:
        money_data.stored_split(session, session.get_one(Instrument, zzzt.id), FEBRUARY, 1, 2)
    # 1000 / 40 = 25; x 1.20
    assert await after_trade.alerts_follow(data, zzzt.id) == 1
    now = stored(data, alert)
    assert (now.threshold, now.target_known, now.armed) == (D("30"), True, False)


async def test_a_cost_that_cannot_be_worked_out_is_not_known(data: DataLayer) -> None:
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    alert = following(data, zzzt, threshold="60")
    # Fees in pounds, and no source has what a pound was in euros that day.
    trade(
        data,
        a,
        zzzt,
        "buy",
        FEBRUARY,
        20,
        70,
        fees=D("5"),
        fee_currency="GBP",
        paid_currency="GBP",
    )
    assert await data.follow_targets.target_for(zzzt.id, None, "rises_to", D("20")) is None
    assert await data.follow_targets.refresh() == 1
    now = stored(data, alert)
    assert (now.target_known, now.threshold) == (False, D("60"))


async def test_refresh_changes_nothing_twice(data: DataLayer) -> None:
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    following(data, zzzt)
    following(data, zzzt, pct="10", direction="falls_to")
    assert await data.follow_targets.refresh() == 2
    assert await data.follow_targets.refresh() == 0


async def test_one_stocks_alerts_alone_can_be_refreshed(data: DataLayer) -> None:
    zzzt, other, a = share(data), share(data, "ZZZU"), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    trade(data, a, other, "buy", JANUARY, 10, 10)
    mine = following(data, zzzt)
    theirs = following(data, other)
    assert await data.follow_targets.refresh(zzzt.id) == 1
    assert stored(data, mine).threshold == D("60")
    assert stored(data, theirs).threshold == D("1")
    assert await after_trade.alerts_follow(data, other.id) == 1
    assert stored(data, theirs).threshold == D("12")


async def test_a_typed_target_is_never_a_followed_one(data: DataLayer) -> None:
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    with data.session_factory.begin() as session:
        typed = alerts.create_alert(
            session,
            NewAlert(instrument_id=zzzt.id, kind="price", direction="rises_to", threshold=D("99")),
            TYPED,
        ).id
    assert await data.follow_targets.refresh() == 0
    assert stored(data, typed).threshold == D("99")


async def test_a_paused_alert_and_a_fired_one_follow_the_cost_too(data: DataLayer) -> None:
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    paused, fired = following(data, zzzt), following(data, zzzt, pct="10")
    change(data, paused, status="paused")
    change(data, fired, status="fired")
    assert await data.follow_targets.refresh() == 2
    assert (stored(data, paused).threshold, stored(data, paused).status) == (D("60"), "paused")
    assert (stored(data, fired).threshold, stored(data, fired).status) == (D("55"), "fired")


async def test_a_target_of_nothing_or_less_is_not_known(data: DataLayer) -> None:
    # Ruling 108: a fall of all of the cost is a target of nothing.
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    # The writer refuses one now: this is a row from before it did, put there directly.
    alert = following(data, zzzt, pct="10", direction="falls_to", threshold="45")
    with data.session_factory.begin() as session:
        session.get_one(Alert, alert).follow_pct = D("100")
    assert await data.follow_targets.target_for(zzzt.id, None, "falls_to", D("100")) is None
    assert await data.follow_targets.target_for(zzzt.id, None, "falls_to", D("250")) is None
    assert await data.follow_targets.refresh() == 1
    now = stored(data, alert)
    assert (now.target_known, now.threshold) == (False, D("45"))


async def test_an_edit_between_the_reading_and_the_writing_is_left_as_typed(
    data: DataLayer, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ruling 97.
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    edited, other = following(data, zzzt), following(data, zzzt, pct="10")
    summary = data.holdings.summary

    async def slow(*args: Any, **more: Any) -> Any:
        answer = await summary(*args, **more)
        # While the cost is worked out, the first alert is made a typed price.
        with data.session_factory.begin() as session:
            alerts.edit_alert(
                session,
                edited,
                NewAlert(
                    instrument_id=zzzt.id, kind="price", direction="rises_to", threshold=D("99")
                ),
                NOW,
            )
        return answer

    monkeypatch.setattr(data.holdings, "summary", slow)
    assert await data.follow_targets.refresh() == 1
    now = stored(data, edited)
    assert (now.kind, now.threshold, now.original_threshold) == ("price", D("99"), D("99"))
    assert now.target_typed_at == NOW
    assert stored(data, other).threshold == D("55")


async def test_another_percent_typed_meanwhile_waits_for_the_next_refresh(
    data: DataLayer, monkeypatch: pytest.MonkeyPatch
) -> None:
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    alert = following(data, zzzt, threshold="60")
    summary = data.holdings.summary

    async def slow(*args: Any, **more: Any) -> Any:
        answer = await summary(*args, **more)
        change(data, alert, follow_pct=D("50"), threshold=D("75"), original_threshold=D("75"))
        return answer

    monkeypatch.setattr(data.holdings, "summary", slow)
    assert await data.follow_targets.refresh() == 0
    assert stored(data, alert).threshold == D("75")


async def test_an_alert_deleted_meanwhile_is_passed_over(
    data: DataLayer, monkeypatch: pytest.MonkeyPatch
) -> None:
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    alert = following(data, zzzt)
    summary = data.holdings.summary

    async def slow(*args: Any, **more: Any) -> Any:
        answer = await summary(*args, **more)
        with data.session_factory.begin() as session:
            alerts.delete_alerts(session, [alert])
        return answer

    monkeypatch.setattr(data.holdings, "summary", slow)
    assert await data.follow_targets.refresh() == 0


async def test_one_alert_that_fails_does_not_stop_the_rest(
    data: DataLayer, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    zzzt, other, a = share(data), share(data, "ZZZU"), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    trade(data, a, other, "buy", JANUARY, 10, 10)
    broken = following(data, zzzt, threshold="60")
    sound = following(data, other)
    summary = data.holdings.summary

    async def failing(display: str, portfolio_id: int | None = None, **more: Any) -> Any:
        if more.get("instrument_id") == zzzt.id:
            raise RuntimeError("a secret that must not be logged")
        return await summary(display, portfolio_id, **more)

    monkeypatch.setattr(data.holdings, "summary", failing)
    with caplog.at_level(logging.WARNING):
        # The one whose cost could not be asked for waits, and says so; the other is set.
        assert await data.follow_targets.refresh() == 2
    assert stored(data, sound).threshold == D("12")
    now = stored(data, broken)
    assert (now.target_known, now.threshold) == (False, D("60"))
    assert "RuntimeError" in caplog.text and "a secret" not in caplog.text
    assert await data.follow_targets.target_for(zzzt.id, None, "rises_to", D("20")) is None


async def test_the_cost_of_a_scope_is_asked_for_once(
    data: DataLayer, monkeypatch: pytest.MonkeyPatch
) -> None:
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    following(data, zzzt)
    following(data, zzzt, pct="10", direction="falls_to")
    following(data, zzzt, portfolio=a)
    summary = data.holdings.summary
    asked: list[tuple[str, int | None, int | None]] = []

    async def counting(display: str, portfolio_id: int | None = None, **more: Any) -> Any:
        asked.append((display, portfolio_id, more.get("instrument_id")))
        return await summary(display, portfolio_id, **more)

    monkeypatch.setattr(data.holdings, "summary", counting)
    assert await data.follow_targets.refresh() == 3
    # In the stock's own currency, so that no exchange rate of today is needed.
    assert sorted(asked, key=str) == [("EUR", a.id, zzzt.id), ("EUR", None, zzzt.id)]


async def test_changing_how_cost_is_worked_out_moves_the_target(data: DataLayer) -> None:
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 10, 10)
    trade(data, a, zzzt, "buy", FEBRUARY, 10, 20)
    trade(data, a, zzzt, "sell", MARCH, 10, 30)
    alert = following(data, zzzt)
    # First in, first out: the ten left cost 20 each; x 1.20
    assert await data.follow_targets.refresh() == 1
    assert stored(data, alert).threshold == D("24")
    with data.session_factory.begin() as session:
        set_cost_method(session, a.id, "average")
    # Average: (100 + 200) / 20 = 15 each; x 1.20
    assert await data.follow_targets.refresh() == 1
    assert stored(data, alert).threshold == D("18")


async def test_an_alert_on_a_deleted_portfolio_goes_with_it(data: DataLayer) -> None:
    # Owner decision Q5, and Review Focus 3.
    zzzt, a, b = share(data), broker(data), broker(data, "Broker B")
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    trade(data, b, zzzt, "buy", FEBRUARY, 20, 70)
    of_b = following(data, zzzt, portfolio=b)
    of_all = following(data, zzzt)
    await data.follow_targets.refresh()
    assert stored(data, of_all).threshold == D("72")

    with data.session_factory.begin() as session:
        delete_portfolio(session, b.id, locale=LOCALE, with_trades=True)
    with data.session_factory() as session:
        assert session.get(Alert, of_b) is None
    assert await data.follow_targets.refresh() == 1
    assert stored(data, of_all).threshold == D("60")
    assert await data.follow_targets.target_for(zzzt.id, b.id, "rises_to", D("20")) is None


async def test_nothing_is_followed_for_a_stock_that_is_not_stored(data: DataLayer) -> None:
    assert await data.follow_targets.target_for(99, None, "rises_to", D("20")) is None
    assert await data.follow_targets.refresh(99) == 0
    assert await data.follow_targets.refresh() == 0
    assert isinstance(data.follow_targets, FollowTargets)


async def test_two_refreshes_at_once_do_not_cross(
    data: DataLayer, monkeypatch: pytest.MonkeyPatch
) -> None:
    zzzt, a = share(data), broker(data)
    trade(data, a, zzzt, "buy", JANUARY, 20, 50)
    alert = following(data, zzzt)
    summary = data.holdings.summary
    asked: list[int] = []
    has_read, may_go_on = asyncio.Event(), asyncio.Event()

    async def slow(*args: Any, **more: Any) -> Any:
        asked.append(len(asked))
        answer = await summary(*args, **more)
        if len(asked) == 1:
            # The first refresh holds the cost of 20 at 50, and is kept from writing it.
            has_read.set()
            await may_go_on.wait()
        return answer

    monkeypatch.setattr(data.holdings, "summary", slow)
    first = asyncio.create_task(data.follow_targets.refresh())
    await has_read.wait()
    # Meanwhile more is bought, and the refresh that follows the trade is asked for.
    trade(data, a, zzzt, "buy", FEBRUARY, 20, 70)
    second = asyncio.create_task(after_trade.alerts_follow(data, zzzt.id))
    await asyncio.sleep(0.2)
    # It waits: it has asked for no cost, and has written nothing.
    assert len(asked) == 1 and not second.done()
    assert stored(data, alert).threshold == D("1")

    may_go_on.set()
    assert await first == 1
    assert await second == 1
    # The newer cost is the one that stays: G16, not G15 written over it.
    assert stored(data, alert).threshold == D("72")


async def test_a_refresh_that_fails_after_a_change_is_logged_and_not_raised(
    data: DataLayer, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def failing(instrument_id: int | None = None) -> int:
        raise RuntimeError("a secret that must not be logged")

    monkeypatch.setattr(data.follow_targets, "refresh", failing)
    with caplog.at_level(logging.WARNING):
        assert await after_trade.alerts_follow(data, 1) == 0
        assert await after_trade.all_alerts_follow(data) == 0
    assert caplog.text.count("RuntimeError") == 2 and "a secret" not in caplog.text
