"""Portfolios: made, renamed, their way of working out cost changed, and deleted.

Every name and value is made up.
"""

from datetime import date
from decimal import Decimal

import money_data
import pytest
from money_data import LOCALE, NOW
from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from stocker.db.models import DividendEntry, Portfolio, Transaction, User
from stocker.db.session import LOCAL_USER_ID
from stocker.services.portfolios import (
    MAX_NAME_LENGTH,
    PortfolioError,
    create_portfolio,
    delete_portfolio,
    find_portfolio,
    list_portfolios,
    method_name,
    rename_portfolio,
    set_cost_method,
)
from stocker.services.trades import trades_of

DAY = date(2026, 1, 5)


def count(session: Session, model: type) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


def dividend_entry(session: Session, portfolio: Portfolio, instrument_id: int) -> DividendEntry:
    entry = DividendEntry(
        portfolio_id=portfolio.id,
        instrument_id=instrument_id,
        ex_date=DAY,
        currency="USD",
        per_share=Decimal("0.5"),
        shares_held=Decimal("10"),
        gross_total=Decimal("5"),
        received_currency="USD",
        received_total=Decimal("5"),
        source="manual",
        status="confirmed",
        created_at=NOW,
        updated_at=NOW,
    )
    session.add(entry)
    session.flush()
    return entry


def test_a_new_portfolio_works_cost_out_first_in_first_out(session: Session) -> None:
    # No user is stored yet: the portfolio's owner is made with it.
    assert session.get(User, LOCAL_USER_ID) is None
    made = create_portfolio(session, "Broker A", now=NOW)
    session.commit()
    assert (made.name, made.cost_method, made.note) == ("Broker A", "fifo", "")
    assert made.user_id == LOCAL_USER_ID and made.created_at == NOW
    assert method_name(made.cost_method) == "First in, first out"
    assert method_name("average") == "Average cost"


def test_a_portfolio_can_be_made_to_work_cost_out_as_an_average(session: Session) -> None:
    made = create_portfolio(session, "Broker A", "average", "the long-term one", now=NOW)
    assert (made.cost_method, made.note) == ("average", "the long-term one")


def test_a_name_is_kept_without_the_spaces_around_it(session: Session) -> None:
    assert create_portfolio(session, "  Broker A ", now=NOW).name == "Broker A"


def test_two_portfolios_cannot_share_a_name_whatever_the_capitals(session: Session) -> None:
    create_portfolio(session, "Broker A", now=NOW)
    for taken in ("Broker A", "broker a", " BROKER A "):
        with pytest.raises(PortfolioError) as refused:
            create_portfolio(session, taken, now=NOW)
        assert "Broker A" in refused.value.message
    other = create_portfolio(session, "Broker B", now=NOW)
    with pytest.raises(PortfolioError):
        rename_portfolio(session, other.id, "BROKER A")
    assert [p.name for p in list_portfolios(session)] == ["Broker A", "Broker B"]


@pytest.mark.parametrize("name", ["", "   ", "x" * (MAX_NAME_LENGTH + 1)])
def test_a_name_that_is_empty_or_too_long_is_refused(session: Session, name: str) -> None:
    with pytest.raises(PortfolioError):
        create_portfolio(session, name, now=NOW)
    kept = create_portfolio(session, "x" * MAX_NAME_LENGTH, now=NOW)
    with pytest.raises(PortfolioError):
        rename_portfolio(session, kept.id, name)
    assert [p.name for p in list_portfolios(session)] == ["x" * MAX_NAME_LENGTH]


def test_a_portfolio_is_found_by_its_name_whatever_the_capitals(session: Session) -> None:
    made = create_portfolio(session, "Bröker A", now=NOW)
    for typed in ("Bröker A", "bröker a", "BRÖKER A", " Bröker A "):
        found = find_portfolio(session, typed)
        assert found is not None and found.id == made.id
    assert find_portfolio(session, "Broker") is None


def test_a_portfolio_can_be_renamed_and_keep_its_own_name_in_other_capitals(
    session: Session,
) -> None:
    made = create_portfolio(session, "Broker A", now=NOW)
    assert rename_portfolio(session, made.id, "broker a").name == "broker a"
    assert rename_portfolio(session, made.id, "Pension").name == "Pension"
    session.commit()
    assert [p.name for p in list_portfolios(session)] == ["Pension"]


def test_portfolios_are_listed_in_their_order_then_by_name(session: Session) -> None:
    create_portfolio(session, "beta", now=NOW)
    create_portfolio(session, "Alpha", now=NOW)
    create_portfolio(session, "Gamma", now=NOW).sort_order = -1
    assert [p.name for p in list_portfolios(session)] == ["Gamma", "Alpha", "beta"]


