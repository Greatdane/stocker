"""Trades: stored as traded, and refused when they cannot be right.

Every symbol, price, split and name is made up.
"""

import contextlib
import random
import re
import time
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any

import money_data
import pytest
from money_data import LOCALE, NOW, TODAY, new_trade
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Instrument, Portfolio, Transaction, User
from stocker.db.session import LOCAL_USER_ID
from stocker.domain import gains
from stocker.domain.exact import MAX_PLACES, from_fraction, maths
from stocker.domain.lots import CostMethod, Oversold, Trade, build_position, split_factor
from stocker.domain.types import InstrumentKind, Split
from stocker.services.corporate_actions import applying_splits
from stocker.services.trades import (
    HOLDABLE,
    MAX_WHOLE_DIGITS,
    NewTrade,
    TradeError,
    _first_short,
    add_trade,
    add_trades,
    as_trade,
    check_trades,
    delete_trade,
    edit_trade,
    held_instrument_ids,
    trades_of,
)

D = Decimal
DAY = date(2024, 1, 10)


@pytest.fixture
def p(session: Session) -> Portfolio:
    return money_data.portfolio(session)


@pytest.fixture
def share(session: Session) -> Instrument:
    return money_data.instrument(session)


def refused(session: Session, new: Any, field: str) -> TradeError:
    """``new`` is refused over ``field``, with a sentence, and stores nothing."""
    before = [as_trade(row) for row in trades_of(session)]
    with pytest.raises(TradeError) as error:
        add_trade(session, new, now=NOW, locale=LOCALE)
    assert error.value.field == field
    assert error.value.message.endswith(".") and str(error.value) == error.value.message
    session.commit()
    assert [as_trade(row) for row in trades_of(session)] == before
    return error.value


# --- what is stored ----------------------------------------------------------------------


def test_a_trade_is_stored_as_typed_and_a_split_never_rewrites_it(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    assert session.get(User, LOCAL_USER_ID) is not None
    stored = money_data.trade(session, p, share, "buy", DAY, 20, 200, note="the first")
    session.commit()
    money_data.stored_split(session, share, date(2024, 6, 3), 1, 2)
    money_data.stored_split(session, share, date(2025, 6, 2), 1, 5)
    session.commit()
    session.expire_all()

    (row,) = trades_of(session)
    assert row.id == stored.id and row.user_id == LOCAL_USER_ID
    assert (row.portfolio_id, row.instrument_id) == (p.id, share.id)
    assert (row.side, row.trade_date, row.note) == ("buy", DAY, "the first")
    assert (row.quantity, row.price, row.fees) == (D("20"), D("200"), D("0"))
    assert row.created_at == NOW
    assert as_trade(row) == Trade(
        id=row.id,
        side="buy",
        trade_date=DAY,
        quantity=D("20"),
        price=D("200"),
        fee_currency="USD",
        paid_currency="USD",
    )


def test_a_trade_starts_without_a_user_stored(session: Session) -> None:
    # A portfolio row put there by hand, as a restored backup might hold it.
    share = money_data.instrument(session)
    session.add(User(id=LOCAL_USER_ID, name="local"))
    session.flush()
    p = Portfolio(user_id=LOCAL_USER_ID, name="Broker A", created_at=NOW)
    session.add(p)
    session.flush()
    assert money_data.trade(session, p, share, "buy", DAY, 1, 1).user_id == LOCAL_USER_ID


def test_currencies_left_out_are_the_quote_currency(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    row = money_data.trade(session, p, share, "buy", DAY, 10, 20, fees=D("1.5"))
    assert (row.fee_currency, row.paid_currency) == ("USD", "USD")
    assert (row.paid_total, row.fx_rate) == (None, None)


def test_what_was_paid_in_another_currency_is_kept_as_given(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    by_total = money_data.trade(
        session,
        p,
        share,
        "buy",
        DAY,
        10,
        100,
        fees=D("5"),
        fee_currency="GBP",
        paid_currency="GBP",
        paid_total=D("805"),
    )
    by_rate = money_data.trade(
        session, p, share, "sell", DAY, 4, 110, paid_currency="GBP", fx_rate=D("0.79")
    )
    session.commit()
    session.expire_all()
    assert (by_total.fee_currency, by_total.paid_currency) == ("GBP", "GBP")
    assert (by_total.paid_total, by_total.fx_rate) == (D("805"), None)
    # Fees left without a currency are in the quote currency, not the paid one.
    assert (by_rate.fee_currency, by_rate.paid_currency) == ("USD", "GBP")
    assert (by_rate.paid_total, by_rate.fx_rate) == (None, D("0.79"))
    assert gains.real_rate(as_trade(by_total)) == D("0.8")


def test_eighteen_places_are_accepted_and_read_back_exactly(
    session_factory: sessionmaker[Session],
) -> None:
    quantity, price = D("0.000000000000000001"), D("123456.123456789012345678")
    with session_factory() as session:
        coin = money_data.instrument(session, kind="crypto", ticker="ZZZ-USD")
        p = money_data.portfolio(session)
        money_data.trade(session, p, coin, "buy", DAY, quantity, price, fees=quantity)
        session.commit()
    with session_factory() as session:
        (row,) = trades_of(session)
        assert (row.quantity, row.price, row.fees) == (quantity, price, quantity)


def test_trailing_zeros_do_not_count_as_places(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    row = money_data.trade(session, p, share, "buy", DAY, D("1.5" + "0" * 30), 20)
    assert row.quantity == D("1.5")


# --- what is refused -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"quantity": D("0")}, "quantity"),
        ({"quantity": D("-1")}, "quantity"),
        ({"quantity": D("0.0000000000000000001")}, "quantity"),  # nineteen places
        ({"quantity": D("NaN")}, "quantity"),
        ({"quantity": D("Infinity")}, "quantity"),
        ({"quantity": D("1E+18")}, "quantity"),  # nineteen digits before the point
        ({"price": D("0")}, "price"),
        ({"price": D("-1")}, "price"),
        ({"price": D("1.0000000000000000001")}, "price"),
        ({"price": D("sNaN")}, "price"),
        ({"fees": D("-1")}, "fees"),
        ({"fees": D("0.0000000000000000001")}, "fees"),
        ({"fees": D("-Infinity")}, "fees"),
        ({"side": "short"}, "side"),
        ({"paid_currency": "GBX"}, "paid_currency"),
        ({"paid_currency": "GBp"}, "paid_currency"),
        ({"paid_currency": "ZZZ"}, "paid_currency"),
        ({"paid_currency": "gbp"}, "paid_currency"),
        ({"fee_currency": "GBX"}, "fee_currency"),
        ({"fee_currency": "ZZZ"}, "fee_currency"),
        # Fees in a currency that is neither the quote currency nor the paid one.
        ({"fee_currency": "EUR"}, "fee_currency"),
        ({"fee_currency": "GBP"}, "fee_currency"),
        ({"paid_currency": "GBP", "fee_currency": "EUR"}, "fee_currency"),
        # Both the total and the rate: the two could disagree.
        ({"paid_currency": "GBP", "paid_total": D("800"), "fx_rate": D("0.8")}, "fx_rate"),
        # Paid in the quote currency: there is no other total and no rate.
        ({"paid_total": D("1000")}, "paid_total"),
        ({"fx_rate": D("1")}, "fx_rate"),
        ({"paid_currency": "USD", "paid_total": D("1000")}, "paid_total"),
        ({"paid_currency": "USD", "fx_rate": D("1.01")}, "fx_rate"),
        ({"paid_currency": "GBP", "paid_total": D("0")}, "paid_total"),
        ({"paid_currency": "GBP", "paid_total": D("-800")}, "paid_total"),
        ({"paid_currency": "GBP", "paid_total": D("NaN")}, "paid_total"),
        ({"paid_currency": "GBP", "paid_total": D("800.0000000000000000001")}, "paid_total"),
        ({"paid_currency": "GBP", "fx_rate": D("0")}, "fx_rate"),
        ({"paid_currency": "GBP", "fx_rate": D("-0.8")}, "fx_rate"),
        ({"paid_currency": "GBP", "fx_rate": D("Infinity")}, "fx_rate"),
        ({"paid_currency": "GBP", "fx_rate": D("0.8000000000000000001")}, "fx_rate"),
        # The total does not come to more than the fees that are in it.
        (
            {"paid_currency": "GBP", "fee_currency": "GBP", "fees": D("5"), "paid_total": D("5")},
            "paid_total",
        ),
        (
            {"paid_currency": "GBP", "fee_currency": "GBP", "fees": D("6"), "paid_total": D("5")},
            "paid_total",
        ),
        ({"trade_date": TODAY + timedelta(days=2)}, "trade_date"),
    ],
)
def test_a_buy_that_cannot_be_right_is_refused_and_nothing_is_stored(
    session: Session, p: Portfolio, share: Instrument, change: dict[str, Any], field: str
) -> None:
    good = new_trade(p, share, "buy", DAY, 10, 100)
    refused(session, replace(good, **change), field)
    # The same trade without the change is accepted: it was the change that was refused.
    add_trade(session, good, now=NOW, locale=LOCALE)


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"quantity": D("0")}, "quantity"),
        ({"price": D("-0.01")}, "price"),
        ({"fees": D("-1")}, "fees"),
        ({"fee_currency": "EUR"}, "fee_currency"),
        ({"paid_currency": "GBP", "paid_total": D("800"), "fx_rate": D("0.8")}, "fx_rate"),
        ({"paid_total": D("1000")}, "paid_total"),
        ({"fx_rate": D("0.8")}, "fx_rate"),
        ({"paid_currency": "GBP", "paid_total": D("0")}, "paid_total"),
        ({"paid_currency": "GBP", "fx_rate": D("0")}, "fx_rate"),
        ({"trade_date": TODAY + timedelta(days=2)}, "trade_date"),
    ],
)
def test_a_sell_that_cannot_be_right_is_refused_and_nothing_is_stored(
    session: Session, p: Portfolio, share: Instrument, change: dict[str, Any], field: str
) -> None:
    money_data.trade(session, p, share, "buy", DAY, 10, 100)
    good = new_trade(p, share, "sell", DAY + timedelta(days=30), 5, 120)
    refused(session, replace(good, **change), field)
    add_trade(session, good, now=NOW, locale=LOCALE)


