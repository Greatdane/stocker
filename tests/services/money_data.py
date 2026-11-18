"""What the tests of portfolios, trades and what follows from them build on.

Every symbol, price, split and name is made up.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session
from stored_data import MAIN

from stocker.db.models import CorporateAction, Instrument, InstrumentSymbol, Portfolio, Transaction
from stocker.domain.lots import CostMethod, Side
from stocker.domain.types import InstrumentKind
from stocker.services.portfolios import create_portfolio
from stocker.services.trades import NewTrade, add_trade

# Noon on Thursday 12 March 2026.
NOW = datetime(2026, 3, 12, 12, 0, tzinfo=UTC)
TODAY = NOW.date()
# The locale the refusals of the tests are worded for.
LOCALE = "en_GB"


def portfolio(session: Session, name: str = "Broker A", method: CostMethod = "fifo") -> Portfolio:
    return create_portfolio(session, name, method, now=NOW)


def instrument(
    session: Session,
    kind: InstrumentKind = "share",
    currency: str = "USD",
    ticker: str = "ZZZT",
    mic: str | None = None,
    provider: str = MAIN,
) -> Instrument:
    """A stored instrument that ``provider`` knows by its ticker."""
    stored = Instrument(
        kind=kind,
        mic=mic,
        ticker=ticker,
        canonical_id=f"{mic or provider.upper()}:{ticker}",
        name="Made-up plc",
        quote_currency=currency,
        quote_unit_scale=1,
        created_at=NOW,
    )
    session.add(stored)
    session.flush()
    session.add(InstrumentSymbol(instrument_id=stored.id, provider=provider, symbol=ticker))
    session.flush()
    return stored


def new_trade(
    portfolio: Portfolio,
    instrument: Instrument,
    side: Side,
    day: date,
    quantity: Decimal | int | str,
    price: Decimal | int | str,
    **more: Any,
) -> NewTrade:
    return NewTrade(
        portfolio_id=portfolio.id,
        instrument_id=instrument.id,
        side=side,
        trade_date=day,
        quantity=Decimal(quantity),
        price=Decimal(price),
        **more,
    )


def trade(
    session: Session,
    portfolio: Portfolio,
    instrument: Instrument,
    side: Side,
    day: date,
    quantity: Decimal | int | str,
    price: Decimal | int | str,
    **more: Any,
) -> Transaction:
    """A trade stored the way a user's is: through ``add_trade``, with every check."""
    return add_trade(
        session,
        new_trade(portfolio, instrument, side, day, quantity, price, **more),
        now=NOW,
        locale=LOCALE,
    )


def stored_split(
    session: Session,
    instrument: Instrument,
    ex_date: date,
    ratio_from: int,
    ratio_to: int,
    status: str = "applied",
) -> CorporateAction:
    """A stored split: ``ratio_to`` new shares for every ``ratio_from`` old ones."""
    split = CorporateAction(
        instrument_id=instrument.id,
        type="split",
        ex_date=ex_date,
        ratio_from=ratio_from,
        ratio_to=ratio_to,
        source=MAIN,
        status=status,
        detected_at=NOW,
    )
    session.add(split)
    session.flush()
    return split
