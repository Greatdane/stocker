"""The tables for portfolios, trades, dividend entries and watchlists.

Every symbol and value is made up.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_models import _alert, _instrument

from stocker.db.models import (
    DividendEntry,
    Instrument,
    Portfolio,
    Transaction,
    Watchlist,
    WatchlistItem,
)
from stocker.db.session import LOCAL_USER_ID, ensure_local_user

NOW = datetime(2026, 3, 2, 9, 30, tzinfo=UTC)
TRADE_DATE = date(2026, 1, 5)
EX_DATE = date(2026, 2, 20)


@pytest.fixture
def instrument(session: Session) -> Instrument:
    ensure_local_user(session)
    instrument = _instrument(session, mic=None, ticker="ZZZT", name="Made-up plc")
    session.commit()
    return instrument


def _portfolio(session: Session, **overrides: Any) -> Portfolio:
    values: dict[str, Any] = {
        "user_id": LOCAL_USER_ID,
        "name": "Made-up broker",
        "created_at": NOW,
    }
    portfolio = Portfolio(**(values | overrides))
    session.add(portfolio)
    session.flush()
    return portfolio


def _trade(portfolio: Portfolio, instrument: Instrument, **overrides: Any) -> Transaction:
    values: dict[str, Any] = {
        "user_id": LOCAL_USER_ID,
        "portfolio_id": portfolio.id,
        "instrument_id": instrument.id,
        "side": "buy",
        "trade_date": TRADE_DATE,
        "quantity": Decimal("3"),
        "price": Decimal("12.50"),
        "fee_currency": "EUR",
        "paid_currency": "EUR",
        "created_at": NOW,
    }
    return Transaction(**(values | overrides))


def _dividend(portfolio: Portfolio, instrument: Instrument, **overrides: Any) -> DividendEntry:
    values: dict[str, Any] = {
        "portfolio_id": portfolio.id,
        "instrument_id": instrument.id,
        "ex_date": EX_DATE,
        "currency": "EUR",
        "per_share": Decimal("0.10"),
        "shares_held": Decimal("3"),
        "gross_total": Decimal("0.30"),
        "received_currency": "EUR",
        "received_total": Decimal("0.30"),
        "source": "auto",
        "status": "estimated",
        "created_at": NOW,
        "updated_at": NOW,
    }
    return DividendEntry(**(values | overrides))


def _watchlist(session: Session, **overrides: Any) -> Watchlist:
    values: dict[str, Any] = {"user_id": LOCAL_USER_ID, "name": "Made-up list", "created_at": NOW}
    watchlist = Watchlist(**(values | overrides))
    session.add(watchlist)
    session.flush()
    return watchlist


def _count(session: Session, model: type[Any]) -> int:
    count = session.scalar(select(func.count()).select_from(model))
    assert count is not None
    return count


def _refused(session: Session, row: Any) -> None:
    session.add(row)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


# --- exact values ------------------------------------------------------------------------


def test_a_decimal_of_eighteen_places_round_trips(session: Session, instrument: Instrument) -> None:
    quantity = Decimal("0.000000000000000001")
    price = Decimal("123456789012.000000000000000001")
    portfolio = _portfolio(session)
    trade = _trade(portfolio, instrument, quantity=quantity, price=price, fees=Decimal("0.10"))
    session.add(trade)
    session.commit()
    trade_id = trade.id
    session.expunge_all()

    found = session.get(Transaction, trade_id)
    assert found is not None
    assert found.quantity == quantity and isinstance(found.quantity, Decimal)
    assert found.price == price and isinstance(found.price, Decimal)
    assert found.fees == Decimal("0.10")
    # Stored as text, digit for digit.
    assert session.execute(text("SELECT quantity, price FROM transactions")).one() == (
        "0.000000000000000001",
        "123456789012.000000000000000001",
    )


def test_a_trade_keeps_what_it_was_given(session: Session, instrument: Instrument) -> None:
    portfolio = _portfolio(session)
    trade = _trade(
        portfolio,
        instrument,
        side="sell",
        fee_currency="GBP",
        paid_currency="GBP",
        paid_total=Decimal("31.90"),
        note="Half of it",
    )
    session.add(trade)
    session.commit()
    session.refresh(trade)

    assert trade.side == "sell" and trade.trade_date == TRADE_DATE
    assert trade.paid_total == Decimal("31.90") and trade.fx_rate is None
    assert (trade.fee_currency, trade.paid_currency) == ("GBP", "GBP")
    assert trade.note == "Half of it" and trade.created_at == NOW


# --- defaults ----------------------------------------------------------------------------


def test_defaults(session: Session, instrument: Instrument) -> None:
    portfolio = _portfolio(session)
    trade = _trade(portfolio, instrument)
    dividend = _dividend(portfolio, instrument)
    watchlist = _watchlist(session)
    item = WatchlistItem(watchlist_id=watchlist.id, instrument_id=instrument.id, added_at=NOW)
    session.add_all([trade, dividend, item])
    session.commit()
    for row in (portfolio, trade, dividend, watchlist, item):
        session.refresh(row)

    assert (portfolio.cost_method, portfolio.note, portfolio.sort_order) == ("fifo", "", 0)
    assert trade.fees == Decimal("0") and isinstance(trade.fees, Decimal)
    assert (trade.note, trade.paid_total, trade.fx_rate) == ("", None, None)
    assert dividend.tax_withheld == Decimal("0") and isinstance(dividend.tax_withheld, Decimal)
    assert (dividend.pay_date, dividend.unit_check) == (None, None)
    assert watchlist.sort_order == 0
    assert (item.sort_order, item.note) == (0, "")


def test_defaults_also_apply_to_rows_inserted_without_the_orm(
    session: Session, instrument: Instrument
) -> None:
    values = {"user": LOCAL_USER_ID, "instrument": instrument.id, "now": "2026-03-02 09:30:00"}
    session.execute(
        text(
            "INSERT INTO portfolios (id, user_id, name, created_at)"
            " VALUES (4, :user, 'Made-up broker', :now)"
        ),
        values,
    )
    session.execute(
        text(
            "INSERT INTO transactions (user_id, portfolio_id, instrument_id, side, trade_date,"
            " quantity, price, fee_currency, paid_currency, created_at)"
            " VALUES (:user, 4, :instrument, 'buy', '2026-01-05', '3', '12.50', 'EUR', 'EUR', :now)"
        ),
        values,
    )
    session.execute(
        text(
            "INSERT INTO dividends (portfolio_id, instrument_id, ex_date, currency, per_share,"
            " shares_held, gross_total, received_currency, received_total, source, status,"
            " created_at, updated_at)"
            " VALUES (4, :instrument, '2026-02-20', 'EUR', '0.10', '3', '0.30', 'EUR', '0.30',"
            " 'manual', 'confirmed', :now, :now)"
        ),
        values,
    )
    session.execute(
        text(
            "INSERT INTO watchlists (id, user_id, name, created_at)"
            " VALUES (6, :user, 'Made-up list', :now)"
        ),
        values,
    )
    session.execute(
        text(
            "INSERT INTO watchlist_items (watchlist_id, instrument_id, added_at)"
            " VALUES (6, :instrument, :now)"
        ),
        values,
    )
    session.commit()

    portfolio = session.scalars(select(Portfolio)).one()
    trade = session.scalars(select(Transaction)).one()
    dividend = session.scalars(select(DividendEntry)).one()
    watchlist = session.scalars(select(Watchlist)).one()
    item = session.scalars(select(WatchlistItem)).one()
    assert (portfolio.cost_method, portfolio.note, portfolio.sort_order) == ("fifo", "", 0)
    assert trade.fees == Decimal("0") and trade.note == ""
    assert dividend.tax_withheld == Decimal("0")
    assert watchlist.sort_order == 0
    assert (item.sort_order, item.note) == (0, "")


def test_alert_split_adjusted_through_is_empty_until_set(
    session: Session, instrument: Instrument
) -> None:
    alert = _alert(session, instrument)
    session.commit()
    session.refresh(alert)
    assert alert.split_adjusted_through is None

    alert.split_adjusted_through = EX_DATE
    session.commit()
    session.refresh(alert)
    assert alert.split_adjusted_through == EX_DATE


# --- portfolios --------------------------------------------------------------------------


def test_cost_method_must_be_fifo_or_average(session: Session, instrument: Instrument) -> None:
    _portfolio(session, name="One", cost_method="fifo")
    _portfolio(session, name="Two", cost_method="average")
    session.commit()

    _refused(
        session, Portfolio(user_id=LOCAL_USER_ID, name="Three", cost_method="lifo", created_at=NOW)
    )
    assert _count(session, Portfolio) == 2


def test_two_portfolios_cannot_share_a_name(session: Session, instrument: Instrument) -> None:
    _portfolio(session)
    session.commit()

    _refused(session, Portfolio(user_id=LOCAL_USER_ID, name="Made-up broker", created_at=NOW))
    _portfolio(session, name="Another made-up broker")
    session.commit()
    assert _count(session, Portfolio) == 2


def test_a_portfolio_needs_a_user_that_exists(session: Session, instrument: Instrument) -> None:
    _refused(session, Portfolio(user_id=987, name="Made-up broker", created_at=NOW))


def test_deleting_a_portfolio_deletes_its_trades_and_dividends(
    session: Session, instrument: Instrument
) -> None:
    going, staying = _portfolio(session), _portfolio(session, name="Kept")
    session.add_all(
        [
            _trade(going, instrument),
            _dividend(going, instrument),
            _trade(staying, instrument),
            _dividend(staying, instrument),
        ]
    )
    session.commit()
    kept_id = staying.id

    session.delete(going)
    session.commit()

    assert [t.portfolio_id for t in session.scalars(select(Transaction))] == [kept_id]
    assert [d.portfolio_id for d in session.scalars(select(DividendEntry))] == [kept_id]
    assert _count(session, Instrument) == 1


# --- trades ------------------------------------------------------------------------------


@pytest.mark.parametrize("side", ["buy", "sell", "received"])
def test_side_can_be_buy_sell_or_received(
    session: Session, instrument: Instrument, side: str
) -> None:
    session.add(_trade(_portfolio(session), instrument, side=side))
    session.commit()
    assert session.scalars(select(Transaction.side)).one() == side


def test_side_must_be_buy_sell_or_received(session: Session, instrument: Instrument) -> None:
    portfolio = _portfolio(session)
    session.commit()

    _refused(session, _trade(portfolio, instrument, side="short"))
    assert _count(session, Transaction) == 0


def test_a_trade_cannot_carry_both_a_total_and_a_rate(
    session: Session, instrument: Instrument
) -> None:
    portfolio = _portfolio(session)
    session.add_all(
        [
            _trade(portfolio, instrument),
            _trade(portfolio, instrument, paid_currency="GBP", paid_total=Decimal("31.90")),
            _trade(portfolio, instrument, paid_currency="GBP", fx_rate=Decimal("0.85")),
        ]
    )
    session.commit()

    _refused(
        session,
        _trade(
            portfolio,
            instrument,
            paid_currency="GBP",
            paid_total=Decimal("31.90"),
            fx_rate=Decimal("0.85"),
        ),
    )
    assert _count(session, Transaction) == 3


def test_an_instrument_with_a_trade_cannot_be_deleted(
    session: Session, instrument: Instrument
) -> None:
    session.add(_trade(_portfolio(session), instrument))
    session.commit()

    session.delete(instrument)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()

    assert _count(session, Instrument) == 1 and _count(session, Transaction) == 1


def test_a_trade_needs_a_portfolio_and_an_instrument_that_exist(
    session: Session, instrument: Instrument
) -> None:
    portfolio = _portfolio(session)
    session.commit()

    _refused(session, _trade(portfolio, instrument, portfolio_id=987))
    _refused(session, _trade(portfolio, instrument, instrument_id=987))


# --- dividend entries --------------------------------------------------------------------


def test_one_dividend_entry_for_an_ex_date_in_a_portfolio(
    session: Session, instrument: Instrument
) -> None:
    portfolio, other = _portfolio(session), _portfolio(session, name="Another")
    session.add(_dividend(portfolio, instrument))
    session.commit()

    _refused(session, _dividend(portfolio, instrument, per_share=Decimal("0.20")))
    # Another day, and the same day in another portfolio, are other entries.
    session.add_all(
        [_dividend(portfolio, instrument, ex_date=date(2026, 5, 20)), _dividend(other, instrument)]
    )
    session.commit()
    assert _count(session, DividendEntry) == 3


def test_a_dividend_entry_keeps_what_it_was_given(session: Session, instrument: Instrument) -> None:
    entry = _dividend(
        _portfolio(session),
        instrument,
        pay_date=date(2026, 3, 13),
        currency="USD",
        tax_withheld=Decimal("0.045"),
        received_currency="GBP",
        received_total=Decimal("0.21"),
        source="manual",
        status="confirmed",
        unit_check="too_large",
    )
    session.add(entry)
    session.commit()
    session.refresh(entry)

    assert (entry.ex_date, entry.pay_date) == (EX_DATE, date(2026, 3, 13))
    assert (entry.currency, entry.received_currency) == ("USD", "GBP")
    assert (entry.per_share, entry.shares_held) == (Decimal("0.10"), Decimal("3"))
    assert (entry.gross_total, entry.tax_withheld) == (Decimal("0.30"), Decimal("0.045"))
    assert entry.received_total == Decimal("0.21")
    assert (entry.source, entry.status, entry.unit_check) == ("manual", "confirmed", "too_large")
    assert (entry.created_at, entry.updated_at) == (NOW, NOW)


@pytest.mark.parametrize(
    "wrong",
    [{"source": "guessed"}, {"status": "pending"}, {"unit_check": "odd"}],
)
def test_a_dividend_entry_keeps_to_its_vocabularies(
    session: Session, instrument: Instrument, wrong: dict[str, str]
) -> None:
    portfolio = _portfolio(session)
    session.commit()

    _refused(session, _dividend(portfolio, instrument, **wrong))
    assert _count(session, DividendEntry) == 0


def test_an_instrument_with_a_dividend_entry_cannot_be_deleted(
    session: Session, instrument: Instrument
) -> None:
    session.add(_dividend(_portfolio(session), instrument))
    session.commit()

    session.delete(instrument)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()

    assert _count(session, Instrument) == 1


# --- watchlists --------------------------------------------------------------------------


def test_two_watchlists_cannot_share_a_name(session: Session, instrument: Instrument) -> None:
    _watchlist(session)
    session.commit()

    _refused(session, Watchlist(user_id=LOCAL_USER_ID, name="Made-up list", created_at=NOW))
    assert _count(session, Watchlist) == 1


def test_a_stock_can_be_on_several_watchlists(session: Session, instrument: Instrument) -> None:
    first, second = _watchlist(session), _watchlist(session, name="Another")
    session.add_all(
        [
            WatchlistItem(watchlist_id=first.id, instrument_id=instrument.id, added_at=NOW),
            WatchlistItem(
                watchlist_id=second.id,
                instrument_id=instrument.id,
                sort_order=2,
                note="Watch the results",
                added_at=NOW,
            ),
        ]
    )
    session.commit()

    assert _count(session, WatchlistItem) == 2
    # But once only on each.
    _refused(
        session, WatchlistItem(watchlist_id=first.id, instrument_id=instrument.id, added_at=NOW)
    )


def test_deleting_a_watchlist_deletes_its_items_and_not_the_instrument(
    session: Session, instrument: Instrument
) -> None:
    going, staying = _watchlist(session), _watchlist(session, name="Kept")
    for watchlist in (going, staying):
        session.add(
            WatchlistItem(watchlist_id=watchlist.id, instrument_id=instrument.id, added_at=NOW)
        )
    session.commit()
    kept_id = staying.id

    session.delete(going)
    session.commit()

    assert [item.watchlist_id for item in session.scalars(select(WatchlistItem))] == [kept_id]
    assert _count(session, Instrument) == 1


def test_deleting_an_instrument_takes_it_off_every_watchlist(
    session: Session, instrument: Instrument
) -> None:
    watchlist = _watchlist(session)
    session.add(WatchlistItem(watchlist_id=watchlist.id, instrument_id=instrument.id, added_at=NOW))
    session.commit()

    session.delete(instrument)
    session.commit()

    assert _count(session, WatchlistItem) == 0 and _count(session, Watchlist) == 1
