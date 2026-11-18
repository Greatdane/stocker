"""The commands that keep the portfolios and their trades: ``portfolio`` and ``trade``.

Each ``run_<command>`` takes the data layer, the parsed arguments and where to print,
and returns the exit code. A command that changes something commits it before it
prints, and prints one line saying what is now so. What is refused goes to standard
error as one sentence, and nothing is changed.

A trade is shown as it was traded. When a split has come since, what the trade is in
today's shares follows it, and says that it is after splits: a figure a split made is
never shown as if it had been typed.

``trade add`` stores the instrument it names if it is not stored yet, as the alert
page does. Nothing else here asks a provider anything.
"""

import argparse
import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from fractions import Fraction
from typing import TextIO

from sqlalchemy import text
from sqlalchemy.orm import Session

from stocker.cli_data import FAILED, OK, fail, problem
from stocker.datalayer import DataLayer
from stocker.db.models import Instrument, Portfolio, Transaction
from stocker.domain.errors import ProviderError, SymbolNotSupported
from stocker.domain.exact import MAX_PLACES, exact, from_fraction, maths
from stocker.domain.gains import real_rate
from stocker.domain.lots import Side, split_factor
from stocker.domain.types import Split, SymbolInfo
from stocker.i18n import _, format_date, format_money_in_full, format_number
from stocker.providers.router import InstrumentRef
from stocker.services.corporate_actions import applying_splits
from stocker.services.instruments import (
    CanonicalTaken,
    ensure_instrument,
    find_instrument,
    ref_for_canonical,
)
from stocker.services.portfolios import (
    PortfolioError,
    create_portfolio,
    delete_portfolio,
    find_portfolio,
    list_portfolios,
    method_name,
    rename_portfolio,
    set_cost_method,
)
from stocker.services.trades import (
    NewTrade,
    TradeError,
    add_trade,
    as_trade,
    delete_trade,
    trades_of,
)

_COLUMNS = "  "
_SMALLEST_PLACE = Decimal(1).scaleb(-MAX_PLACES)


@contextmanager
def _writing(data: DataLayer) -> Iterator[Session]:
    """A session that holds the write lock from the start, and commits at the end.

    So what a command checked is still so when it writes: two commands at once cannot
    both sell the same shares. Nothing is committed if the block raises.
    """
    with data.session_factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        yield session
        session.commit()


def _portfolio(session: Session, name: str) -> Portfolio:
    found = find_portfolio(session, name)
    if found is None:
        raise PortfolioError(
            _(
                "There is no portfolio called {name}. `stocker portfolio list` shows "
                "the ones there are."
            ).format(name=name)
        )
    return found


def _whole(count: int, data: DataLayer) -> str:
    return format_number(Decimal(count), data.settings.locale, 0)


# --- the instrument a command names ------------------------------------------------------


async def stored_instrument(data: DataLayer, canonical: str) -> Instrument | None:
    """The stored instrument written ``canonical`` (``XLON:VOD``), stored now if it is not yet.

    One that is not stored is described by the first provider in use that has a
    symbol for it and knows it, and stored as described. None, after saying why on
    standard error, when it cannot be: the text names no instrument, or no provider
    could describe it. The instrument returned belongs to no session.
    """
    try:
        ref, stored = await asyncio.to_thread(_look_up, data, canonical)
    except LookupError as error:
        # Its message is written for the user.
        fail(str(error))
        return None
    if stored is not None:
        return stored
    # Nobody in use has a symbol for it: nobody knows it.
    refusal: ProviderError = SymbolNotSupported(canonical)
    described: tuple[SymbolInfo, str] | None = None
    in_use = data.router.usable("describe", mic=ref.mic, kind=ref.kind)
    for position, provider_id in enumerate(p for p in in_use if p in ref.symbols):
        try:
            info = await data.router.describe(ref.symbols[provider_id], provider_id)
        except ProviderError as error:
            if position == 0:
                refusal = error
            continue
        described = (info, info.source or provider_id)
        break
    if described is None:
        fail(problem(canonical, refusal))
        return None
    try:
        return await asyncio.to_thread(_store, data, *described)
    except CanonicalTaken:
        fail(
            _(
                "{id} cannot be stored: another stored instrument already has that "
                "name, in another currency."
            ).format(id=canonical)
        )
        return None