def test_changing_the_method_changes_one_column_and_no_trade(session: Session) -> None:
    p = money_data.portfolio(session)
    share = money_data.instrument(session)
    money_data.trade(session, p, share, "buy", DAY, 10, 20)
    session.commit()

    def stored(model: type) -> list[dict[str, object]]:
        session.expire_all()
        return [
            {column.name: getattr(row, column.name) for column in model.__table__.columns}  # type: ignore[attr-defined]
            for row in session.scalars(select(model))
        ]

    portfolios, trades = stored(Portfolio), stored(Transaction)
    assert set_cost_method(session, p.id, "average").cost_method == "average"
    session.commit()
    assert stored(Transaction) == trades
    assert stored(Portfolio) == [portfolios[0] | {"cost_method": "average"}]


@pytest.mark.parametrize("method", ["lifo", "FIFO", "", "Average cost"])
def test_a_method_that_is_neither_of_the_two_is_refused(session: Session, method: str) -> None:
    with pytest.raises(PortfolioError):
        create_portfolio(session, "Broker B", method, now=NOW)  # type: ignore[arg-type]
    p = money_data.portfolio(session)
    with pytest.raises(PortfolioError):
        set_cost_method(session, p.id, method)  # type: ignore[arg-type]
    assert [(p.name, p.cost_method) for p in list_portfolios(session)] == [("Broker A", "fifo")]


def test_a_portfolio_with_trades_is_not_deleted_without_being_told(session: Session) -> None:
    p = money_data.portfolio(session)
    other = money_data.portfolio(session, "Broker B")
    share = money_data.instrument(session)
    money_data.trade(session, p, share, "buy", DAY, 10, 20)
    money_data.trade(session, p, share, "sell", DAY, 4, 25)
    money_data.trade(session, other, share, "buy", DAY, 1, 20)
    dividend_entry(session, p, share.id)
    session.commit()

    with pytest.raises(PortfolioError) as refused:
        delete_portfolio(session, p.id, locale=LOCALE)
    assert "2" in refused.value.message
    session.commit()
    # Nothing went: the refusal is the only thing between a slip and the cascade.
    assert count(session, Portfolio) == 2 and count(session, Transaction) == 3
    assert count(session, DividendEntry) == 1

    delete_portfolio(session, p.id, with_trades=True, locale=LOCALE)
    session.commit()
    assert [t.portfolio_id for t in trades_of(session)] == [other.id]
    assert count(session, DividendEntry) == 0
    assert [p.name for p in list_portfolios(session)] == ["Broker B"]


def test_the_counts_in_a_refused_deletion_are_written_for_the_locale(session: Session) -> None:
    p = money_data.portfolio(session)
    share = money_data.instrument(session)
    first = money_data.trade(session, p, share, "buy", DAY, 1, 20)
    session.flush()
    session.execute(
        insert(Transaction),
        [
            {
                column.name: getattr(first, column.name)
                for column in Transaction.__table__.columns
                if column.name != "id"
            }
        ]
        * 1233,
    )
    with pytest.raises(PortfolioError) as in_german:
        delete_portfolio(session, p.id, locale="de_DE")
    assert "Trades in it: 1.234." in in_german.value.message
    with pytest.raises(PortfolioError) as in_english:
        delete_portfolio(session, p.id, locale="en_GB")
    assert "Trades in it: 1,234." in in_english.value.message


def test_a_portfolio_with_only_dividend_entries_is_not_deleted_without_being_told(
    session: Session,
) -> None:
    p = money_data.portfolio(session)
    dividend_entry(session, p, money_data.instrument(session).id)
    with pytest.raises(PortfolioError):
        delete_portfolio(session, p.id, locale=LOCALE)
    assert count(session, Portfolio) == 1 and count(session, DividendEntry) == 1


def test_an_empty_portfolio_is_deleted_for_the_asking(session: Session) -> None:
    p = money_data.portfolio(session)
    delete_portfolio(session, p.id, locale=LOCALE)
    session.commit()
    assert list_portfolios(session) == []


def test_a_portfolio_that_is_not_there_cannot_be_changed(session: Session) -> None:
    for change in (
        lambda: rename_portfolio(session, 99, "Broker A"),
        lambda: set_cost_method(session, 99, "average"),
        lambda: delete_portfolio(session, 99, locale=LOCALE),
    ):
        with pytest.raises(PortfolioError):
            change()
