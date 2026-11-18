"""The commands that keep the portfolios and their trades, and show what they come to:
``portfolio``, ``trade``, ``holdings``, ``settings`` and ``split``.

Each ``run_<command>`` takes the data layer, the parsed arguments and where to print,
and returns the exit code. A command that changes something commits it before it
prints, and prints one line saying what is now so. What is refused goes to standard
error as one sentence, and nothing is changed.

A trade is shown as it was traded. When a split has come since, what the trade is in
today's shares follows it, and says that it is after splits: a figure a split made is
never shown as if it had been typed.

``trade add`` stores the instrument it names if it is not stored yet, as the alert
page does, and fetches the splits of a share or a fund before it checks the trade: a
sell of shares that a split made is only covered once the split is stored. ``split
sync`` fetches them for the asking. ``holdings`` asks for the prices and the exchange
rates its figures need, and stores no figure. Nothing else here asks a provider anything.

``split`` works on stored instruments only, and stores none. A split that is added,
corrected, ignored or restored changes what every holding of the instrument comes to
from then on, and no trade. Ignoring or correcting one leaves alert targets it has
already scaled as they are, and the command says so.

A figure ``holdings`` works out is rounded to its currency's decimals only as it is
printed. A gain and its two parts are rounded together, so that the parts printed
add up to the total printed. A figure that could not be worked out is not printed as
zero: it is left out, and a line under the totals says which and why.
"""

import argparse
import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import TextIO

from sqlalchemy import text
from sqlalchemy.orm import Session

