"""Trades: stored as traded, and refused when they cannot be right.

Every symbol, price, split and name is made up.
"""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import money_data
import pytest
from money_data import LOCALE, NOW, TODAY, new_trade
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Instrument, Portfolio, Transaction, User
from stocker.db.session import LOCAL_USER_ID
from stocker.domain import gains
from stocker.domain.exact import MAX_PLACES
from stocker.domain.lots import Trade
from stocker.domain.types import InstrumentKind
from stocker.services.corporate_actions import applying_splits
from stocker.services.trades import (
    HOLDABLE,
    MAX_WHOLE_DIGITS,
    TradeError,
    add_trade,
    as_trade,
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