def _look_up(data: DataLayer, canonical: str) -> tuple[InstrumentRef, Instrument | None]:
    with data.session_factory() as session:
        ref = ref_for_canonical(session, canonical, data.registry, data.exchanges)
        stored = session.get(Instrument, ref.instrument_id) if ref.instrument_id > 0 else None
        return ref, stored


def _store(data: DataLayer, info: SymbolInfo, provider_id: str) -> Instrument:
    with data.session_factory() as session:
        # The write lock first, so two commands cannot both store the instrument.
        session.execute(text("BEGIN IMMEDIATE"))
        instrument = ensure_instrument(session, info, provider_id, data.exchanges, data.clock.now())
        session.commit()
        session.refresh(instrument)
        session.expunge(instrument)
        return instrument


# --- portfolio ---------------------------------------------------------------------------


async def run_portfolio(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    action = {
        None: _list_portfolios,
        "list": _list_portfolios,
        "add": _add_portfolio,
        "method": _change_method,
        "rename": _rename_portfolio,
        "delete": _delete_portfolio,
    }[args.action]
    try:
        lines = await asyncio.to_thread(action, data, args)
    except PortfolioError as error:
        fail(error.message)
        return FAILED
    for line in lines:
        print(line, file=out)
    return OK


def _list_portfolios(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with data.session_factory() as session:
        lines = [
            _("{name}  {method}  trades: {trades}").format(
                name=portfolio.name,
                method=method_name(portfolio.cost_method),
                trades=_whole(len(trades_of(session, portfolio.id)), data),
            )
            for portfolio in list_portfolios(session)
        ]
    return lines or [_("There are no portfolios yet. Add one with `stocker portfolio add NAME`.")]


def _add_portfolio(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        made = create_portfolio(session, args.name, args.method, now=data.clock.now())
        name, method = made.name, method_name(made.cost_method)
    return [
        _("{name} is added. It works out the cost of shares you sold by: {method}.").format(
            name=name, method=method
        )
    ]


def _change_method(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        changed = set_cost_method(session, _portfolio(session, args.name).id, args.method)
        name, method = changed.name, method_name(changed.cost_method)
    return [
        _("{name} now works out the cost of shares you sold by: {method}.").format(
            name=name, method=method
        ),
        _("Changing how cost is worked out changes the gains already shown for shares you sold."),
    ]


def _rename_portfolio(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        portfolio = _portfolio(session, args.name)
        old = portfolio.name
        new = rename_portfolio(session, portfolio.id, args.new_name).name
    return [_("{old} is now called {new}.").format(old=old, new=new)]


def _delete_portfolio(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        portfolio = _portfolio(session, args.name)
        name = portfolio.name
        trades = len(trades_of(session, portfolio.id))
        try:
            delete_portfolio(session, portfolio.id, with_trades=args.with_trades)
        except PortfolioError as error:
            raise PortfolioError(
                _("{refusal} To delete all of it, add --with-trades.").format(refusal=error.message)
            ) from None
    if not args.with_trades:
        return [_("{name} is deleted.").format(name=name)]
    return [
        _("{name} is deleted, and everything in it. Trades deleted: {trades}.").format(
            name=name, trades=_whole(trades, data)
        )
    ]


# --- trade -------------------------------------------------------------------------------


async def run_trade(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    try:
        if args.action == "add":
            # Before the instrument is looked for: a slip in the portfolio's name
            # stores nothing.
            portfolio_id = await asyncio.to_thread(_portfolio_id, data, args.portfolio)
            instrument = await stored_instrument(data, args.instrument)
            if instrument is None:
                return FAILED
            lines = await asyncio.to_thread(_add_trade, data, portfolio_id, instrument.id, args)
        elif args.action == "list":
            lines = await asyncio.to_thread(_list_trades, data, args)
        else:
            lines = await asyncio.to_thread(_delete_trade, data, args)
    except (PortfolioError, TradeError) as error:
        fail(error.message)
        return FAILED
    for line in lines:
        print(line, file=out)
    return OK


def _portfolio_id(data: DataLayer, name: str) -> int:
    with data.session_factory() as session:
        return _portfolio(session, name).id


def _add_trade(
    data: DataLayer, portfolio_id: int, instrument_id: int, args: argparse.Namespace
) -> list[str]:
    new = NewTrade(
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        side=args.side,
        trade_date=args.date,
        quantity=args.quantity,
        price=args.price,
        fees=args.fees,
        fee_currency=args.fee_currency,
        paid_currency=args.paid_currency,
        paid_total=args.paid_total,
        fx_rate=args.fx_rate,
        note=args.note,
    )
    with _writing(data) as session:
        row = add_trade(session, new, now=data.clock.now())
        line = _trade_line(data, session, row, applying_splits(session, instrument_id))
    return [_("Added: {trade}").format(trade=line)]


def _list_trades(data: DataLayer, args: argparse.Namespace) -> list[str]:
    nothing = [_("There are no trades to show.")]
    with data.session_factory() as session:
        portfolio = None if args.portfolio is None else _portfolio(session, args.portfolio)
        instrument = None
        if args.instrument is not None:
            instrument = find_instrument(session, args.instrument)
            if instrument is None:
                # Nothing was ever traded in what is not stored.
                return nothing
        rows = trades_of(
            session,
            None if portfolio is None else portfolio.id,
            None if instrument is None else instrument.id,
        )
        splits: dict[int, list[Split]] = {}
        lines = []
        for row in rows:
            if row.instrument_id not in splits:
                splits[row.instrument_id] = applying_splits(session, row.instrument_id)
            lines.append(_trade_line(data, session, row, splits[row.instrument_id]))
    return lines or nothing


def _delete_trade(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        delete_trade(session, args.id)
    return [_("Trade {id} is deleted.").format(id=_whole(args.id, data))]


def _side(side: Side) -> str:
    if side == "buy":
        return _("Buy")
    if side == "sell":
        return _("Sell")
    return _("Received")


def _trade_line(data: DataLayer, session: Session, row: Transaction, splits: list[Split]) -> str:
    """One trade as it was traded and, when a split applies to it, what it is now."""
    locale = data.settings.locale
    instrument = session.get(Instrument, row.instrument_id)
    portfolio = session.get(Portfolio, row.portfolio_id)
    # The table keeps both there as long as the trade is.
    assert instrument is not None and portfolio is not None
    quote = instrument.quote_currency
    trade = as_trade(row)
    parts = [
        _("{id}  {date}  {portfolio}  {instrument}  {side} {quantity} at {price}").format(
            id=row.id,
            date=format_date(row.trade_date, locale),
            portfolio=portfolio.name,
            instrument=instrument.canonical_id or instrument.ticker,
            side=_side(row.side),
            quantity=format_number(row.quantity, locale, MAX_PLACES),
            price=format_money_in_full(row.price, quote, locale),
        ),
        _("fees {fees}").format(fees=format_money_in_full(row.fees, row.fee_currency, locale)),
    ]
    if row.paid_total is not None:
        total = format_money_in_full(row.paid_total, row.paid_currency, locale)
        if row.side == "sell":
            parts.append(_("received {total}").format(total=total))
        else:
            parts.append(_("paid {total}").format(total=total))
    rate = real_rate(trade)
    if rate is not None:
        parts.append(
            _("your real rate: 1 {quote} = {rate} {paid}").format(
                quote=quote, rate=format_number(rate, locale), paid=row.paid_currency
            )
        )
    factor = split_factor(splits, row.trade_date)
    if factor != 1:
        with maths():
            quantity = from_fraction(Fraction(row.quantity) * factor)
            price = from_fraction(Fraction(row.price) / factor)
            # No further than a typed value goes: a third of a price has no last digit.
            quantity, price = (
                exact(value).quantize(_SMALLEST_PLACE).normalize() for value in (quantity, price)
            )
        parts.append(
            _("now {quantity} at {price} each, after splits").format(
                quantity=format_number(quantity, locale, MAX_PLACES),
                price=format_money_in_full(price, quote, locale),
            )
        )
    return _COLUMNS.join(parts)