from stocker.cli_data import FAILED, OK, fail, print_credits, problem, source_name
from stocker.datalayer import DataLayer
from stocker.db.models import Instrument, Portfolio, Transaction
from stocker.domain.errors import ProviderError, SymbolNotSupported
from stocker.domain.exact import MAX_PLACES, exact, from_fraction, maths
from stocker.domain.gains import Gain, Realised, display_parts, real_rate
from stocker.domain.lots import Side, split_factor
from stocker.domain.types import Split, SymbolInfo
from stocker.i18n import (
    _,
    currency_places,
    format_date,
    format_money,
    format_money_in_full,
    format_number,
    format_percent,
    format_when,
)
from stocker.providers.router import InstrumentRef
from stocker.services import user_settings
from stocker.services.corporate_actions import applying_splits
from stocker.services.holdings import Holding, MissingRate, Summary, figures_missing
from stocker.services.instruments import (
    CanonicalTaken,
    ensure_instrument,
    find_instrument,
    instrument_refs,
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
from stocker.services.splits import SPLITTABLE, SplitError
from stocker.services.trades import (
    NewTrade,
    TradeError,
    add_trade,
    as_trade,
    delete_trade,
    trades_of,
)

_COLUMNS = "  "
# What the lines of one holding, and of the totals, are set in by.
_INDENT = "  "
# The zone a time is shown in when the instrument has no exchange to take one from.
_NO_EXCHANGE_ZONE = "UTC"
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
    # Said after the trade, or after its refusal, when the splits could not be fetched.
    unsynced: str | None = None
    try:
        if args.action == "add":
            # Before the instrument is looked for: a slip in the portfolio's name
            # stores nothing.
            portfolio_id = await asyncio.to_thread(_portfolio_id, data, args.portfolio)
            instrument = await stored_instrument(data, args.instrument)
            if instrument is None:
                return FAILED
            # Before the trade is checked: a sell of shares a split made is covered
            # only once the split is stored.
            if instrument.kind in SPLITTABLE and not await _splits_synced(data, instrument.id):
                unsynced = _(
                    "The splits and dividends of {id} could not be fetched just now. "
                    "They will be at the next sync."
                ).format(id=args.instrument)
            lines = await asyncio.to_thread(_add_trade, data, portfolio_id, instrument.id, args)
        elif args.action == "list":
            lines = await asyncio.to_thread(_list_trades, data, args)
        else:
            lines = await asyncio.to_thread(_delete_trade, data, args)
    except (PortfolioError, TradeError) as error:
        fail(error.message)
        if unsynced is not None:
            # A sell may be refused only for want of a split that could not be fetched.
            fail(unsynced)
        return FAILED
    for line in lines:
        print(line, file=out)
    if unsynced is not None:
        print(unsynced, file=out)
    return OK


async def _splits_synced(data: DataLayer, instrument_id: int) -> bool:
    """Fetch and apply the instrument's splits. False if they could not be fetched.

    The trade goes on either way, checked against the splits already stored.
    """
    ref = await asyncio.to_thread(_ref, data, instrument_id)
    if ref is None:
        return False
    try:
        synced = await data.splits.sync(ref)
    except ProviderError:
        return False
    return synced.result.splits_error is None


def _ref(data: DataLayer, instrument_id: int) -> InstrumentRef | None:
    with data.session_factory() as session:
        return instrument_refs(session, [instrument_id]).get(instrument_id)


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


# --- holdings ----------------------------------------------------------------------------


@dataclass(frozen=True)
class _Names:
    """What the holdings of a summary are called, and the zone each one's times are shown in."""

    # Portfolio id → its name.
    portfolios: dict[int, str]
    # Instrument id → how it is written (``XLON:VOD``), its name, and its zone.
    instruments: dict[int, tuple[str, str, str]]


async def run_holdings(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    try:
        portfolio, display = await asyncio.to_thread(_asked_for, data, args)
        summary = await data.holdings.summary(display, None if portfolio is None else portfolio[0])
    except PortfolioError as error:
        fail(error.message)
        return FAILED
    if not summary.holdings:
        print(_("There are no trades yet. Add one with `stocker trade add`."), file=out)
        return OK
    names = await asyncio.to_thread(_names, data, summary)
    priced: list[str] = []
    for holding in summary.holdings:
        lines = _holding_lines(data, holding, names, summary.display)
        print(lines[0], file=out)
        for line in lines[1:]:
            print(_INDENT + line, file=out)
        if _price_used(holding):
            assert holding.quote is not None
            priced.append(holding.quote.source)
    for line in _total_lines(data, summary, None if portfolio is None else portfolio[1]):
        print(line, file=out)
    for holding in summary.left_out:
        print(_left_out_line(data, holding, names), file=out)
    print_credits(data, priced, out)
    return OK


def _asked_for(data: DataLayer, args: argparse.Namespace) -> tuple[tuple[int, str] | None, str]:
    """The portfolio named, as its id and its name (None: all of them), and the currency."""
    with data.session_factory() as session:
        portfolio = None
        if args.portfolio is not None:
            found = _portfolio(session, args.portfolio)
            portfolio = (found.id, found.name)
        return portfolio, args.display or user_settings.display_currency(session)


def _names(data: DataLayer, summary: Summary) -> _Names:
    with data.session_factory() as session:
        portfolios = {row.id: row.name for row in list_portfolios(session)}
        instruments: dict[int, tuple[str, str, str]] = {}
        for instrument_id in {holding.instrument_id for holding in summary.holdings}:
            instrument = session.get(Instrument, instrument_id)
            if instrument is None:
                # Deleted since the summary was made: nothing of it is left to name.
                continue
            exchange = None if instrument.mic is None else data.exchanges.get(instrument.mic)
            instruments[instrument_id] = (
                instrument.canonical_id or instrument.ticker,
                instrument.name,
                _NO_EXCHANGE_ZONE if exchange is None else exchange.timezone,
            )
        return _Names(portfolios, instruments)


def _price_used(holding: Holding) -> bool:
    return holding.quote is not None and holding.quote.currency == holding.quote_currency


def _rounded(value: Decimal, currency: str) -> Decimal:
    """``value`` to the decimals ``currency`` is written with, and never a zero below nothing."""
    with maths():
        rounded = value.quantize(Decimal(1).scaleb(-currency_places(currency)))
    return abs(rounded) if rounded.is_zero() else rounded


def _money(data: DataLayer, value: Decimal, currency: str) -> str:
    """A worked-out amount, rounded to its currency's decimals."""
    return format_money(_rounded(value, currency), currency, data.settings.locale)


def _marked(figure: str, *, estimated: bool, provisional: bool) -> str:
    """``figure``, saying so when an exchange rate of the past, or one not final, went into it."""
    if estimated and provisional:
        return _("{figure} (estimated; today's rate, not final)").format(figure=figure)
    if provisional:
        return _("{figure} (today's rate, not final)").format(figure=figure)
    if estimated:
        return _("{figure} (estimated)").format(figure=figure)
    return figure


def _gain_line(data: DataLayer, gain: Gain, *, in_parts: bool) -> str:
    """The gain on what is held and, when another currency is in it, its two parts.

    The three are rounded together: the parts printed add up to the total printed.
    """
    locale = data.settings.locale
    total, (from_price, from_rates) = display_parts(
        gain.total, [gain.price, gain.fx], currency_places(gain.currency)
    )
    shown = _money(data, total, gain.currency)
    fraction = gain.percent
    if fraction is None:
        line = _("Since you bought: {total}").format(total=shown)
    else:
        with maths():
            percent = fraction * 100
        line = _("Since you bought: {total} ({percent})").format(
            total=shown, percent=format_percent(percent, locale)
        )
    if in_parts:
        line = _COLUMNS.join(
            [
                line,
                _("from the share price: {amount}").format(
                    amount=_money(data, from_price, gain.currency)
                ),
                _("from exchange rates: {amount}").format(
                    amount=_money(data, from_rates, gain.currency)
                ),
            ]
        )
    return _marked(line, estimated=gain.estimated, provisional=gain.provisional)


def _sold_line(data: DataLayer, realised: Realised) -> str:
    return _marked(
        _("From shares you sold: {gain}").format(
            gain=_money(data, realised.gain, realised.currency)
        ),
        estimated=realised.estimated,
        provisional=realised.provisional,
    )


def _value_line(data: DataLayer, holding: Holding, gain: Gain) -> str:
    locale = data.settings.locale
    value = _money(data, gain.value, gain.currency)
    rate = holding.live_rate
    if rate is None:
        return _("Value: {value}").format(value=value)
    parts = {
        "value": value,
        "base": holding.quote_currency,
        "rate": format_number(rate.rate, locale),
        "quote": gain.currency,
    }
    if rate.live:
        return _("Value: {value}, at 1 {base} = {rate} {quote}").format(**parts)
    # A daily rate standing in for a current one: it says which day it is from.
    return _("Value: {value}, at 1 {base} = {rate} {quote}, the rate of {date}").format(
        date=format_date(rate.rate_date, locale), **parts
    )


def _holding_lines(data: DataLayer, holding: Holding, names: _Names, display: str) -> list[str]:
    """One holding: the line that names it, then a line for each figure there is."""
    locale = data.settings.locale
    q = holding.quote_currency
    written, name, zone = names.instruments.get(
        holding.instrument_id, (str(holding.instrument_id), "", _NO_EXCHANGE_ZONE)
    )
    lines = [
        _("{portfolio}  {instrument}  {name}").format(
            portfolio=names.portfolios.get(holding.portfolio_id, ""), instrument=written, name=name
        )
    ]
    if "oversold" in holding.problems:
        return [*lines, _("Nothing here can be worked out: see below.")]
    with maths():
        # A count that was worked out carries thirty places: none of its zeros is shown.
        quantity = holding.quantity.quantize(_SMALLEST_PLACE).normalize()
    lines.append(_("Held: {quantity}").format(quantity=format_number(quantity, locale, MAX_PLACES)))
    if holding.quantity > 0:
        cost = holding.cost_in_quote
        if cost is None or holding.cost_price is None:
            lines.append(_("Cost: not worked out, see below."))
        else:
            with maths():
                # No further than a typed value goes: a third of a price has no last digit.
                each = holding.cost_price.quantize(_SMALLEST_PLACE).normalize()
            lines.append(
                _marked(
                    _("Cost: {cost}, {each} each, worked out by: {method}").format(
                        cost=_money(data, cost.value, q),
                        each=format_money_in_full(each, q, locale),
                        method=method_name(holding.method),
                    ),
                    estimated=cost.estimated,
                    provisional=cost.provisional,
                )
            )
        quote = holding.quote
        if quote is None:
            lines.append(_("Price: none could be had just now."))
        elif quote.currency != q:
            lines.append(
                _("Price: it came in {got} and not in {expected}, so it is not used.").format(
                    got=quote.currency, expected=q
                )
            )
        else:
            lines.append(
                _("Price: {price} at {time}, from {source}").format(
                    price=format_money(quote.price, quote.currency, locale),
                    time=format_when(quote.as_of, locale, zone),
                    source=source_name(data, quote.source),
                )
            )
        if holding.gain is not None:
            lines.append(_value_line(data, holding, holding.gain))
            lines.append(_gain_line(data, holding.gain, in_parts=q != display))
        else:
            lines.append(_("Since you bought: not worked out, see below."))
    if holding.realised is not None:
        lines.append(_sold_line(data, holding.realised))
    elif holding.sold:
        lines.append(_("From shares you sold: not worked out, see below."))
    return lines


def _total_lines(data: DataLayer, summary: Summary, portfolio: str | None) -> list[str]:
    """What the holdings come to. A total no holding has a figure for is not printed."""
    display = summary.display
    lines = []
    if any(holding.gain is not None for holding in summary.holdings):
        lines.append(_("Value: {value}").format(value=_money(data, summary.gain.value, display)))
        lines.append(_("Cost: {cost}").format(cost=_money(data, summary.gain.cost, display)))
        in_parts = any(
            holding.gain is not None and holding.quote_currency != display
            for holding in summary.holdings
        )
        lines.append(_gain_line(data, summary.gain, in_parts=in_parts))
    if any(holding.realised is not None for holding in summary.holdings):
        lines.append(_sold_line(data, summary.realised))
    if not lines:
        return []
    if portfolio is None:
        heading = _("All portfolios, in {currency}").format(currency=display)
    else:
        heading = _("{portfolio}, in {currency}").format(portfolio=portfolio, currency=display)
    return [heading, *(_INDENT + line for line in lines)]


def _missing_rate(data: DataLayer, rate: MissingRate) -> str:
    """Why a rate is not there. That no source had it is said of when it was asked, no more."""
    pair = {"base": rate.base, "quote": rate.quote}
    if rate.on is None:
        if rate.why == "none":
            return _("No source had a current rate from {base} to {quote} when asked.").format(
                **pair
            )
        return _(
            "The current rate from {base} to {quote} could not be asked for just now. "
            "Try again later."
        ).format(**pair)
    day = format_date(rate.on, data.settings.locale)
    if rate.why == "none":
        return _("No source had a rate from {base} to {quote} for {day} when asked.").format(
            day=day, **pair
        )
    return _(
        "The rate from {base} to {quote} for {day} could not be asked for just now. "
        "Try again later."
    ).format(day=day, **pair)


def _left_out_line(data: DataLayer, holding: Holding, names: _Names) -> str:
    """Which totals a holding is not in, and every reason why."""
    written = names.instruments.get(holding.instrument_id, (str(holding.instrument_id), "", ""))[0]
    where = {
        "instrument": written,
        "portfolio": names.portfolios.get(holding.portfolio_id, ""),
    }
    held, sold = figures_missing(holding)
    if held and sold:
        what = _("{instrument} in {portfolio} is left out of both totals.")
    elif sold:
        what = _("{instrument} in {portfolio} is left out of the gain from shares you sold.")
    else:
        what = _("{instrument} in {portfolio} is left out of the gain since you bought.")
    reasons = []
    quote = holding.quote
    for found in holding.problems:
        if found == "oversold":
            reasons.append(
                _(
                    "A sell of it is for more than was held at the time: check its trades "
                    "with `stocker trade list`, and whether a split of it is missing."
                )
            )
        elif found == "no_price":
            reasons.append(_("No price could be had for it just now."))
        elif found == "currency_mismatch" and quote is not None:
            reasons.append(
                _("Its price came in {got} and not in {expected}, so it is not used.").format(
                    got=quote.currency, expected=holding.quote_currency
                )
            )
    reasons.extend(_missing_rate(data, rate) for rate in holding.missing_rates)
    return " ".join([what.format(**where), *reasons])


# --- split -------------------------------------------------------------------------------


async def run_split(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    locale = data.settings.locale
    canonical: str = args.instrument
    instrument_id = await asyncio.to_thread(_stored_id, data, canonical)
    if instrument_id is None:
        fail(
            _(
                "{id} is not stored: splits are kept for instruments that have a trade or an alert."
            ).format(id=canonical)
        )
        return FAILED
    if args.action == "sync":
        return await _sync_splits(data, canonical, instrument_id, out)

    where = {"id": canonical, "date": format_date(args.date, locale)}
    left_as_they_are = _(
        "Alerts already rescaled for this split are left as they are. Check the alerts on {id}."
    ).format(id=canonical)
    try:
        if args.action in ("add", "correct"):
            ratio_from, ratio_to = args.ratio
            ratio = {"new": _whole(ratio_to, data), "old": _whole(ratio_from, data)}
            if args.action == "add":
                scaled = await data.splits.add_manual(
                    instrument_id, args.date, ratio_from, ratio_to
                )
                lines = [
                    _(
                        "{id} has a split of {new} for {old} on {date}. Its holdings "
                        "follow it from now on."
                    ).format(**where, **ratio),
                    _scaled_line(data, scaled),
                ]
            else:
                await data.splits.correct(instrument_id, args.date, ratio_from, ratio_to)
                lines = [
                    _("The split of {id} on {date} is now {new} for {old}.").format(
                        **where, **ratio
                    ),
                    left_as_they_are,
                ]
        elif args.action == "ignore":
            await data.splits.ignore(instrument_id, args.date)
            lines = [
                _(
                    "The split of {id} on {date} is ignored: its holdings are worked out "
                    "without it."
                ).format(**where),
                left_as_they_are,
            ]
        else:
            scaled = await data.splits.restore(instrument_id, args.date)
            lines = [
                _("The split of {id} on {date} applies again.").format(**where),
                _scaled_line(data, scaled),
            ]
    except SplitError as error:
        fail(error.message)
        return FAILED
    for line in lines:
        print(line, file=out)
    return OK


def _stored_id(data: DataLayer, canonical: str) -> int | None:
    with data.session_factory() as session:
        found = find_instrument(session, canonical)
        return None if found is None else found.id


def _scaled_line(data: DataLayer, count: int) -> str:
    return _("Alert targets scaled by it: {count}. Each keeps the target as it was typed.").format(
        count=_whole(count, data)
    )


async def _sync_splits(data: DataLayer, canonical: str, instrument_id: int, out: TextIO) -> int:
    ref = await asyncio.to_thread(_ref, data, instrument_id)
    if ref is None or ref.kind not in SPLITTABLE:
        fail(
            _("{id} is not a share or a fund, and only those split or pay dividends.").format(
                id=canonical
            )
        )
        return FAILED
    try:
        synced = await data.splits.sync(ref)
    except ProviderError as error:
        fail(problem(canonical, error))
        return FAILED
    result = synced.result
    print(
        _(
            "{id}  New splits: {splits}  New dividends: {dividends}  Alert targets scaled: {alerts}"
        ).format(
            id=canonical,
            splits=_whole(len(result.new_splits), data),
            dividends=_whole(result.new_dividends, data),
            alerts=_whole(synced.alerts_rescaled, data),
        ),
        file=out,
    )
    if synced.history_discarded:
        print(
            _("Its stored price history is discarded, and is fetched again when next needed."),
            file=out,
        )
    code = OK
    if result.splits_error is not None:
        fail(_("The splits could not be fetched.") + " " + problem(canonical, result.splits_error))
        code = FAILED
    if result.dividends_error is not None:
        fail(
            _("The dividends could not be fetched.")
            + " "
            + problem(canonical, result.dividends_error)
        )
        code = FAILED
    return code


# --- settings ----------------------------------------------------------------------------


async def run_settings(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    action = {
        None: _show_settings,
        "display-currency": _set_display_currency,
        "count-dividends": _set_count_dividends,
    }[args.action]
    for line in await asyncio.to_thread(action, data, args):
        print(line, file=out)
    return OK


def _show_settings(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with data.session_factory() as session:
        currency = user_settings.display_currency(session)
        counted = user_settings.count_dividends_in_gains(session)
    return [
        _("Holdings and gains are shown in {currency}.").format(currency=currency),
        _("Dividends are counted in gains.")
        if counted
        else _("Dividends are not counted in gains."),
    ]


def _set_display_currency(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        user_settings.set_display_currency(session, args.currency)
    return [_("Holdings and gains are now shown in {currency}.").format(currency=args.currency)]


def _set_count_dividends(data: DataLayer, args: argparse.Namespace) -> list[str]:
    on = args.switch == "on"
    with _writing(data) as session:
        user_settings.set_count_dividends_in_gains(session, on)
    if on:
        return [_("Dividends are now counted in gains.")]
    return [_("Dividends are no longer counted in gains.")]
