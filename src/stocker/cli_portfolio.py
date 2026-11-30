"""The commands that keep the portfolios and their trades, and show what they come to:
``portfolio``, ``trade``, ``holdings``, ``settings``, ``split``, ``dividend`` and
``sync``. And ``watchlist``, which keeps the named lists of what is watched.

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
sync`` fetches them for the asking, and like every change to the splits it has the
dividend estimates of the instrument worked out again. ``holdings`` asks for the prices
and the exchange rates its figures need, and stores no figure. Nothing else here asks
a provider anything, but for the closing prices and rates a dividend is checked against.

``sync`` does at once what the scheduler does once a day: it fetches the splits and
dividends of every instrument that is held, watched, pinned or has an alert, and
then brings the stored daily prices of each up to date.

``split`` works on stored instruments only, and stores none. A split that is added,
corrected, ignored or restored changes what every holding of the instrument comes to
from then on, and no trade. Each alert target of the instrument is worked out again
from the target as typed and the splits that now apply, and the command says how many
changed.

A figure ``holdings`` works out is rounded to its currency's decimals only as it is
printed. A gain and its two parts are rounded together, so that the parts printed
add up to the total printed. A figure that could not be worked out is not printed as
zero: it is left out, and a line under the totals says which and why.

``trade import`` brings in a CSV file of trades as the import page does: the file is
read, every row is shown with what will become of it, and the rows that can be added
are, all or none. Where the file does not say how its dates or its numbers are written,
or whether the prices of a share quoted in pence are in pounds or in pence, the command
is told by an option or it stops: nothing is assumed. What follows the trades, the
dividend estimates, the followed alert targets and the past exchange rates, is done
before the command ends.

``trade add`` and ``trade delete`` bring the portfolio's dividend estimates for the
instrument into line with its trades once the trade is stored or gone. ``dividend``
lists the entries and takes what the user says of one: what was really received, that
it is to be ignored, or one no provider reported. ``holdings`` shows the dividends
received beside the gains, and inside them when the user has asked for dividends to be
counted in gains.
"""

import argparse
import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import TextIO

from sqlalchemy import text
from sqlalchemy.orm import Session

