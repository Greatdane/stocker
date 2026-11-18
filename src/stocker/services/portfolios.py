"""Portfolios: made, renamed, their way of working out cost changed, and deleted.

A portfolio is a name, a way of working out the cost of what was sold, and the trades
and dividend entries that belong to it. No holding and no gain is stored: changing the
way cost is worked out changes one column and nothing else.

Each function takes a session and reads or writes on the calling thread; the caller
commits. What cannot be done is refused with ``PortfolioError``, before anything is
written.
"""

from datetime import datetime
from decimal import Decimal
from typing import get_args

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from stocker.db.models import DividendEntry, Portfolio, Transaction
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.domain.lots import CostMethod
from stocker.i18n import _, format_number

MAX_NAME_LENGTH = 80


class PortfolioError(ValueError):
    """What was asked of a portfolio cannot be done. ``message`` is a sentence for the user."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def method_name(cost_method: CostMethod) -> str:
    """What a way of working out cost is called wherever a user reads it."""
    return _("Average cost") if cost_method == "average" else _("First in, first out")


def list_portfolios(session: Session) -> list[Portfolio]:
    """Every portfolio, by its place in the order and then by name."""
    rows = session.scalars(select(Portfolio).where(Portfolio.user_id == LOCAL_USER_ID))
    return sorted(rows, key=lambda row: (row.sort_order, row.name.casefold(), row.name))


def find_portfolio(session: Session, name: str) -> Portfolio | None:
    """The portfolio called ``name`` as it was typed, whatever its capitals."""
    wanted = name.strip().casefold()
    for row in list_portfolios(session):
        if row.name.casefold() == wanted:
            return row
    return None


def create_portfolio(
    session: Session,
    name: str,
    cost_method: CostMethod = "fifo",
    note: str = "",
    *,
    now: datetime,
) -> Portfolio:
    """Store a new portfolio. The spaces around its name are not kept.

    Raises ``PortfolioError`` for a name that is empty, longer than
    ``MAX_NAME_LENGTH`` or already used, whatever its capitals, and for a way of
    working out cost that is neither of the two.
    """
    ensure_local_user(session)
    name = _free_name(session, name, None)
    cost_method = known_method(cost_method)
    portfolio = Portfolio(
        user_id=LOCAL_USER_ID, name=name, cost_method=cost_method, note=note, created_at=now
    )
    session.add(portfolio)
    session.flush()
    return portfolio


def rename_portfolio(session: Session, portfolio_id: int, name: str) -> Portfolio:
    """Give the portfolio another name. Refused as ``create_portfolio`` refuses a name."""
    portfolio = _stored(session, portfolio_id)
    portfolio.name = _free_name(session, name, portfolio_id)
    session.flush()
    return portfolio


def set_cost_method(session: Session, portfolio_id: int, cost_method: CostMethod) -> Portfolio:
    """Change how the portfolio works out the cost of what was sold.

    One column changes. No figure is stored, so nothing else does: the gains shown
    for what was sold are worked out again, the new way, the next time they are read.
    """
    portfolio = _stored(session, portfolio_id)
    cost_method = known_method(cost_method)
    portfolio.cost_method = cost_method
    session.flush()
    return portfolio


def delete_portfolio(
    session: Session, portfolio_id: int, *, locale: str, with_trades: bool = False
) -> None:
    """Delete the portfolio, and with ``with_trades`` everything in it.

    Raises ``PortfolioError``, having deleted nothing, when it has trades or dividend
    entries and ``with_trades`` is false. Nothing else stands in the way: the database
    deletes a portfolio's trades and dividend entries with it. The counts in the
    refusal are written for ``locale``.
    """
    portfolio = _stored(session, portfolio_id)
    trades = _count(session, Transaction, portfolio_id)
    dividends = _count(session, DividendEntry, portfolio_id)
    if (trades or dividends) and not with_trades:
        raise PortfolioError(
            _(
                "{name} is not deleted. Trades in it: {trades}. Dividend entries in it: "
                "{dividends}. They would be deleted with it."
            ).format(
                name=portfolio.name,
                trades=format_number(Decimal(trades), locale, 0),
                dividends=format_number(Decimal(dividends), locale, 0),
            )
        )
    # Said in so many words, so that the session knows these rows are gone as well.
    session.execute(delete(Transaction).where(Transaction.portfolio_id == portfolio_id))
    session.execute(delete(DividendEntry).where(DividendEntry.portfolio_id == portfolio_id))
    session.delete(portfolio)
    session.flush()


def _count(session: Session, model: type[Transaction] | type[DividendEntry], of: int) -> int:
    return (
        session.scalar(select(func.count()).select_from(model).where(model.portfolio_id == of)) or 0
    )


def _stored(session: Session, portfolio_id: int) -> Portfolio:
    portfolio = session.get(Portfolio, portfolio_id)
    if portfolio is None:
        raise PortfolioError(_("That portfolio is no longer there."))
    return portfolio


def known_method(cost_method: str) -> CostMethod:
    """``cost_method`` as one of the two ways of working out cost.

    Raises ``PortfolioError`` for anything else, as whatever was typed may be.
    """
    for known in get_args(CostMethod):
        if cost_method == known:
            method: CostMethod = known
            return method
    raise PortfolioError(
        _(
            "{method} is not a way of working out cost: it is fifo, for first in, "
            "first out, or average, for average cost."
        ).format(method=cost_method)
    )


def _free_name(session: Session, name: str, own_id: int | None) -> str:
    """``name`` without the spaces around it, if the portfolio ``own_id`` may have it."""
    name = name.strip()
    if not name:
        raise PortfolioError(_("A portfolio needs a name."))
    if len(name) > MAX_NAME_LENGTH:
        raise PortfolioError(
            _("A portfolio's name can be {most} characters long at most.").format(
                most=MAX_NAME_LENGTH
            )
        )
    holder = find_portfolio(session, name)
    if holder is not None and holder.id != own_id:
        raise PortfolioError(
            _("There is already a portfolio called {name}.").format(name=holder.name)
        )
    return name