def test_a_sell_may_be_for_nothing_and_for_less_than_its_fees(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    money_data.trade(session, p, share, "buy", DAY, 10, 100)
    worthless = money_data.trade(session, p, share, "sell", DAY, 5, 0)
    # What came in after the fees can be less than the fees were.
    small = money_data.trade(
        session,
        p,
        share,
        "sell",
        DAY,
        5,
        D("0.5"),
        fees=D("3"),
        fee_currency="GBP",
        paid_currency="GBP",
        paid_total=D("1"),
    )
    assert worthless.price == 0 and small.paid_total == D("1")


def test_a_trade_may_be_dated_today_wherever_it_is_latest(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    # Noon UTC is already tomorrow where the clocks run 14 hours ahead.
    row = money_data.trade(session, p, share, "buy", TODAY + timedelta(days=1), 1, 1)
    assert row.trade_date == TODAY + timedelta(days=1)
    early = NOW.replace(hour=9, minute=59)
    refusal = pytest.raises(TradeError)
    with refusal as error:
        add_trade(
            session,
            new_trade(p, share, "buy", TODAY + timedelta(days=1), 1, 1),
            now=early,
            locale=LOCALE,
        )
    assert error.value.field == "trade_date"
    add_trade(session, new_trade(p, share, "buy", TODAY, 1, 1), now=early, locale=LOCALE)


def test_a_received_may_be_worth_nothing_and_takes_no_total(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    free = money_data.trade(session, p, share, "received", DAY, 3, 0)
    assert (free.side, free.price, free.paid_currency) == ("received", D("0"), "USD")
    priced = money_data.trade(session, p, share, "received", DAY, 3, D("12.5"), fees=D("1"))
    assert (priced.price, priced.fees, priced.fee_currency) == (D("12.5"), D("1"), "USD")

    good = new_trade(p, share, "received", DAY, 3, 0)
    refused(session, replace(good, price=D("-1")), "price")
    refused(session, replace(good, quantity=D("0")), "quantity")
    refused(session, replace(good, paid_currency="GBP"), "paid_currency")
    refused(session, replace(good, paid_total=D("10")), "paid_total")
    refused(session, replace(good, fx_rate=D("0.8")), "fx_rate")
    refused(session, replace(good, paid_currency="GBP", paid_total=D("10")), "paid_currency")
    refused(session, replace(good, fee_currency="GBP", fees=D("1")), "fee_currency")
    # What was received can be sold like what was bought.
    money_data.trade(session, p, share, "sell", DAY, 6, 10)


@pytest.mark.parametrize("kind", ["index", "fx"])
def test_an_index_cannot_be_held(session: Session, p: Portfolio, kind: InstrumentKind) -> None:
    watched = money_data.instrument(session, kind=kind, ticker="ZZZI")
    error = refused(session, new_trade(p, watched, "buy", DAY, 1, 100), "instrument_id")
    assert "watched" in error.message


def test_what_can_be_held(session: Session, p: Portfolio) -> None:
    assert frozenset({"share", "etf", "fund", "crypto"}) == HOLDABLE
    for kind in sorted(HOLDABLE):
        held = money_data.instrument(session, kind=kind, ticker=f"ZZZ{kind.upper()}")  # type: ignore[arg-type]
        money_data.trade(session, p, held, "buy", DAY, 1, 100)


def test_a_trade_needs_a_stored_portfolio_and_instrument(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    good = new_trade(p, share, "buy", DAY, 1, 100)
    refused(session, replace(good, portfolio_id=99), "portfolio_id")
    refused(session, replace(good, instrument_id=99), "instrument_id")


def test_the_longest_whole_number_is_accepted(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    most = D("9" * MAX_WHOLE_DIGITS + "." + "9" * MAX_PLACES)
    row = money_data.trade(session, p, share, "buy", DAY, most, most)
    session.commit()
    session.expire_all()
    assert (row.quantity, row.price) == (most, most)


# --- a sell has to be covered ------------------------------------------------------------


def test_a_sell_larger_than_the_holding_is_refused_and_nothing_is_stored(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    money_data.trade(session, p, share, "buy", DAY, 10, 20)
    error = refused(session, new_trade(p, share, "sell", DAY, 11, 25), "quantity")
    assert error.field == "quantity" and "10" in error.message
    assert len(trades_of(session)) == 1
    # All of it can be sold, by either way of working out cost.
    money_data.trade(session, p, share, "sell", DAY, 10, 25)


def test_a_sell_with_nothing_held_is_refused(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    error = refused(session, new_trade(p, share, "sell", DAY, 1, 25), "quantity")
    assert "0" in error.message


def test_a_sell_is_refused_alike_under_average_cost(session: Session, share: Instrument) -> None:
    averaged = money_data.portfolio(session, "Broker B", "average")
    money_data.trade(session, averaged, share, "buy", DAY, 10, 20)
    money_data.trade(session, averaged, share, "sell", DAY, 4, 25)
    error = refused(session, new_trade(averaged, share, "sell", DAY, 7, 25), "quantity")
    assert "6" in error.message
    money_data.trade(session, averaged, share, "sell", DAY, 6, 25)


def test_a_sell_is_measured_in_the_shares_of_its_own_day(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    money_data.trade(session, p, share, "buy", date(2024, 1, 10), 10, 20)
    money_data.stored_split(session, share, date(2024, 6, 3), 1, 2)
    # Before the split there were ten, and the refusal counts them as they were then.
    error = refused(session, new_trade(p, share, "sell", date(2024, 5, 1), 11, 25), "quantity")
    assert "10" in error.message and "20" not in error.message
    # After it there are twenty.
    error = refused(session, new_trade(p, share, "sell", date(2024, 7, 1), 21, 25), "quantity")
    assert "20" in error.message
    money_data.trade(session, p, share, "sell", date(2024, 7, 1), 20, 25)


def test_a_split_that_is_ignored_does_not_count_and_a_manual_one_does(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    money_data.trade(session, p, share, "buy", date(2024, 1, 10), 10, 20)
    money_data.stored_split(session, share, date(2024, 6, 3), 1, 2, status="ignored")
    money_data.stored_split(session, share, date(2024, 8, 5), 1, 3, status="manual")
    assert [
        (s.ex_date, s.ratio_from, s.ratio_to) for s in applying_splits(session, share.id, TODAY)
    ] == [(date(2024, 8, 5), 1, 3)]
    refused(session, new_trade(p, share, "sell", date(2024, 7, 1), 11, 25), "quantity")
    money_data.trade(session, p, share, "sell", date(2024, 9, 2), 30, 25)


def test_what_is_held_after_a_reverse_split_is_said_without_a_long_tail(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    money_data.trade(session, p, share, "buy", date(2024, 1, 10), 10, 20)
    money_data.stored_split(session, share, date(2024, 6, 3), 3, 1)
    error = refused(session, new_trade(p, share, "sell", date(2024, 7, 1), 4, 25), "quantity")
    # Ten thirds, to the eighteen places a quantity can have and no further.
    assert " 3." + "3" * 18 + " " in error.message


def test_a_refused_sell_gives_the_holding_in_the_locale(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    money_data.trade(session, p, share, "buy", DAY, "1234.5", 20)
    sell = new_trade(p, share, "sell", DAY + timedelta(days=1), 2000, 25)
    with pytest.raises(TradeError) as in_german:
        add_trade(session, sell, now=NOW, locale="de_DE")
    assert "holds 1.234,5 of them" in in_german.value.message
    with pytest.raises(TradeError) as in_english:
        add_trade(session, sell, now=NOW, locale="en_GB")
    assert "holds 1,234.5 of them" in in_english.value.message

    # The same for a trade another one would leave short, by an edit or a deletion.
    kept = money_data.trade(session, p, share, "sell", DAY + timedelta(days=1), 1200, 25)
    buy = trades_of(session)[0]
    with pytest.raises(TradeError) as edited:
        edit_trade(
            session, buy.id, new_trade(p, share, "buy", DAY, "1100.25", 20), now=NOW, locale="de_DE"
        )
    assert f"trade {kept.id}," in edited.value.message
    assert "would hold 1.100,25 of them" in edited.value.message
    with pytest.raises(TradeError) as deleted:
        delete_trade(session, buy.id, locale="de_DE")
    assert "would hold 0 of them" in deleted.value.message


def test_a_back_dated_sell_before_the_buy_is_refused(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    money_data.trade(session, p, share, "buy", DAY, 10, 20)
    error = refused(
        session, new_trade(p, share, "sell", DAY - timedelta(days=1), 5, 25), "quantity"
    )
    assert "0" in error.message


def test_a_back_dated_sell_that_a_later_sell_cannot_spare_is_refused(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    money_data.trade(session, p, share, "buy", DAY, 10, 20)
    later = money_data.trade(session, p, share, "sell", DAY + timedelta(days=30), 8, 25)
    # Covered on its own day, but the later sell would then be short.
    error = refused(
        session, new_trade(p, share, "sell", DAY + timedelta(days=10), 5, 25), "quantity"
    )
    assert str(later.id) in error.message and "5" in error.message
    money_data.trade(session, p, share, "sell", DAY + timedelta(days=10), 2, 25)


def test_shares_bought_the_same_day_cover_a_sell(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    money_data.trade(session, p, share, "buy", DAY, 10, 20)
    money_data.trade(session, p, share, "sell", DAY, 10, 25)
    # Stored after the sell, dated the same day: the buys of a day come first.
    refused(session, new_trade(p, share, "sell", DAY, 5, 25), "quantity")
    money_data.trade(session, p, share, "buy", DAY, 5, 20)
    money_data.trade(session, p, share, "sell", DAY, 5, 25)


def test_deleting_a_buy_that_a_sell_needs_is_refused(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    first = money_data.trade(session, p, share, "buy", DAY, 10, 20)
    spare = money_data.trade(session, p, share, "buy", DAY, 5, 20)
    sell = money_data.trade(session, p, share, "sell", DAY + timedelta(days=1), 8, 25)
    session.commit()
    with pytest.raises(TradeError) as error:
        delete_trade(session, first.id, locale=LOCALE)
    assert error.value.field == "quantity" and str(sell.id) in error.value.message
    session.commit()
    assert len(trades_of(session)) == 3
    # The other buy is not needed, and with the sell gone neither is the first.
    delete_trade(session, spare.id, locale=LOCALE)
    with pytest.raises(TradeError):
        delete_trade(session, first.id, locale=LOCALE)
    delete_trade(session, sell.id, locale=LOCALE)
    delete_trade(session, first.id, locale=LOCALE)
    session.commit()
    assert trades_of(session) == []


def test_shrinking_a_buy_below_what_was_sold_is_refused(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    buy = money_data.trade(session, p, share, "buy", DAY, 10, 20)
    sell = money_data.trade(session, p, share, "sell", DAY + timedelta(days=1), 8, 25)
    session.commit()
    smaller = new_trade(p, share, "buy", DAY, 7, 20)
    with pytest.raises(TradeError) as error:
        edit_trade(session, buy.id, smaller, now=NOW, locale=LOCALE)
    assert error.value.field == "quantity" and "7" in error.value.message
    session.commit()
    session.expire_all()
    assert [row.quantity for row in trades_of(session)] == [D("10"), D("8")]
    # Nor can it be moved to after the sell, or turned into a sell itself.
    for change in (
        replace(smaller, quantity=D("10"), trade_date=DAY + timedelta(days=2)),
        replace(smaller, quantity=D("10"), side="sell"),
    ):
        with pytest.raises(TradeError) as error:
            edit_trade(session, buy.id, change, now=NOW, locale=LOCALE)
        assert error.value.field == "quantity"
    # Down to what was sold is as far as it goes.
    assert (
        edit_trade(
            session, buy.id, replace(smaller, quantity=D("8")), now=NOW, locale=LOCALE
        ).quantity
        == 8
    )
    # And a sell cannot be grown beyond what is held.
    with pytest.raises(TradeError):
        edit_trade(
            session,
            sell.id,
            new_trade(p, share, "sell", DAY + timedelta(days=1), 9, 25),
            now=NOW,
            locale=LOCALE,
        )


def test_an_edit_is_checked_like_a_new_trade(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    buy = money_data.trade(session, p, share, "buy", DAY, 10, 20)
    good = new_trade(p, share, "buy", DAY, 10, 20)
    for change, field in (
        ({"quantity": D("0")}, "quantity"),
        ({"price": D("0")}, "price"),
        ({"paid_total": D("1000")}, "paid_total"),
        ({"fee_currency": "EUR"}, "fee_currency"),
        ({"trade_date": TODAY + timedelta(days=2)}, "trade_date"),
    ):
        with pytest.raises(TradeError) as error:
            edit_trade(session, buy.id, replace(good, **change), now=NOW, locale=LOCALE)
        assert error.value.field == field
    session.commit()
    session.expire_all()
    assert as_trade(trades_of(session)[0]) == as_trade(buy)


def test_a_trade_cannot_be_moved_to_another_portfolio_or_instrument(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    buy = money_data.trade(session, p, share, "buy", DAY, 10, 20)
    other = money_data.portfolio(session, "Broker B")
    another = money_data.instrument(session, ticker="ZZZU")
    with pytest.raises(TradeError) as error:
        edit_trade(
            session, buy.id, new_trade(other, share, "buy", DAY, 10, 20), now=NOW, locale=LOCALE
        )
    assert error.value.field == "portfolio_id"
    with pytest.raises(TradeError) as error:
        edit_trade(
            session, buy.id, new_trade(p, another, "buy", DAY, 10, 20), now=NOW, locale=LOCALE
        )
    assert error.value.field == "instrument_id"
    session.commit()
    assert [(row.portfolio_id, row.instrument_id) for row in trades_of(session)] == [
        (p.id, share.id)
    ]


def test_a_trade_that_is_not_there_cannot_be_edited_or_deleted(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    with pytest.raises(TradeError):
        edit_trade(session, 99, new_trade(p, share, "buy", DAY, 10, 20), now=NOW, locale=LOCALE)
    with pytest.raises(TradeError):
        delete_trade(session, 99, locale=LOCALE)


def test_another_portfolios_shares_do_not_cover_a_sell(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    other = money_data.portfolio(session, "Broker B")
    money_data.trade(session, other, share, "buy", DAY, 10, 20)
    refused(session, new_trade(p, share, "sell", DAY, 1, 25), "quantity")
    # Nor do this portfolio's shares in something else.
    another = money_data.instrument(session, ticker="ZZZU")
    money_data.trade(session, p, another, "buy", DAY, 10, 20)
    refused(session, new_trade(p, share, "sell", DAY, 1, 25), "quantity")


def test_an_edit_sticks_and_a_delete_deletes(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session:
        p = money_data.portfolio(session)
        share = money_data.instrument(session)
        kept = money_data.trade(session, p, share, "buy", DAY, 10, 20).id
        gone = money_data.trade(session, p, share, "buy", DAY, 1, 20).id
        session.commit()
        changed = new_trade(
            p,
            share,
            "buy",
            DAY + timedelta(days=1),
            D("12.5"),
            D("19.99"),
            fees=D("2"),
            fee_currency="GBP",
            paid_currency="GBP",
            fx_rate=D("0.8"),
            note="corrected",
        )
        edit_trade(session, kept, changed, now=NOW + timedelta(days=1), locale=LOCALE)
        delete_trade(session, gone, locale=LOCALE)
        session.commit()
    with session_factory() as session:
        (row,) = trades_of(session)
        assert row.id == kept and row.created_at == NOW
        assert (row.trade_date, row.quantity, row.price) == (
            DAY + timedelta(days=1),
            D("12.5"),
            D("19.99"),
        )
        assert (row.fees, row.fee_currency, row.paid_currency) == (D("2"), "GBP", "GBP")
        assert (row.paid_total, row.fx_rate, row.note) == (None, D("0.8"), "corrected")
        assert session.get(Transaction, gone) is None


# --- reading -----------------------------------------------------------------------------


def test_trades_are_read_by_portfolio_and_instrument_oldest_first(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    other = money_data.portfolio(session, "Broker B")
    another = money_data.instrument(session, ticker="ZZZU")
    index = money_data.instrument(session, kind="index", ticker="ZZZI")
    late = money_data.trade(session, p, share, "buy", DAY + timedelta(days=5), 1, 20)
    early = money_data.trade(session, p, share, "buy", DAY, 1, 20)
    elsewhere = money_data.trade(session, other, share, "buy", DAY + timedelta(days=1), 1, 20)
    different = money_data.trade(session, p, another, "buy", DAY + timedelta(days=2), 1, 20)

    def ids(**where: int) -> list[int]:
        return [row.id for row in trades_of(session, **where)]

    assert ids() == [early.id, elsewhere.id, different.id, late.id]
    assert ids(portfolio_id=p.id) == [early.id, different.id, late.id]
    assert ids(instrument_id=share.id) == [early.id, elsewhere.id, late.id]
    assert ids(portfolio_id=p.id, instrument_id=share.id) == [early.id, late.id]
    assert ids(portfolio_id=other.id, instrument_id=another.id) == []
    assert held_instrument_ids(session) == {share.id, another.id}
    assert index.id not in held_instrument_ids(session)


def test_an_instrument_sold_out_of_is_still_one_there_are_trades_in(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    assert held_instrument_ids(session) == set()
    money_data.trade(session, p, share, "buy", DAY, 1, 20)
    money_data.trade(session, p, share, "sell", DAY, 1, 25)
    assert held_instrument_ids(session) == {share.id}


# --- many at once ------------------------------------------------------------------------


def said(refusals: list[TradeError | None]) -> list[tuple[str, str] | None]:
    return [None if one is None else (one.field, one.message) for one in refusals]


def one_at_a_time(session: Session, news: list[NewTrade]) -> list[tuple[str, str] | None]:
    """What ``add_trade`` says of each, added in the order a position is built in.

    The trades it stores are left in the session, not committed.
    """
    answers: list[tuple[str, str] | None] = [None] * len(news)
    order = sorted(range(len(news)), key=lambda i: (news[i].trade_date, news[i].side == "sell", i))
    for index in order:
        try:
            add_trade(session, news[index], now=NOW, locale=LOCALE)
        except TradeError as error:
            answers[index] = (error.field, error.message)
    return answers


def made_up_trade(
    pick: random.Random, p: Portfolio, share: Instrument, days: list[date]
) -> NewTrade:
    side = pick.choice(["buy", "buy", "sell", "sell", "received"])
    new = new_trade(
        p,
        share,
        side,  # type: ignore[arg-type]
        pick.choice(days),
        D(pick.choice(["1", "2", "5", "10", "0.5", "7.25"])),
        D(pick.choice(["3", "20.5"])),
    )
    wrong = pick.randrange(14)
    if wrong == 0:
        return replace(new, quantity=D(0))
    if wrong == 1:
        return replace(new, fee_currency="GBp", fees=D(1))
    if wrong == 2:
        return replace(new, trade_date=TODAY + timedelta(days=3))
    if wrong == 3:
        return replace(new, portfolio_id=p.id + 1000)
    return new


def test_many_at_once_are_judged_as_one_at_a_time_would_be(session: Session) -> None:
    pick = random.Random(13)
    refused = accepted = left_short = 0
    for number in range(200):
        p = money_data.portfolio(session, f"Broker {number}")
        share = money_data.instrument(session, ticker=f"ZZ{number}")
        other = money_data.instrument(session, ticker=f"ZY{number}")
        days = [DAY + timedelta(days=pick.randrange(6)) for _ in range(4)]
        if pick.randrange(3) == 0:
            money_data.stored_split(
                session, share, DAY + timedelta(days=pick.choice([1, 3, 5])), 1, 2
            )
        if pick.randrange(5) == 0:
            money_data.stored_split(
                session, share, DAY + timedelta(days=pick.choice([2, 4])), 10, 1
            )
        if pick.randrange(8) == 0:
            # Not begun yet: it multiplies every count alike.
            money_data.stored_split(session, share, TODAY + timedelta(days=30), 1, 3)
        for _ in range(pick.randrange(7)):
            with contextlib.suppress(TradeError):
                add_trade(session, made_up_trade(pick, p, share, days), now=NOW, locale=LOCALE)
        short_as_stored = pick.randrange(4) == 0
        if short_as_stored:
            # A sell that is short as it is stored, as a split set aside since leaves one.
            session.add(
                Transaction(
                    user_id=LOCAL_USER_ID,
                    portfolio_id=p.id,
                    instrument_id=share.id,
                    side="sell",
                    trade_date=pick.choice(days),
                    quantity=D(1000),
                    price=D(3),
                    fees=D(0),
                    fee_currency="USD",
                    paid_currency="USD",
                    created_at=NOW,
                )
            )
            session.flush()
        session.commit()
        news = [
            made_up_trade(pick, p, pick.choice([share, share, share, other]), days)
            for _ in range(pick.randrange(1, 14))
        ]
        if short_as_stored and pick.randrange(2) == 0:
            # A buy that covers it, after which the others are judged as ever.
            news.append(new_trade(p, share, "buy", min(days), 2000, 3))

        stored_before = [as_trade(row) for row in trades_of(session)]
        at_once = said(check_trades(session, news, now=NOW, locale=LOCALE))
        assert not session.new and not session.dirty
        assert [as_trade(row) for row in trades_of(session)] == stored_before
        assert at_once == one_at_a_time(session, news), (number, news)
        session.rollback()

        refused += sum(one is not None for one in at_once)
        accepted += sum(one is None for one in at_once)
        left_short += sum(one is not None and "would leave trade" in one[1] for one in at_once)
    # The made-up sequences reach each answer there is, many times.
    assert refused > 200 and accepted > 200 and left_short > 20


def test_a_refused_one_does_not_cover_a_later_sell(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    news = [
        # In the future, so refused: the sell after it has nothing to sell.
        new_trade(p, share, "buy", TODAY + timedelta(days=3), 10, 20),
        new_trade(p, share, "buy", DAY, 4, 20),
        new_trade(p, share, "sell", DAY + timedelta(days=1), 6, 25),
        new_trade(p, share, "sell", DAY + timedelta(days=2), 4, 25),
    ]
    first, second, third, fourth = check_trades(session, news, now=NOW, locale=LOCALE)
    assert first is not None and first.field == "trade_date"
    assert second is None and fourth is None
    assert third is not None and third.field == "quantity"
    assert third.message == (
        "That sells more than there is: this portfolio holds 4 of them on that date, "
        "counted in the shares of that day."
    )


def test_many_at_once_are_held_to_the_rules_of_one(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    good = new_trade(p, share, "buy", DAY, 4, 20)
    news = [
        replace(good, fees=D(1), fee_currency="GBp"),
        replace(good, paid_currency="usd", paid_total=D(80)),
        replace(good, quantity=D(10) ** MAX_WHOLE_DIGITS),
        replace(good, price=D(1).scaleb(-MAX_PLACES - 1)),
        replace(good, price=D("NaN")),
        replace(good, instrument_id=share.id + 1),
        good,
    ]
    refusals = check_trades(session, news, now=NOW, locale=LOCALE)
    assert [None if one is None else one.field for one in refusals] == [
        "fee_currency",
        "paid_currency",
        "quantity",
        "price",
        "price",
        "instrument_id",
        None,
    ]
    assert refusals[0] is not None and refusals[0].message == (
        "GBp is a smaller unit of GBP, 100 to one. Write the amount in GBP."
    )
    with pytest.raises(TradeError) as error:
        add_trades(session, news, now=NOW, locale=LOCALE)
    assert error.value.field == "fee_currency"


def test_add_trades_writes_all_or_none(session: Session, p: Portfolio, share: Instrument) -> None:
    news = [
        new_trade(p, share, "buy", DAY, 4, 20, note="one"),
        new_trade(p, share, "sell", DAY + timedelta(days=1), 6, 25),
        new_trade(p, share, "buy", DAY + timedelta(days=2), 4, 20, fees=D("1.5")),
    ]
    with pytest.raises(TradeError) as error:
        add_trades(session, news, now=NOW, locale=LOCALE)
    assert error.value.field == "quantity" and "holds 4 of them" in error.value.message
    assert not session.new
    session.commit()
    assert trades_of(session) == []

    rows = add_trades(session, [news[0], news[2]], now=NOW, locale=LOCALE)
    session.commit()
    assert rows == trades_of(session)
    assert [(row.note, row.fees, row.fee_currency, row.paid_currency) for row in rows] == [
        ("one", D(0), "USD", "USD"),
        ("", D("1.5"), "USD", "USD"),
    ]
    assert all(row.created_at == NOW and row.user_id == LOCAL_USER_ID for row in rows)
    assert add_trades(session, [], now=NOW, locale=LOCALE) == []


def test_many_at_once_start_without_a_user_stored(session: Session) -> None:
    share = money_data.instrument(session)
    session.add(User(id=LOCAL_USER_ID, name="local"))
    session.flush()
    p = Portfolio(user_id=LOCAL_USER_ID, name="Broker A", created_at=NOW)
    session.add(p)
    session.flush()
    (row,) = add_trades(session, [new_trade(p, share, "buy", DAY, 1, 1)], now=NOW, locale=LOCALE)
    assert row.user_id == LOCAL_USER_ID


def test_two_thousand_trades_of_one_stock_are_judged_in_one_call(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    # Ruling 131. Two thousand stored, and two thousand more judged against them.
    money_data.stored_split(session, share, date(2023, 1, 2), 1, 2)
    start = date(2020, 1, 1)
    stored = [
        new_trade(p, share, "sell" if n % 4 == 3 else "buy", start + timedelta(days=n), 3, 20)
        for n in range(2000)
    ]
    began = time.monotonic()
    add_trades(session, stored, now=NOW, locale=LOCALE)
    session.commit()
    storing = time.monotonic() - began

    news = [
        new_trade(
            p,
            share,
            "buy" if n % 4 == 0 else "sell",
            start + timedelta(days=(n * 7) % 2000),
            4 if n % 4 else 5,
            20,
        )
        for n in range(2000)
    ]
    began = time.monotonic()
    refusals = check_trades(session, news, now=NOW, locale=LOCALE)
    judging = time.monotonic() - began
    print(f"2,000 stored in {storing:.2f} s; 2,000 more judged in {judging:.2f} s")
    assert 0 < sum(one is not None for one in refusals) < 2000
    assert storing < 5 and judging < 5


def test_a_sell_listed_before_its_buy_on_the_same_day_comes_in(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    # Ruling 132.
    news = [
        new_trade(p, share, "sell", DAY, 10, 25),
        new_trade(p, share, "buy", DAY, 10, 20),
    ]
    assert check_trades(session, news, now=NOW, locale=LOCALE) == [None, None]
    sell, buy = add_trades(session, news, now=NOW, locale=LOCALE)
    session.commit()
    assert (sell.side, buy.side) == ("sell", "buy")
    assert buy.id < sell.id


def test_two_buys_of_one_day_are_stored_in_the_order_given(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    later = DAY + timedelta(days=1)
    news = [
        new_trade(p, share, "sell", later, 10, 30),
        new_trade(p, share, "buy", later, 5, 99),
        new_trade(p, share, "buy", DAY, 10, 20, note="the first"),
        new_trade(p, share, "buy", DAY, 10, 22, note="the second"),
    ]
    sell, late, first, second = add_trades(session, news, now=NOW, locale=LOCALE)
    session.commit()
    assert first.id < second.id < late.id < sell.id
    # The ids settle which lot of a day a sell takes first by FIFO: the one given first.
    position = build_position([as_trade(row) for row in trades_of(session)], [], "fifo")
    (disposal,) = position.disposals
    assert [(taken.trade.id, taken.units) for taken in disposal.matched] == [(first.id, 10)]


def test_a_sell_that_a_stored_later_sell_needs_is_refused_with_its_number(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    money_data.trade(session, p, share, "buy", DAY, 10, 20)
    later = money_data.trade(session, p, share, "sell", DAY + timedelta(days=5), 8, 25)
    session.commit()
    news = [
        new_trade(p, share, "sell", DAY + timedelta(days=1), 3, 25),
        new_trade(p, share, "buy", DAY + timedelta(days=2), 1, 25),
        new_trade(p, share, "sell", DAY + timedelta(days=3), 3, 25),
        new_trade(p, share, "sell", DAY + timedelta(days=6), 2, 25),
    ]
    first, second, third, fourth = check_trades(session, news, now=NOW, locale=LOCALE)
    assert first is not None and first.message == (
        f"That would leave trade {later.id}, a sell, with more to sell than there is: "
        "this portfolio would hold 7 of them on its date, counted in the shares of that day."
    )
    # With the buy of 1 taken, 11 less 3 leaves the 8 that the stored sell needs.
    assert second is None and third is None
    # And nothing after it.
    assert fourth is not None and "holds 0 of them" in fourth.message


# --- one pass over what is held ----------------------------------------------------------

# The smallest amount a quantity can be more by.
A_HAIR = D(1).scaleb(-MAX_PLACES)
FIRST_OF_MANY = date(2015, 1, 1)
HOW_MANY = 4000
DAY_AFTER_THE_MANY = FIRST_OF_MANY + timedelta(days=HOW_MANY)


def four_thousand(session: Session, p: Portfolio, share: Instrument) -> list[Transaction]:
    """One trade a day from 1 January 2015, every fourth a sell of 0.7, the rest buys of
    1.5: 3,000 x 1.5 less 1,000 x 0.7 leaves 3,800 held."""
    rows = add_trades(
        session,
        [
            new_trade(p, share, "sell", FIRST_OF_MANY + timedelta(days=n), "0.7", 20)
            if n % 4 == 3
            else new_trade(p, share, "buy", FIRST_OF_MANY + timedelta(days=n), "1.5", 20)
            for n in range(HOW_MANY)
        ],
        now=NOW,
        locale=LOCALE,
    )
    session.commit()
    return rows


def test_a_typed_trade_among_four_thousand_is_judged_quickly(
    session: Session, share: Instrument
) -> None:
    # Average cost is the way that was slow: the position was built for every check.
    averaged = money_data.portfolio(session, "Broker B", "average")
    rows = four_thousand(session, averaged, share)

    began = time.monotonic()
    add_trade(
        session,
        new_trade(averaged, share, "sell", DAY_AFTER_THE_MANY, 3800, 25),
        now=NOW,
        locale=LOCALE,
    )
    session.commit()
    adding = time.monotonic() - began

    began = time.monotonic()
    edit_trade(
        session,
        rows[0].id,
        new_trade(averaged, share, "buy", FIRST_OF_MANY, "1.6", 20),
        now=NOW,
        locale=LOCALE,
    )
    session.commit()
    editing = time.monotonic() - began

    began = time.monotonic()
    delete_trade(session, rows[3].id, locale=LOCALE)
    session.commit()
    deleting = time.monotonic() - began

    print(
        f"among 4,000 by average cost: added in {adding:.2f} s, "
        f"edited in {editing:.2f} s, deleted in {deleting:.2f} s"
    )
    assert adding < 2 and editing < 2 and deleting < 2
    assert len(trades_of(session)) == HOW_MANY
    assert trades_of(session)[0].quantity == D("1.6")


def test_selling_all_that_is_held_is_taken_and_a_hair_more_is_not(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    four_thousand(session, p, share)
    error = refused(
        session, new_trade(p, share, "sell", DAY_AFTER_THE_MANY, D(3800) + A_HAIR, 25), "quantity"
    )
    assert error.message == (
        "That sells more than there is: this portfolio holds 3,800 of them "
        "on that date, counted in the shares of that day."
    )
    money_data.trade(session, p, share, "sell", DAY_AFTER_THE_MANY, 3800, 25)


def test_deleting_a_buy_a_later_sell_needs_names_what_would_be_left(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    rows = four_thousand(session, p, share)
    last = money_data.trade(session, p, share, "sell", DAY_AFTER_THE_MANY, 3800, 25)
    session.commit()
    with pytest.raises(TradeError) as error:
        delete_trade(session, rows[0].id, locale=LOCALE)
    assert (error.value.field, error.value.message) == (
        "quantity",
        f"That would leave trade {last.id}, a sell, with more to sell than there is: "
        "this portfolio would hold 3,798.5 of them on its date, counted in the "
        "shares of that day.",
    )
    session.commit()
    assert len(trades_of(session)) == HOW_MANY + 1


def test_making_a_buy_smaller_than_a_later_sell_needs_is_refused(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    rows = four_thousand(session, p, share)
    last = money_data.trade(session, p, share, "sell", DAY_AFTER_THE_MANY, 3800, 25)
    session.commit()
    first = new_trade(p, share, "buy", FIRST_OF_MANY, "1.4", 20)
    with pytest.raises(TradeError) as error:
        edit_trade(session, rows[0].id, first, now=NOW, locale=LOCALE)
    assert (error.value.field, error.value.message) == (
        "quantity",
        f"That would leave trade {last.id}, a sell, with more to sell than there is: "
        "this portfolio would hold 3,799.9 of them on its date, counted in the "
        "shares of that day.",
    )
    session.commit()
    session.expire_all()
    assert trades_of(session)[0].quantity == D("1.5")
    # Larger is no trouble.
    edit_trade(session, rows[0].id, replace(first, quantity=D("1.6")), now=NOW, locale=LOCALE)
    session.commit()
    session.expire_all()
    assert trades_of(session)[0].quantity == D("1.6")


def test_what_is_held_is_counted_in_the_shares_of_the_sells_own_day(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    # Ten bought on 5 January, two for each one from 2 February, and today is 4 March.
    today = NOW.replace(month=3, day=4)
    money_data.trade(session, p, share, "buy", date(2026, 1, 5), 10, 20)
    money_data.stored_split(session, share, date(2026, 2, 2), 1, 2)
    session.commit()

    def said_of(new: NewTrade) -> str:
        with pytest.raises(TradeError) as error:
            add_trade(session, new, now=today, locale=LOCALE)
        assert error.value.field == "quantity"
        return error.value.message

    after = date(2026, 3, 2)
    before = date(2026, 1, 20)
    assert "holds 20 of them" in said_of(new_trade(p, share, "sell", after, D(20) + A_HAIR, 25))
    # Before the split there were ten, and they are counted as they were then.
    assert "holds 10 of them" in said_of(new_trade(p, share, "sell", before, 11, 25))
    sell = add_trade(session, new_trade(p, share, "sell", after, 20, 25), now=today, locale=LOCALE)
    session.commit()
    # One sold before the split is two that the later sell does not have: nine then, 18 now.
    assert said_of(new_trade(p, share, "sell", before, 1, 25)) == (
        f"That would leave trade {sell.id}, a sell, with more to sell than there is: "
        "this portfolio would hold 18 of them on its date, counted in the shares of that day."
    )
    assert len(trades_of(session)) == 2


def by_building_the_position(
    trades: list[Trade], splits: list[Split], method: CostMethod
) -> tuple[Trade, Decimal] | None:
    """The first short sell and what is held before it, as it was found before the one
    pass: by building the position, and building it again of the trades before the sell."""
    try:
        build_position(trades, splits, method)
    except Oversold as oversold:
        short = next(trade for trade in trades if trade.id == oversold.trade_id)

        def place(trade: Trade) -> tuple[date, bool, int]:
            return (trade.trade_date, trade.side == "sell", trade.id)

        earlier = [trade for trade in trades if place(trade) < place(short)]
        with maths():
            position = build_position(earlier, splits, "fifo")
            today = sum((held.units for held in position.open), Fraction(0))
            return short, from_fraction(today / split_factor(splits, short.trade_date))
    return None


def test_the_one_pass_rule_says_what_building_the_position_said() -> None:
    pick = random.Random(7)
    ratios = [(1, 2), (2, 3), (10, 1)]
    short = covered = short_across_a_split = 0
    for _ in range(300):
        days = [DAY + timedelta(days=pick.randrange(12)) for _ in range(pick.randrange(1, 9))]
        splits = [
            Split(
                ex_date=DAY + timedelta(days=pick.randrange(-2, 15)),
                ratio_from=ratio_from,
                ratio_to=ratio_to,
                source="made-up",
            )
            for ratio_from, ratio_to in pick.sample(ratios, pick.randrange(4))
        ]
        # Some histories sell little and are covered throughout; some sell much.
        sells = pick.choice([["0.1", "0.25"], ["0.5", "1", "2"], ["1", "5", "7.25"]])
        count = pick.randrange(1, 41)
        ids = pick.sample(range(1, 1000), count)
        trades = []
        for trade_id in ids:
            side = pick.choice(["buy", "buy", "sell", "sell", "received"])
            quantity = pick.choice(sells if side == "sell" else ["1", "2", "5", "10", "0.5"])
            trades.append(
                Trade(
                    id=trade_id,
                    side=side,  # type: ignore[arg-type]
                    trade_date=pick.choice(days),
                    quantity=D(quantity),
                    price=D(3),
                    fee_currency="USD",
                    paid_currency="USD",
                )
            )
        method: CostMethod = pick.choice(["fifo", "average"])
        expected = by_building_the_position(trades, splits, method)
        assert _first_short(trades, splits) == expected, (trades, splits)
        if expected is None:
            covered += 1
        else:
            short += 1
            first, _held = expected
            short_across_a_split += any(split.ex_date > first.trade_date for split in splits)
    # The made-up histories reach each answer there is, many times.
    assert short > 60 and covered > 60 and short_across_a_split > 30


def test_a_stored_split_without_a_ratio_is_still_an_error_not_a_refusal(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    buy = money_data.trade(session, p, share, "buy", DAY, 10, 20)
    split = money_data.stored_split(session, share, date(2024, 6, 3), 1, 2)
    session.commit()
    # The table refuses such a split, so it is put there with the table's rule set aside,
    # as a file edited by hand might hold it.
    session.execute(text("PRAGMA ignore_check_constraints = ON"))
    session.execute(
        text("UPDATE corporate_actions SET ratio_from = 0 WHERE id = :id"), {"id": split.id}
    )
    session.execute(text("PRAGMA ignore_check_constraints = OFF"))
    session.commit()
    session.expire_all()

    covered = new_trade(p, share, "sell", DAY, 1, 25)
    with pytest.raises(ValueError, match="has no ratio") as error:
        add_trade(session, covered, now=NOW, locale=LOCALE)
    assert not isinstance(error.value, TradeError)
    with pytest.raises(ValueError, match="has no ratio") as error:
        edit_trade(session, buy.id, new_trade(p, share, "buy", DAY, 11, 20), now=NOW, locale=LOCALE)
    assert not isinstance(error.value, TradeError)
    with pytest.raises(ValueError, match="has no ratio") as error:
        delete_trade(session, buy.id, locale=LOCALE)
    assert not isinstance(error.value, TradeError)
    session.rollback()
    assert len(trades_of(session)) == 1
    # And with no trade at all, as the position's own maths has it.
    with pytest.raises(ValueError, match="has no ratio"):
        _first_short([], [Split(ex_date=DAY, ratio_from=1, ratio_to=0, source="made-up")])


def test_many_at_once_say_of_a_stored_quantity_not_above_zero_what_one_trade_says(
    session: Session, p: Portfolio, share: Instrument
) -> None:
    # T1-M1. Nothing stores one: a file edited by hand might hold it.
    money_data.trade(session, p, share, "buy", DAY, 10, 20)
    spoilt = money_data.trade(session, p, share, "buy", DAY, 5, 20)
    session.commit()
    said = f"the quantity of trade {spoilt.id} is not above zero: "
    news = [new_trade(p, share, "sell", DAY, 1, 25), new_trade(p, share, "buy", DAY, 1, 25)]

    def one_typed() -> None:
        add_trade(session, news[0], now=NOW, locale=LOCALE)

    def many_checked() -> None:
        check_trades(session, news, now=NOW, locale=LOCALE)

    def many_added() -> None:
        add_trades(session, news, now=NOW, locale=LOCALE)

    for stored in ("0", "-3"):
        session.execute(
            text("UPDATE transactions SET quantity = :stored WHERE id = :id"),
            {"stored": stored, "id": spoilt.id},
        )
        session.commit()
        session.expire_all()
        errors = []
        for attempt in (one_typed, many_checked, many_added):
            with pytest.raises(ValueError, match=re.escape(said + stored)) as error:
                attempt()
            assert not isinstance(error.value, TradeError)
            errors.append(str(error.value))
            session.rollback()
        # The same error, in the same words, however the trade came.
        assert len(set(errors)) == 1
        assert len(trades_of(session)) == 2


def test_a_stored_quantity_that_is_not_above_zero_is_still_an_error_not_a_refusal() -> None:
    # Nothing stores one: a file edited by hand might hold it. The position's own maths
    # says the same of it, in the same words.
    trades = [
        Trade(
            id=number,
            side="buy",
            trade_date=DAY,
            quantity=D(quantity),
            price=D(3),
            fee_currency="USD",
            paid_currency="USD",
        )
        for number, quantity in ((1, "10"), (2, "0"))
    ]
    with pytest.raises(ValueError, match="the quantity of trade 2 is not above zero: 0") as error:
        _first_short(trades, [])
    assert not isinstance(error.value, TradeError)
    with pytest.raises(ValueError, match="the quantity of trade 2 is not above zero: 0"):
        build_position(trades, [], "fifo")