from stocker.after_trade import (
    after_import,
    alerts_follow,
    all_alerts_follow,
    dividends_follow,
    splits_synced,
)
from stocker.cli_data import (
    FAILED,
    OK,
    fail,
    print_credits,
    quote_line,
    source_name,
)
from stocker.datalayer import DataLayer
from stocker.db.models import (
    DividendEntry,
    Instrument,
    Portfolio,
    Transaction,
    Watchlist,
    WatchlistItem,
)
from stocker.domain.dividend_maths import with_dividends
from stocker.domain.errors import ProviderError, ProviderUnavailable
from stocker.domain.exact import MAX_PLACES, divide, exact, from_fraction, maths
from stocker.domain.gains import Amount, Gain, Realised, display_parts, real_rate
from stocker.domain.lots import Side, split_factor
from stocker.domain.types import Split
from stocker.i18n import (
    _,
    currency_places,
    format_date,
    format_money,
    format_money_in_full,
    format_number,
    format_percent,
    format_when,
    ngettext,
)
from stocker.providers.router import InstrumentRef
from stocker.scheduler.jobs import run_daily_once
from stocker.services import user_settings
from stocker.services.corporate_actions import applying_splits, exchange_day_of
from stocker.services.csv_reader import (
    FIELDS,
    REQUIRED,
    CsvRefused,
    Field,
    RowRefused,
    Table,
    TradeRow,
    guess,
    is_stockers_own,
    read_rows,
    read_table,
)
from stocker.services.dividends import (
    DividendError,
    LeftOut,
    add_manual,
    confirm,
    delete_manual,
    entries,
    ignore,
    is_suspect,
    restore,
)
from stocker.services.holdings import Holding, MissingRate, Summary, figures_missing
from stocker.services.instruments import (
    find_instrument,
    instrument_refs,
    unknown_exchange,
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
from stocker.services.trade_import import (
    MAX_ECHO,
    Preview,
    bring_in,
    differing,
    pence_answer,
    preview,
    readings,
)
from stocker.services.trades import (
    NewTrade,
    TradeError,
    add_trade,
    as_trade,
    delete_trade,
    trades_of,
)
from stocker.services.watchlists import (
    WatchlistError,
    add_item,
    create_watchlist,
    delete_watchlist,
    find_watchlist,
    items_of,
    list_watchlists,
    remove_item,
    rename_watchlist,
)
from stocker.stock_lookup import StockNotFound, problem, stored_or_described
from stocker.web.uploads import MAX_CSV_BYTES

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
    """A count, written for the locale. Not for an id: that is a name, written as
    the lists print it, with no grouping."""
    return format_number(Decimal(count), data.settings.locale, 0)


# --- the instrument a command names ------------------------------------------------------


async def stored_instrument(data: DataLayer, canonical: str) -> Instrument | None:
    """The stored instrument written ``canonical`` (``XLON:VOD``), stored now if it is not yet.

    As ``stock_lookup.stored_or_described`` finds or stores it. None, after saying why
    on standard error, when it cannot be: the text names no instrument, or no provider
    could describe it. The instrument returned belongs to no session.
    """
    try:
        return await stored_or_described(data, canonical)
    except StockNotFound as error:
        fail(error.message)
        return None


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
    if args.action in ("method", "delete"):
        # Of every instrument: the cost of all that the portfolio holds has changed,
        # or is no longer part of what is held.
        await all_alerts_follow(data)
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
            delete_portfolio(
                session, portfolio.id, locale=data.settings.locale, with_trades=args.with_trades
            )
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
    if args.action == "import":
        return await _import_trades(data, args, out)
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
            if instrument.kind in SPLITTABLE and not await splits_synced(data, instrument.id):
                unsynced = _(
                    "The splits and dividends of {id} could not be fetched just now. "
                    "They will be at the next sync."
                ).format(id=args.instrument)
            lines = await asyncio.to_thread(_add_trade, data, portfolio_id, instrument.id, args)
            # Every portfolio's, not this one's alone: the sync above may have stored a
            # dividend or a split that another portfolio's estimates must follow too.
            lines += await _dividends_follow(data, None, instrument.id)
        elif args.action == "list":
            lines = await asyncio.to_thread(_list_trades, data, args)
        else:
            lines, portfolio_id, instrument_id = await asyncio.to_thread(_delete_trade, data, args)
            lines += await _dividends_follow(data, portfolio_id, instrument_id)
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


async def _dividends_follow(
    data: DataLayer, portfolio_id: int | None, instrument_id: int
) -> list[str]:
    """Bring the dividend estimates for the instrument into line (``dividends_follow``),
    and what is said of it: nothing, unless an estimate has an amount to check.

    And the targets of the alerts that follow its cost (``alerts_follow``), of which
    nothing is said.
    """
    flagged = await dividends_follow(data, portfolio_id, instrument_id)
    await alerts_follow(data, instrument_id)
    if not flagged:
        return []
    return [
        _(
            "Dividend estimates with an amount to check: {count}. `stocker dividend "
            "list` shows which."
        ).format(count=_whole(flagged, data))
    ]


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
        row = add_trade(session, new, now=data.clock.now(), locale=data.settings.locale)
        line = _trade_line(data, session, row, _splits_now(data, session, instrument_id))
    return [_("Added: {trade}").format(trade=line)]


def _splits_now(data: DataLayer, session: Session, instrument_id: int) -> list[Split]:
    """The splits that apply today, by the day at the instrument's exchange."""
    today = exchange_day_of(session, instrument_id, data.clock.now(), data.exchanges)
    return applying_splits(session, instrument_id, today)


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
                splits[row.instrument_id] = _splits_now(data, session, row.instrument_id)
            lines.append(_trade_line(data, session, row, splits[row.instrument_id]))
    return lines or nothing


def _delete_trade(data: DataLayer, args: argparse.Namespace) -> tuple[list[str], int, int]:
    """Delete the trade. What to say, and the portfolio and the instrument it was in."""
    with _writing(data) as session:
        row = session.get(Transaction, args.id)
        delete_trade(session, args.id, locale=data.settings.locale)
        # Deleted without a refusal, so it was there.
        assert row is not None
        where = (row.portfolio_id, row.instrument_id)
    return [_("Trade {id} is deleted.").format(id=args.id)], *where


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


# --- trade import ------------------------------------------------------------------------


def _one_line(text: str, most: int = MAX_ECHO) -> str:
    """Text from a file as it is printed: nothing in it that moves the line or tells
    the terminal anything, and no longer than ``most``."""
    return "".join(char if char.isprintable() else " " for char in text)[:most]


async def _import_trades(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    """Bring the CSV file named into the portfolio named, and say what became of
    every row.

    The steps of the import page, in one go: the file is read, the rows are shown,
    and the ones that can be added are written, all or none. With ``--dry-run`` they
    are shown and nothing is written. Whatever the file leaves open is asked of the
    options, and the command stops, naming the option, where one is not given.
    """
    locale = data.settings.locale
    source = Path(args.file).expanduser()
    try:
        # One byte more than may be taken, to tell a file of the limit from a longer
        # one. No more of it is read, however long it is: the reader does not look.
        with source.open("rb") as file:
            raw = file.read(MAX_CSV_BYTES + 1)
    except OSError:
        fail(_("The file {path} could not be read. Nothing was brought in.").format(path=source))
        return FAILED
    if len(raw) > MAX_CSV_BYTES:
        fail(
            _(
                "That file is too large: a CSV of trades can be {megabytes} MB at most. "
                "Nothing was brought in."
            ).format(megabytes=MAX_CSV_BYTES // 1_048_576)
        )
        return FAILED
    try:
        # Before any stock is looked for: a slip in the portfolio's name stores nothing.
        portfolio_id = await asyncio.to_thread(_portfolio_id, data, args.portfolio)
        table = read_table(raw)
    except (PortfolioError, CsvRefused) as error:
        fail(error.message)
        return FAILED

    mapping = guess(table).mapping
    missing = [field for field in FIELDS if field in REQUIRED and field not in mapping]
    for field in missing:
        fail(
            _(
                "No column of this file is headed `{field}`, and every trade needs "
                "one. Rename the column in the file, or bring the file in on the "
                "import page, where you say which column is which."
            ).format(field=field)
        )
    if missing:
        return FAILED
    # The readings of these columns, and of no others. One the cells leave open is the
    # option's to say.
    read = readings(table, mapping, date_form=args.date_form, decimal_sign=args.decimal)
    if read.asks_date:
        fail(
            _(
                "This file does not say how its dates are written. Say it with "
                "`--date-form`: `iso` for 2026-03-04, `dmy` for 04/03/2026 (the day "
                "first) or `mdy` for 03/04/2026 (the month first)."
            )
        )
    if read.asks_sign:
        fail(
            _(
                "This file does not say how its numbers are written. Say it with "
                "`--decimal`: `point` for 1,234.56 or `comma` for 1.234,56."
            )
        )
    if read.choices is None:
        return FAILED
    if args.pence_in == "pence" and is_stockers_own(table):
        # Never passed over in silence: a row added to such a file by hand, in pence,
        # would come in a hundred times too high (ruling 189). Before any stock is
        # looked for.
        fail(
            _(
                "This file has the columns of stocker's own CSV of trades, whose prices "
                "are always in pounds, so `--pence-in pence` cannot be taken for it. Put "
                "the rows whose prices are in pence in a file of their own, with other "
                "columns. Nothing was brought in."
            )
        )
        return FAILED
    try:
        rows = read_rows(table, read.choices)
        shown = await preview(
            data,
            rows,
            portfolio_id=portfolio_id,
            pence_in=pence_answer(table, args.pence_in),
            locale=locale,
        )
    except CsvRefused as refused:
        fail(refused.message)
        return FAILED
    if shown.asks_pence:
        # Nothing judged is shown: every row of such a stock is refused for want of
        # the answer.
        fail(
            _(
                "These stocks are quoted in pence: {stocks}. Say whether their prices "
                "in this file are in pounds or in pence, with `--pence-in pounds` or "
                "`--pence-in pence`. Nothing was brought in."
            ).format(stocks=", ".join(shown.in_pence))
        )
        return FAILED

    for line in await asyncio.to_thread(_shown_lines, data, shown, table, mapping, rows):
        print(line, file=out)
    nothing = _("There is nothing to bring in: no row of this file will be added.")
    if args.dry_run:
        if not shown.adding:
            print(nothing, file=out)
        print(_("This was a dry run: nothing was brought in."), file=out)
        return OK
    if not shown.adding:
        if not shown.there:
            # No row of the file is a trade here, now or before: it could not be had.
            fail(nothing)
            return FAILED
        # What could come in is there already: the file was brought in before.
        print(nothing, file=out)
        return OK
    try:
        count = await asyncio.to_thread(_bring_in, data, shown)
    except TradeError as error:
        # ``Changed``: something was written between the judging and the write, by a
        # stocker that is running or another command. Nothing was written here.
        fail(error.message)
        return FAILED
    print(
        ngettext("{count} trade was brought in.", "{count} trades were brought in.", count).format(
            count=_whole(count, data)
        ),
        file=out,
    )
    if shown.there:
        print(
            ngettext(
                "{count} row was already there, and was left as it is.",
                "{count} rows were already there, and were left as they are.",
                shown.there,
            ).format(count=_whole(shown.there, data)),
            file=out,
        )
    if shown.refused:
        print(
            ngettext(
                "{count} row could not be brought in, and was left out.",
                "{count} rows could not be brought in, and were left out.",
                shown.refused,
            ).format(count=_whole(shown.refused, data)),
            file=out,
        )
    out.flush()
    # Waited for, and not begun in the background: closing the layer stops what is
    # there after a few seconds, and a command ends as soon as it has said its piece
    # (ruling 184). Never raises: the trades are stored already.
    await after_import(data, shown.instrument_ids)
    return OK


def _bring_in(data: DataLayer, shown: Preview) -> int:
    """Write what ``shown`` adds, in one transaction that holds the write lock. How
    many came in."""
    with _writing(data) as session:
        return len(bring_in(session, shown, now=data.clock.now(), locale=data.settings.locale))


def _shown_lines(
    data: DataLayer,
    shown: Preview,
    table: Table,
    mapping: dict[Field, int],
    rows: list[TradeRow | RowRefused],
) -> list[str]:
    """What will become of the rows: the three counts, then every row with its line."""
    lines = [
        ngettext(
            "{count} trade will be added.", "{count} trades will be added.", shown.adding
        ).format(count=_whole(shown.adding, data)),
        ngettext(
            "{count} is already there, and is left as it is.",
            "{count} are already there, and are left as they are.",
            shown.there,
        ).format(count=_whole(shown.there, data)),
        ngettext(
            "{count} cannot be brought in, and is left out.",
            "{count} cannot be brought in, and are left out.",
            shown.refused,
        ).format(count=_whole(shown.refused, data)),
    ]
    if shown.unsynced:
        lines.append(
            _(
                "The splits of these stocks could not be fetched just now: {stocks}. "
                "Their rows were judged on the splits stored here, and may come out "
                "differently once the splits are fetched: a sell refused here may then "
                "be covered. Try again later to be sure."
            ).format(stocks=", ".join(shown.unsynced))
        )
    # The heading of the column a row the reader refused could not be read from.
    column = {
        row.line: _one_line(table.header[mapping[row.field]])
        for row in rows
        if isinstance(row, RowRefused) and row.field is not None and row.field in mapping
    }
    with data.session_factory() as session:
        differs = differing(session, shown)
        left = [line for line in shown.lines if line.outcome != "add"]
        if left:
            lines.append(_("These rows are left out:"))
        for line in left:
            symbol = _one_line(line.symbol)
            if symbol:
                parts = [
                    _("Line {line}, {symbol}: {why}").format(
                        line=line.line, symbol=symbol, why=line.message
                    )
                ]
            else:
                parts = [_("Line {line}: {why}").format(line=line.line, why=line.message)]
            if line.line in column:
                parts.append(_("In the column {column}.").format(column=column[line.line]))
            if line.line in differs:
                parts.append(
                    _(
                        "Its fees, what was paid or its note are not as the stored trade "
                        "has them. The stored trade is kept as it is: to change it, edit "
                        "it on the Holdings page."
                    )
                )
            lines.append(" ".join(parts))
        if shown.adding:
            lines.append(_("These rows will be added:"))
        for line in shown.lines:
            if line.outcome == "add" and line.new is not None:
                lines.append(_added_line(data, session, line.line, line.new))
    return lines


def _added_line(data: DataLayer, session: Session, line: int, new: NewTrade) -> str:
    """A row that will be added, as the trade it was read as: in pounds for a share
    quoted in pence, as ``trade list`` shows a trade."""
    locale = data.settings.locale
    instrument = session.get(Instrument, new.instrument_id)
    portfolio = session.get(Portfolio, new.portfolio_id)
    # The preview found both, or the row would not be one that is added.
    assert instrument is not None and portfolio is not None
    quote = instrument.quote_currency
    parts = [
        _("Line {line}: {date}  {portfolio}  {instrument}  {side} {quantity} at {price}").format(
            line=line,
            date=format_date(new.trade_date, locale),
            portfolio=portfolio.name,
            instrument=instrument.canonical_id or instrument.ticker,
            side=_side(new.side),
            quantity=format_number(new.quantity, locale, MAX_PLACES),
            price=format_money_in_full(new.price, quote, locale),
        ),
        _("fees {fees}").format(
            fees=format_money_in_full(new.fees, new.fee_currency or quote, locale)
        ),
    ]
    paid = new.paid_currency or quote
    if new.paid_total is not None:
        total = format_money_in_full(new.paid_total, paid, locale)
        if new.side == "sell":
            parts.append(_("received {total}").format(total=total))
        else:
            parts.append(_("paid {total}").format(total=total))
    if new.fx_rate is not None:
        parts.append(
            _("at 1 {quote} = {rate} {paid}").format(
                quote=quote, rate=format_number(new.fx_rate, locale), paid=paid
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
    received = summary.dividends
    if not summary.holdings and received.amount.is_zero() and not received.left_out:
        print(_("There are no trades yet. Add one with `stocker trade add`."), file=out)
        return OK
    names = await asyncio.to_thread(_names, data, summary)
    priced: list[str] = []
    for holding in summary.holdings:
        lines = _holding_lines(data, holding, names, summary.display, summary.parts.counted)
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
    for line in _dividends_left_out(summary):
        print(line, file=out)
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
    # Not "today's": yesterday's rate is not final either.
    if estimated and provisional:
        return _("{figure} (estimated; a recent day's rate, not final)").format(figure=figure)
    if provisional:
        return _("{figure} (a recent day's rate, not final)").format(figure=figure)
    if estimated:
        return _("{figure} (estimated)").format(figure=figure)
    return figure


def _gain_line(
    data: DataLayer, gain: Gain, *, in_parts: bool, dividends: Amount | None = None
) -> str:
    """The gain on what is held and, when another currency is in it, its two parts.

    With ``dividends``, the dividends that are counted in it, they are in the total
    and are its third part.

    What is printed adds up as printed. The value and the cost are each printed
    rounded, so the gain is the rounded value less the rounded cost, and not the exact
    gain rounded, which can be a hundredth off them. The dividends are rounded as they
    are wherever else they are printed, and added. The parts from the share price and
    from exchange rates are then rounded together to add up to the value less the cost.
    The percentage is of the exact figures.
    """
    locale = data.settings.locale
    counted = with_dividends(gain, Decimal(0) if dividends is None else dividends.value, count=True)
    with maths():
        value_less_cost = _rounded(gain.value, gain.currency) - _rounded(gain.cost, gain.currency)
        from_dividends = _rounded(counted.dividends, gain.currency)
        total = value_less_cost + from_dividends
    from_price, from_rates = display_parts(
        value_less_cost, [counted.price, counted.fx], currency_places(gain.currency)
    )[1]
    shown = _money(data, total, gain.currency)
    # Of what was paid: the dividends came on the same money.
    fraction = None if gain.cost.is_zero() else divide(counted.total, gain.cost)
    if fraction is None:
        line = _("Since you bought: {total}").format(total=shown)
    else:
        with maths():
            percent = fraction * 100
        line = _("Since you bought: {total} ({percent})").format(
            total=shown, percent=format_percent(percent, locale)
        )
    pieces = [line]
    if in_parts or dividends is not None:
        pieces.append(
            _("from the share price: {amount}").format(
                amount=_money(data, from_price, gain.currency)
            )
        )
    if in_parts:
        pieces.append(
            _("from exchange rates: {amount}").format(
                amount=_money(data, from_rates, gain.currency)
            )
        )
    if dividends is not None:
        pieces.append(
            _("from dividends: {amount}").format(amount=_money(data, from_dividends, gain.currency))
        )
    return _marked(
        _COLUMNS.join(pieces),
        estimated=gain.estimated or (dividends is not None and dividends.estimated),
        provisional=gain.provisional or (dividends is not None and dividends.provisional),
    )


def _sold_line(data: DataLayer, realised: Realised, dividends: Amount | None = None) -> str:
    """The gain on what was sold. With ``dividends``, those counted in it, and how much they are."""
    if dividends is None:
        return _marked(
            _("From shares you sold: {gain}").format(
                gain=_money(data, realised.gain, realised.currency)
            ),
            estimated=realised.estimated,
            provisional=realised.provisional,
        )
    with maths():
        whole = realised.gain + dividends.value
    total, (_from_sales, from_dividends) = display_parts(
        whole, [realised.gain, dividends.value], currency_places(realised.currency)
    )
    return _marked(
        _COLUMNS.join(
            [
                _("From shares you sold: {gain}").format(
                    gain=_money(data, total, realised.currency)
                ),
                _("from dividends: {amount}").format(
                    amount=_money(data, from_dividends, realised.currency)
                ),
            ]
        ),
        estimated=realised.estimated or dividends.estimated,
        provisional=realised.provisional or dividends.provisional,
    )


def _received_line(data: DataLayer, received: Amount) -> str:
    return _marked(
        _("Dividends received: {amount}").format(
            amount=_money(data, received.value, received.currency)
        ),
        estimated=received.estimated,
        provisional=received.provisional,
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


def _holding_lines(
    data: DataLayer, holding: Holding, names: _Names, display: str, counted: bool
) -> list[str]:
    """One holding: the line that names it, then a line for each figure there is.

    Its dividends are a line of their own. When they are ``counted`` in gains they are
    in a gain instead, as the totals have them: in the gain on what is held when
    something is held and nothing about it is left out, and in the gain on what was
    sold when none is held.
    """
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
    received: Amount | None = None
    if not holding.dividends.is_zero():
        received = Amount(
            holding.dividends,
            display,
            estimated=holding.dividends_estimated,
            provisional=holding.dividends_provisional,
        )
    in_the_gain = counted and holding.quantity > 0 and not holding.problems
    in_the_sold = (
        counted
        and not holding.quantity > 0
        and not holding.problems
        and holding.realised is not None
    )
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
            lines.append(
                _gain_line(
                    data,
                    holding.gain,
                    in_parts=q != display,
                    dividends=received if in_the_gain else None,
                )
            )
        else:
            lines.append(_("Since you bought: not worked out, see below."))
    if holding.realised is not None:
        lines.append(_sold_line(data, holding.realised, received if in_the_sold else None))
    elif holding.sold:
        lines.append(_("From shares you sold: not worked out, see below."))
    if received is not None and not in_the_gain and not in_the_sold:
        lines.append(_received_line(data, received))
    return lines


def _total_lines(data: DataLayer, summary: Summary, portfolio: str | None) -> list[str]:
    """What the holdings come to. A total no holding has a figure for is not printed."""
    display = summary.display
    lines = []
    with_gain = any(holding.gain is not None for holding in summary.holdings)
    if with_gain:
        lines.append(_("Value: {value}").format(value=_money(data, summary.gain.value, display)))
        lines.append(
            # At the rates of the days it was paid, unless it was paid in this currency.
            _marked(
                _("Cost: {cost}").format(cost=_money(data, summary.gain.cost, display)),
                estimated=summary.gain.estimated,
                provisional=summary.gain.provisional,
            )
        )
        in_parts = any(
            holding.gain is not None and holding.quote_currency != display
            for holding in summary.holdings
        )
        lines.append(
            _gain_line(
                data,
                summary.gain,
                in_parts=in_parts,
                dividends=_counted(summary, summary.parts.dividends),
            )
        )
    with maths():
        of_sold = _counted(summary, summary.realised_with_dividends - summary.realised.gain)
    sold_printed = of_sold is not None or any(
        holding.realised is not None for holding in summary.holdings
    )
    if sold_printed:
        lines.append(_sold_line(data, summary.realised, of_sold))
    received = summary.dividends
    # Only as far as they are in a line printed: those of a holding left out are in none.
    with maths():
        in_lines = Decimal(0)
        if with_gain and summary.parts.counted:
            in_lines += summary.parts.dividends
        if sold_printed and of_sold is not None:
            in_lines += of_sold.value
    if not received.amount.is_zero() or received.unconfirmed:
        pieces = [
            _received_line(
                data,
                Amount(
                    received.amount,
                    display,
                    estimated=received.estimated,
                    provisional=received.provisional,
                ),
            )
        ]
        if not received.amount.is_zero() and in_lines == received.amount:
            pieces.append(_("counted in the gains above"))
        elif not in_lines.is_zero() and not received.amount.is_zero():
            pieces.append(
                _("{amount} of it counted in the gains above").format(
                    amount=_money(data, in_lines, display)
                )
            )
        if received.unconfirmed:
            pieces.append(
                _("estimates you have not confirmed: {count}").format(
                    count=_whole(received.unconfirmed, data)
                )
            )
        lines.append(_COLUMNS.join(pieces))
    if not lines:
        return []
    if portfolio is None:
        heading = _("All portfolios, in {currency}").format(currency=display)
    else:
        heading = _("{portfolio}, in {currency}").format(portfolio=portfolio, currency=display)
    return [heading, *(_INDENT + line for line in lines)]


def _counted(summary: Summary, dividends: Decimal) -> Amount | None:
    """``dividends`` as a part of a total gain. None when none are counted in it."""
    if not summary.parts.counted or dividends.is_zero():
        return None
    return Amount(
        dividends,
        summary.display,
        estimated=summary.dividends.estimated,
        provisional=summary.dividends.provisional,
    )


def _dividends_left_out(summary: Summary) -> list[str]:
    """Which dividend entries the dividends received do not cover, by why."""
    by_reason: dict[LeftOut, list[str]] = {}
    for entry_id, why in summary.dividends.left_out:
        by_reason.setdefault(why, []).append(str(entry_id))
    sentences: dict[LeftOut, str] = {
        "suspect": _(
            "Dividend entries left out of the dividends received, because their amount "
            "needs checking: {ids}. `stocker dividend list` shows them."
        ),
        "no_rate": _(
            "Dividend entries left out of the dividends received, because no source had "
            "an exchange rate into {currency} for their day when asked: {ids}."
        ),
        "rate_later": _(
            "Dividend entries left out of the dividends received, because an exchange "
            "rate into {currency} could not be asked for just now: {ids}. Try again later."
        ),
    }
    return [
        sentence.format(ids=", ".join(by_reason[why]), currency=summary.display)
        for why, sentence in sentences.items()
        if why in by_reason
    ]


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


# --- dividend ----------------------------------------------------------------------------


async def run_dividend(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    try:
        if args.action == "restore":
            lines = await _restore_dividend(data, args.id)
        else:
            action = {
                None: _list_dividends,
                "list": _list_dividends,
                "confirm": _confirm_dividend,
                "ignore": _ignore_dividend,
                "add": _add_dividend,
                "delete": _delete_dividend,
            }[args.action]
            lines = await asyncio.to_thread(action, data, args)
    except (PortfolioError, DividendError) as error:
        fail(error.message)
        return FAILED
    for line in lines:
        print(line, file=out)
    return OK


def _list_dividends(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with data.session_factory() as session:
        portfolio = None
        if getattr(args, "portfolio", None) is not None:
            portfolio = _portfolio(session, args.portfolio)
        lines = [
            _dividend_line(data, session, entry)
            for entry in entries(session, None if portfolio is None else portfolio.id)
        ]
    return lines or [_("There are no dividend entries to show.")]


def _dividend_line(data: DataLayer, session: Session, entry: DividendEntry) -> str:
    """One dividend entry: what it was worked out from, what was received, and how it stands."""
    locale = data.settings.locale
    instrument = session.get(Instrument, entry.instrument_id)
    portfolio = session.get(Portfolio, entry.portfolio_id)
    # The table keeps both there as long as the entry is.
    assert instrument is not None and portfolio is not None
    with maths():
        # No further than a typed value goes: shares a split made may have no last digit.
        shares, received = (
            exact(value).quantize(_SMALLEST_PLACE).normalize()
            for value in (entry.shares_held, entry.received_total)
        )
    parts = [
        _("{id}  {date}  {portfolio}  {instrument}  {shares} at {each} each").format(
            id=entry.id,
            date=format_date(entry.ex_date, locale),
            portfolio=portfolio.name,
            instrument=instrument.canonical_id or instrument.ticker,
            shares=format_number(shares, locale, MAX_PLACES),
            each=format_money_in_full(entry.per_share, entry.currency, locale),
        ),
        _("received {total}").format(
            total=format_money_in_full(received, entry.received_currency, locale)
        ),
    ]
    if not entry.tax_withheld.is_zero():
        parts.append(
            _("tax withheld {amount}").format(
                amount=format_money_in_full(entry.tax_withheld, entry.currency, locale)
            )
        )
    if entry.pay_date is not None:
        parts.append(_("paid {date}").format(date=format_date(entry.pay_date, locale)))
    if entry.status == "ignored":
        parts.append(_("ignored"))
    elif entry.status == "estimated":
        parts.append(_("estimated"))
    elif entry.source == "manual":
        parts.append(_("confirmed, added by hand"))
    else:
        parts.append(_("confirmed"))
    if is_suspect(entry):
        if entry.unit_check == "too_small":
            parts.append(_("check this amount: it is unusually small for the share price"))
        else:
            parts.append(_("check this amount: it is unusually large for the share price"))
    return _COLUMNS.join(parts)


def _confirm_dividend(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        entry = confirm(
            session,
            args.id,
            received_total=args.total,
            received_currency=args.currency,
            tax_withheld=args.tax,
            pay_date=args.paid,
            now=data.clock.now(),
        )
        line = _dividend_line(data, session, entry)
    return [_("Confirmed: {dividend}").format(dividend=line)]


def _ignore_dividend(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        ignore(session, args.id, now=data.clock.now())
    return [
        _("Dividend {id} is ignored: it is left out of the dividends received.").format(id=args.id)
    ]


async def _restore_dividend(data: DataLayer, entry_id: int) -> list[str]:
    """Make the entry count again and, when it is an estimate again, work it out afresh."""
    portfolio_id, instrument_id, estimate = await asyncio.to_thread(_restore, data, entry_id)
    said = _("Dividend {id} counts again.").format(id=entry_id)
    if not estimate:
        return [said]
    lines = await _dividends_follow(data, portfolio_id, instrument_id)
    if not await asyncio.to_thread(_is_there, data, entry_id):
        said = _(
            "Dividend {id} was restored, and then removed: by the trades and the "
            "dividends stored now, there is nothing to estimate."
        ).format(id=entry_id)
    return [said, *lines]


def _restore(data: DataLayer, entry_id: int) -> tuple[int, int, bool]:
    with _writing(data) as session:
        entry = restore(session, entry_id, now=data.clock.now())
        return entry.portfolio_id, entry.instrument_id, entry.status == "estimated"


def _is_there(data: DataLayer, entry_id: int) -> bool:
    with data.session_factory() as session:
        return session.get(DividendEntry, entry_id) is not None


def _add_dividend(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        portfolio = _portfolio(session, args.portfolio)
        instrument = find_instrument(session, args.instrument)
        if instrument is None:
            raise DividendError(
                "instrument_id",
                _(
                    "{id} is not stored: a dividend is added for an instrument that has "
                    "a trade or an alert."
                ).format(id=args.instrument),
            )
        entry = add_manual(
            session,
            portfolio_id=portfolio.id,
            instrument_id=instrument.id,
            ex_date=args.date,
            currency=args.currency or instrument.quote_currency,
            per_share=args.per_share,
            shares_held=args.shares,
            received_total=args.total,
            received_currency=args.received_currency,
            tax_withheld=Decimal(0) if args.tax is None else args.tax,
            pay_date=args.paid,
            now=data.clock.now(),
        )
        line = _dividend_line(data, session, entry)
    return [_("Added: {dividend}").format(dividend=line)]


def _delete_dividend(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        delete_manual(session, args.id)
    return [_("Dividend {id} is deleted.").format(id=args.id)]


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
                scaled = await data.splits.correct(
                    instrument_id, args.date, ratio_from, ratio_to, two_splits=args.two_splits
                )
                lines = [
                    _("The split of {id} on {date} is now {new} for {old}.").format(
                        **where, **ratio
                    ),
                    _scaled_line(data, scaled),
                ]
        elif args.action == "ignore":
            scaled = await data.splits.ignore(instrument_id, args.date)
            lines = [
                _(
                    "The split of {id} on {date} is ignored: its holdings are worked out "
                    "without it."
                ).format(**where),
                _scaled_line(data, scaled),
            ]
        else:
            scaled = await data.splits.restore(instrument_id, args.date, two_splits=args.two_splits)
            lines = [
                _("The split of {id} on {date} applies again.").format(**where),
                _scaled_line(data, scaled),
            ]
    except SplitError as error:
        # The sentence a page shows too, then the command to use, which only this names.
        fail(error.message if error.hint is None else f"{error.message} {error.hint}")
        return FAILED
    # The shares held on every later ex-date have changed with the split.
    lines += await _dividends_follow(data, None, instrument_id)
    for line in lines:
        print(line, file=out)
    return OK


def _stored_id(data: DataLayer, canonical: str) -> int | None:
    with data.session_factory() as session:
        found = find_instrument(session, canonical)
        return None if found is None else found.id


def _scaled_line(data: DataLayer, count: int) -> str:
    return _(
        "Alert targets changed: {count}. Each is worked out from the target as it was "
        "typed and the splits that now apply."
    ).format(count=_whole(count, data))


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
            "{id}  New splits: {splits}  New dividends: {dividends}  "
            "Alert targets changed: {alerts}"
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
    # A dividend that is new has no estimate yet, and a split that is new moves the others.
    for line in await _dividends_follow(data, None, instrument_id):
        print(line, file=out)
    if result.new_splits:
        # And the cost of a share, which an alert may follow.
        await alerts_follow(data, instrument_id)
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


# --- sync --------------------------------------------------------------------------------


async def run_sync(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    """The daily job, once: splits and dividends first, then the price history.

    Always runs, however lately it last did, and is on record as a run: the scheduler
    counts its interval from it at the next start.
    """
    actions, filled = await run_daily_once(
        data.session_factory,
        data.splits,
        data.dividends,
        data.history,
        data.clock,
        follow=data.follow_targets,
    )
    print(
        _(
            "Splits and dividends  Instruments asked about: {instruments}  "
            "New splits: {splits}  New dividends: {dividends}  "
            "Alert targets changed: {alerts}  Dividend entries changed: {entries}  "
            "Skipped: {skipped}  Could not be fetched: {failures}"
        ).format(
            instruments=_whole(actions.instruments, data),
            splits=_whole(actions.new_splits, data),
            dividends=_whole(actions.new_dividends, data),
            alerts=_whole(actions.alerts_rescaled, data),
            entries=_whole(actions.entries_changed, data),
            skipped=_whole(actions.skipped, data),
            failures=_whole(actions.failures, data),
        ),
        file=out,
    )
    print(
        _(
            "Price history  Instruments up to date: {instruments}  Skipped: {skipped}  "
            "Could not be fetched: {failures}"
        ).format(
            instruments=_whole(filled.instruments, data),
            skipped=_whole(filled.skipped, data),
            failures=_whole(filled.failures, data),
        ),
        file=out,
    )
    if actions.failures or filled.failures:
        fail(_("Not everything could be fetched just now. It will be at the next sync."))
        return FAILED
    return OK


# --- settings ----------------------------------------------------------------------------


async def run_settings(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    action = {
        None: _show_settings,
        "display-currency": _set_display_currency,
        "count-dividends": _set_count_dividends,
        "theme": _set_theme,
        "colours": _set_colours,
        "time-zone": _set_time_zone,
        "sold-line": _set_sold_line,
        "exchanges": _set_exchange_hidden,
        "alert-defaults": _set_alert_defaults,
    }[args.action]
    try:
        lines = await asyncio.to_thread(action, data, args)
    except _UnknownExchange as error:
        fail(str(error))
        return FAILED
    for line in lines:
        print(line, file=out)
    return OK


class _UnknownExchange(LookupError):
    """The exchange named is not one stocker knows. Its text is a sentence for the user."""


def _show_settings(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with data.session_factory() as session:
        currency = user_settings.display_currency(session)
        counted = user_settings.count_dividends_in_gains(session)
        theme = user_settings.theme(session)
        up_is_red = user_settings.up_is_red(session)
        zone = user_settings.time_zone(session)
        sold_hidden = user_settings.hide_sold_line(session)
        hidden = sorted(user_settings.hidden_exchanges(session))
        new_alerts = user_settings.alert_defaults(session)
    return [
        _("Holdings and gains are shown in {currency}.").format(currency=currency),
        _("Dividends are counted in gains.")
        if counted
        else _("Dividends are not counted in gains."),
        {
            "light": _("The theme is light."),
            "dark": _("The theme is dark."),
            "system": _("The theme follows your device."),
        }[theme],
        _("A rise is shown in red and a fall in green.")
        if up_is_red
        else _("A rise is shown in green and a fall in red."),
        _("Times are shown in the time zone {zone}.").format(zone=zone),
        _("The line for shares you sold is hidden.")
        if sold_hidden
        else _("The line for shares you sold is shown."),
        _("Hidden exchanges: {exchanges}.").format(exchanges=", ".join(hidden))
        if hidden
        else _("No exchange is hidden."),
        _("A new alert keeps alerting.")
        if new_alerts.after_fire == "keep"
        else _("A new alert fires once."),
        _armed_again(new_alerts, data.settings.locale),
    ]


def _armed_again(defaults: user_settings.AlertDefaults, locale: str) -> str:
    """When an alert that keeps alerting fires again, as a new alert starts with it."""
    return ngettext(
        "An alert that keeps alerting is armed again once the price has moved back by "
        "{margin}, and fires no sooner than {minutes} minute after it last fired.",
        "An alert that keeps alerting is armed again once the price has moved back by "
        "{margin}, and fires no sooner than {minutes} minutes after it last fired.",
        defaults.cooldown_minutes,
    ).format(
        margin=format_percent(defaults.rearm_margin_pct, locale),
        minutes=format_number(Decimal(defaults.cooldown_minutes), locale, 0),
    )


def _set_alert_defaults(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        stored = user_settings.alert_defaults(session)
        chosen = user_settings.AlertDefaults(
            after_fire=args.after_fire,
            # What is not named stays as it was.
            rearm_margin_pct=stored.rearm_margin_pct if args.margin is None else args.margin,
            cooldown_minutes=stored.cooldown_minutes if args.cooldown is None else args.cooldown,
        )
        user_settings.set_alert_defaults(session, chosen)
    return [
        _("A new alert now keeps alerting.")
        if chosen.after_fire == "keep"
        else _("A new alert now fires once."),
        _armed_again(chosen, data.settings.locale),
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


def _set_theme(data: DataLayer, args: argparse.Namespace) -> list[str]:
    theme: user_settings.Theme = args.theme
    with _writing(data) as session:
        user_settings.set_theme(session, theme)
    return [
        {
            "light": _("The theme is now light."),
            "dark": _("The theme is now dark."),
            "system": _("The theme now follows your device."),
        }[theme]
    ]


def _set_colours(data: DataLayer, args: argparse.Namespace) -> list[str]:
    up_is_red = args.colours == "red-up"
    with _writing(data) as session:
        user_settings.set_up_is_red(session, up_is_red)
    if up_is_red:
        return [_("A rise is now shown in red and a fall in green.")]
    return [_("A rise is now shown in green and a fall in red.")]


def _set_time_zone(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        user_settings.set_time_zone(session, args.zone)
    return [_("Times are now shown in the time zone {zone}.").format(zone=args.zone)]


def _set_sold_line(data: DataLayer, args: argparse.Namespace) -> list[str]:
    shown = args.switch == "on"
    with _writing(data) as session:
        user_settings.set_hide_sold_line(session, not shown)
    if shown:
        return [_("The line for shares you sold is now shown.")]
    return [_("The line for shares you sold is now hidden.")]


def _set_exchange_hidden(data: DataLayer, args: argparse.Namespace) -> list[str]:
    mic = args.mic.upper()
    hide = args.change == "hide"
    with _writing(data) as session:
        hidden = set(user_settings.hidden_exchanges(session))
        # One that is hidden can always be shown again, known or not.
        if data.exchanges.get(mic) is None and (hide or mic not in hidden):
            raise _UnknownExchange(unknown_exchange(mic))
        if hide == (mic in hidden):
            if hide:
                return [_("{exchange} is hidden already.").format(exchange=mic)]
            return [_("{exchange} is not hidden.").format(exchange=mic)]
        user_settings.set_hidden_exchanges(session, hidden ^ {mic})
    if hide:
        return [_("{exchange} is now hidden.").format(exchange=mic)]
    return [_("{exchange} is now shown.").format(exchange=mic)]


# --- watchlist ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Watched:
    """One instrument a watchlist shows."""

    canonical: str
    name: str
    # The zone its times are shown in.
    zone: str
    ref: InstrumentRef
    # What follows its price: the note beside it, or the lists it is on. Empty for neither.
    more: str


async def run_watchlist(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    try:
        if args.action == "show":
            return await _show_watchlist(data, args, out)
        if args.action == "put":
            # Before the instrument is looked for: a slip in the list's name stores
            # nothing.
            watchlist_id = await asyncio.to_thread(_watchlist_id, data, args.name)
            # Stored only once a provider has described it: what nobody knows is not
            # stored, and not put on a list.
            instrument = await stored_instrument(data, args.instrument)
            if instrument is None:
                return FAILED
            lines = await asyncio.to_thread(
                _put_on_watchlist, data, watchlist_id, instrument.id, args.note
            )
        else:
            action = {
                None: _list_watchlists,
                "list": _list_watchlists,
                "add": _add_watchlist,
                "rename": _rename_watchlist,
                "delete": _delete_watchlist,
                "drop": _drop_from_watchlist,
            }[args.action]
            lines = await asyncio.to_thread(action, data, args)
    except WatchlistError as error:
        fail(error.message)
        return FAILED
    for line in lines:
        print(line, file=out)
    return OK


def _watchlist(session: Session, name: str) -> Watchlist:
    found = find_watchlist(session, name)
    if found is None:
        raise WatchlistError(
            _(
                "There is no watchlist called {name}. `stocker watchlist list` shows "
                "the ones there are."
            ).format(name=name)
        )
    return found


def _watchlist_id(data: DataLayer, name: str) -> int:
    with data.session_factory() as session:
        return _watchlist(session, name).id


def _no_watchlists() -> str:
    return _("There are no watchlists yet. Add one with `stocker watchlist add NAME`.")


def _list_watchlists(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with data.session_factory() as session:
        lines = [
            _("{name}  instruments: {count}").format(
                name=watchlist.name, count=_whole(len(items_of(session, watchlist.id)), data)
            )
            for watchlist in list_watchlists(session)
        ]
    return lines or [_no_watchlists()]


def _add_watchlist(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        name = create_watchlist(session, args.name, now=data.clock.now()).name
    return [_("{name} is added.").format(name=name)]


def _rename_watchlist(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        watchlist = _watchlist(session, args.name)
        old = watchlist.name
        new = rename_watchlist(session, watchlist.id, args.new_name).name
    return [_("{old} is now called {new}.").format(old=old, new=new)]


def _delete_watchlist(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        watchlist = _watchlist(session, args.name)
        name = watchlist.name
        on_it = len(items_of(session, watchlist.id))
        delete_watchlist(session, watchlist.id)
    if not on_it:
        return [_("{name} is deleted.").format(name=name)]
    return [
        _("{name} is deleted. Instruments that were on it: {count}. They are still stored.").format(
            name=name, count=_whole(on_it, data)
        )
    ]


def _put_on_watchlist(
    data: DataLayer, watchlist_id: int, instrument_id: int, note: str
) -> list[str]:
    with _writing(data) as session:
        already = session.get(WatchlistItem, (watchlist_id, instrument_id)) is not None
        add_item(session, watchlist_id, instrument_id, note, now=data.clock.now())
        watchlist = session.get(Watchlist, watchlist_id)
        instrument = session.get(Instrument, instrument_id)
        # The item was put there without a refusal, so both are.
        assert watchlist is not None and instrument is not None
        where = {"id": instrument.canonical_id or instrument.ticker, "name": watchlist.name}
    if already:
        return [_("{id} is already on {name}. Nothing is changed.").format(**where)]
    return [_("{id} is on {name}.").format(**where)]


def _drop_from_watchlist(data: DataLayer, args: argparse.Namespace) -> list[str]:
    with _writing(data) as session:
        watchlist = _watchlist(session, args.name)
        where = {"id": args.instrument, "name": watchlist.name}
        instrument = find_instrument(session, args.instrument)
        if instrument is None:
            # What is not stored is on no list, and dropping it stores nothing.
            raise WatchlistError(_("{id} is not on {name}.").format(**where))
        remove_item(session, watchlist.id, instrument.id)
    return [_("{id} is no longer on {name}.").format(**where)]


async def _show_watchlist(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    """Print what is on one watchlist, or on any of them, each with its price now.

    A price is shown as it was received. What has no price just now is still listed,
    and why it has none goes to standard error: the list is what was asked for.
    """
    watched, nothing = await asyncio.to_thread(_watched, data, args.name)
    if not watched:
        print(nothing, file=out)
        return OK
    batch = await data.quotes.get([each.ref for each in watched])
    priced: list[str] = []
    for each in watched:
        quote = batch.quotes.get(each.ref.instrument_id)
        if quote is None:
            error = batch.failures.get(each.ref.instrument_id) or ProviderUnavailable()
            fail(problem(each.canonical, error))
            line = _("{id}  {name}  no price just now").format(id=each.canonical, name=each.name)
        else:
            line = quote_line(data, each.canonical, each.zone, quote, each.name)
            priced.append(quote.source)
        print(line + _COLUMNS + each.more if each.more else line, file=out)
    print_credits(data, priced, out)
    return OK


def _watched(data: DataLayer, name: str | None) -> tuple[list[_Watched], str]:
    """What to show for the watchlist ``name``, or for all of them, and what to say if nothing.

    For all of them each instrument comes once, where it first comes in the order of
    the lists, with every list it is on beside it. For one list its note is beside it.
    """
    with data.session_factory() as session:
        if name is None:
            lists = list_watchlists(session)
            nothing = (
                _(
                    "There is nothing on any watchlist yet. Put something on one with "
                    "`stocker watchlist put NAME CANONICAL`."
                )
                if lists
                else _no_watchlists()
            )
        else:
            lists = [_watchlist(session, name)]
            nothing = _(
                "There is nothing on {name} yet. Put something on it with "
                "`stocker watchlist put NAME CANONICAL`."
            ).format(name=lists[0].name)
        notes: dict[int, str] = {}
        on: dict[int, list[str]] = {}
        for watchlist in lists:
            for item in items_of(session, watchlist.id):
                notes.setdefault(item.instrument_id, item.note)
                on.setdefault(item.instrument_id, []).append(watchlist.name)
        refs = instrument_refs(session, list(on))
        watched = []
        for instrument_id, names in on.items():
            instrument = session.get(Instrument, instrument_id)
            # The table keeps it there as long as it is on a list.
            assert instrument is not None
            exchange = None if instrument.mic is None else data.exchanges.get(instrument.mic)
            if name is None:
                more = _("on: {lists}").format(lists=", ".join(names))
            elif notes[instrument_id]:
                more = _("note: {note}").format(note=notes[instrument_id])
            else:
                more = ""
            watched.append(
                _Watched(
                    canonical=instrument.canonical_id or instrument.ticker,
                    name=instrument.name,
                    zone=_NO_EXCHANGE_ZONE if exchange is None else exchange.timezone,
                    ref=refs[instrument_id],
                    more=more,
                )
            )
    return watched, nothing
