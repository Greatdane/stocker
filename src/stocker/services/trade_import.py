"""Trades brought in from a file: what would come in, shown first, and then written.

``preview`` takes the rows a file was read into (``csv_reader.read_rows``) and says
of each what would become of it: added, left out because that trade is already
stored, or refused, with the reason. It writes no trade. ``bring_in`` then writes
every row shown as added, or none.

In the order ``preview`` works:

1. Each row's stock. It is written ``MIC:TICKER``, or as a ticker with the exchange in
   a column of its own, and is then found or, when it is new, described once by a
   source and stored, as ``stocker trade add`` does. A bare ticker is taken only when
   exactly one stored stock has it. Nothing is guessed from a search: the wrong stock
   is a wrong number in every total. However many rows name a stock, it is looked up
   once, and a file that names more than ``MAX_STOCKS`` is refused before any source
   is asked for anything.
2. Each row's portfolio: the one its own column names, which must be there already,
   or else the one the caller chose.
3. Pence. A price of a stock quoted in pence may be written in pounds or in pence, and
   nothing in a file says which: it is asked, and until it is answered those rows are
   refused. Told "pence", the price is divided by 100 and nothing else of the row is.
4. The splits of each stock are fetched, once a stock, unless they were a little
   while ago: a sell of shares a split made is covered only once the split is stored.
   That sync stores what any sync does. One that failed stops nothing: the stock is
   named in ``Preview.unsynced`` and its rows are judged on the splits stored.
5. A row equal to a stored trade (portfolio, stock, side, day, quantity and price) is
   left out, counted: of two equal rows against one stored trade, one comes in. The
   one left out is the one that says what the stored trade says in everything else
   too, when there is one, so that the fees and notes of the file are what end up
   stored. So the same file brought in twice adds nothing the second time.
6. The rest are judged together by ``trades.check_trades``, under every rule of a
   typed trade.

What was shown must be what is written. ``bring_in`` runs in the caller's write
transaction and judges the rows again there, steps 5 and 6, against what is stored
now: if any row would fare differently from what the preview said (a trade typed in
another tab, the same file sent from two tabs), nothing is written and ``Changed``
goes up. A page that works the preview out again between showing it and writing it
compares ``Preview.token``, which is equal only when every row fared the same.

No alert is written, armed or edited here. What follows an import
(``after_trade.after_import``) is the caller's to begin, for ``Preview.instrument_ids``.
"""

import asyncio
import hashlib
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import astuple, dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from stocker import after_trade
from stocker.datalayer import DataLayer
from stocker.db.models import Instrument, Transaction
from stocker.domain.exact import maths
from stocker.domain.lots import Side
from stocker.i18n import _, format_number
from stocker.services.csv_reader import (
    Choices,
    CsvRefused,
    DateForm,
    DecimalSign,
    Field,
    Guess,
    RowRefused,
    Table,
    TradeRow,
    guess,
    is_stockers_own,
)
from stocker.services.instruments import parse_canonical, ref_for_canonical
from stocker.services.portfolios import find_portfolio
from stocker.services.splits import SPLITTABLE
from stocker.services.trades import (
    NewTrade,
    TradeError,
    add_trades,
    check_trades,
    trades_of,
)
from stocker.stock_lookup import Reason, StockNotFound, stored_or_described

logger = logging.getLogger(__name__)

# The most different stocks one file may name (decision 15).
MAX_STOCKS = 100
# The most of a cell that is ever repeated, in a sentence or beside a row.
MAX_ECHO = 40
# What a price of 1 in pence is in pounds: two places down.
_PENCE_PLACES = -2
_PENCE_SCALE = 100
_SEPARATOR = ":"

PenceIn = Literal["pounds", "pence"]
Outcome = Literal["add", "there", "refused"]


@dataclass(frozen=True)
class Line:
    """What would become of one row of the file."""

    # The line of the file the row begins on, from 1.
    line: int
    outcome: Outcome
    # Why it is not added, as a sentence. Empty for ``add``.
    message: str
    # The trade the row was read as. None when it never became one: the row could not
    # be read, its stock or portfolio was not found, or the pence question is open.
    new: NewTrade | None
    # The stock as the row writes it, cut to ``MAX_ECHO`` characters. Empty for a row
    # that could not be read. Text from a file: escape it as any other.
    symbol: str


@dataclass(frozen=True)
class Preview:
    """What bringing the rows in would do. Nothing of it is written yet."""

    # One for each row, in the order of the file.
    lines: list[Line]
    # How many lines have each outcome.
    adding: int
    there: int
    refused: int
    # The stocks of the lines that would be added: what ``after_import`` is for.
    instrument_ids: frozenset[int]
    # Whether the pence question is open: rows were refused for want of its answer.
    asks_pence: bool
    # The stocks (``XLON:VOD``) whose splits could not be fetched just now. Their rows
    # were judged on the splits that are stored.
    unsynced: list[str]
    # The stocks among the rows that are quoted in pence, answered or not: the ones the
    # pence question is about.
    in_pence: list[str]
    # Equal for two previews only when every row fared the same in both, and would be
    # written as the same trade. No secret.
    token: str


class Changed(TradeError):
    """What ``bring_in`` found is no longer what the preview showed. Nothing was written.

    ``line`` is the first line of the file that would now fare differently, and
    ``outcome`` how it would fare now. ``field`` is the field its refusal names when
    it is now refused, and ``id`` otherwise.
    """

    def __init__(self, line: int, outcome: Outcome, field: str) -> None:
        super().__init__(
            field,
            _(
                "Something has changed since this was shown: line {line} of the file "
                "would no longer fare as it says here. Nothing was brought in. "
                "Look at it again."
            ).format(line=line),
        )
        self.line = line
        self.outcome = outcome


class NotAsShown(TradeError):
    """The preview a person saw is not the one that would now be written. Nothing was.

    Raised by ``bring_in`` when the token the page sent back is not the token of the
    preview worked out again: the file, the choices or what is stored gave another
    result since.
    """

    def __init__(self) -> None:
        super().__init__(
            "id",
            _("Something has changed since this was shown. Nothing was brought in."),
        )


@dataclass(frozen=True)
class Readings:
    """How the dates and numbers of a file are to be read, for one matching of its columns."""

    # What to read the rows with. None while a question below is open.
    choices: Choices | None
    # What the columns that were matched allow: a reading that is not None may be
    # shown chosen already. Never one worked out from other columns.
    allowed: Guess
    # Whether the person must say how the dates, and how the numbers, are written.
    asks_date: bool
    asks_sign: bool


def readings(
    table: Table,
    mapping: dict[Field, int],
    *,
    date_form: DateForm | None = None,
    decimal_sign: DecimalSign | None = None,
) -> Readings:
    """The choices to read ``table`` with, from the columns the person matched and
    what they answered.

    ``date_form`` and ``decimal_sign`` are the person's own answers, None for one not
    given. An answer given is taken. One not given is filled in only when the cells of
    the columns in ``mapping`` can be read one way alone (decision 17); otherwise it
    is asked for, and ``choices`` is None until it is answered. The readings are
    always worked out from ``mapping`` as given: a reading that fitted other columns
    says nothing of these.

    Never raises. A mapping the reader cannot use is refused by ``read_rows``.
    """
    allowed = guess(table, mapping)
    dates = date_form or allowed.date_form
    sign = decimal_sign or allowed.decimal_sign
    choices = None if dates is None or sign is None else Choices(dict(mapping), dates, sign)
    return Readings(
        choices=choices, allowed=allowed, asks_date=dates is None, asks_sign=sign is None
    )


def pence_answer(table: Table, answered: PenceIn | None) -> PenceIn | None:
    """What to give ``preview`` as ``pence_in``.

    A file with exactly the columns stocker writes its own trades with has every price
    in pounds, whatever was answered: it is never asked about, and never divided
    (ruling 183). Any other file has what the person answered, and None asks.
    """
    return "pounds" if is_stockers_own(table) else answered


# --- the preview --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Name:
    """A stock as rows write it: a ticker alone, or with its exchange."""

    bare: bool
    # The ticker, or ``VENUE:TICKER`` with the venue in capitals.
    text: str


def _echo(cell: str) -> str:
    """A cell cut to what may be repeated, with nothing in it that moves the line."""
    shown = "".join(char if char.isprintable() else " " for char in cell)
    return shown[:MAX_ECHO]


def _name(row: TradeRow) -> _Name:
    if _SEPARATOR in row.symbol:
        written = row.symbol
    elif row.exchange:
        written = row.exchange + _SEPARATOR + row.symbol
    else:
        return _Name(bare=True, text=row.symbol)
    try:
        venue, ticker = parse_canonical(written)
    except ValueError:
        # Kept as written: it is refused where it is looked up, with nobody asked.
        return _Name(bare=False, text=written)
    return _Name(bare=False, text=venue + _SEPARATOR + ticker)


def _written(name: _Name) -> str:
    return _echo(name.text)


def _not_one(name: _Name, found: int) -> str:
    if found:
        return _(
            "More than one stored stock has the ticker {symbol}. "
            "Write it with its exchange, like XLON:VOD."
        ).format(symbol=_written(name))
    return _(
        "No stored stock has the ticker {symbol}. Write it with its exchange, like XLON:VOD."
    ).format(symbol=_written(name))


def _not_found(name: _Name, reason: Reason) -> str:
    """Why a stock written with its exchange could not be used, for a row of a file."""
    symbol = _written(name)
    if reason == "unwritten":
        return _(
            "{symbol} names no exchange stocker knows. "
            "Write the stock with its exchange, like XLON:VOD."
        ).format(symbol=symbol)
    if reason == "unknown":
        return _("No source in use knows {symbol}. Check how it is written.").format(symbol=symbol)
    if reason == "taken":
        return _(
            "{symbol} cannot be stored: another stored stock already has that name, "
            "in another currency."
        ).format(symbol=symbol)
    return _("{symbol} could not be looked up just now. Try again later.").format(symbol=symbol)


# A stock that was found, or the sentence that refuses its rows. None in between:
# written well, not stored, and still to be described.
_Found = Instrument | str | None


def _stored(data: DataLayer, names: Sequence[_Name]) -> dict[_Name, _Found]:
    """Each name's stored stock, with no source asked. For a worker thread."""
    found: dict[_Name, _Found] = {}
    with data.session_factory() as session:
        for name in names:
            if name.bare:
                having = session.scalars(
                    select(Instrument).where(Instrument.ticker == name.text).limit(2)
                ).all()
                found[name] = having[0] if len(having) == 1 else _not_one(name, len(having))
                continue
            try:
                ref = ref_for_canonical(session, name.text, data.registry, data.exchanges)
            except LookupError:
                found[name] = _not_found(name, "unwritten")
                continue
            found[name] = (
                session.get(Instrument, ref.instrument_id) if ref.instrument_id > 0 else None
            )
        session.expunge_all()
    return found


def _too_many(locale: str) -> CsvRefused:
    return CsvRefused(
        _(
            "This file names more than {most} different stocks. "
            "Bring it in as several files, each with fewer."
        ).format(most=format_number(Decimal(MAX_STOCKS), locale, 0))
    )


async def _stocks(
    data: DataLayer, rows: Sequence[TradeRow | RowRefused], locale: str
) -> dict[_Name, Instrument | str]:
    """The stock each name stands for, or the sentence that refuses its rows.

    Each name is looked up once. One that is not stored is described by a source, one
    at a time, each request waiting its turn at the router.
    """
    names = list(dict.fromkeys(_name(row) for row in rows if isinstance(row, TradeRow)))
    found = await asyncio.to_thread(_stored, data, names)
    stored = {stock.id for stock in found.values() if isinstance(stock, Instrument)}
    new = [name for name in names if found[name] is None]
    # Before any source is asked: a file too long in stocks costs no source a request.
    if len(stored) + len(new) > MAX_STOCKS:
        raise _too_many(locale)
    stocks: dict[_Name, Instrument | str] = {}
    for name in names:
        stock = found[name]
        if stock is None:
            try:
                stock = await stored_or_described(data, name.text)
            except StockNotFound as error:
                stock = _not_found(name, error.reason)
        stocks[name] = stock
    return stocks


def _drafted(
    data: DataLayer,
    rows: Sequence[TradeRow | RowRefused],
    stocks: dict[_Name, Instrument | str],
    portfolio_id: int,
    pence_in: PenceIn | None,
) -> list[Line]:
    """Each row as the trade it would be, or refused already. For a worker thread.

    The outcome of a line that has a trade is not settled here: ``add`` stands for
    "still to be judged".
    """
    lines: list[Line] = []
    portfolios: dict[str, int | None] = {}
    with data.session_factory() as session:
        for row in rows:
            if isinstance(row, RowRefused):
                lines.append(Line(row.line, "refused", row.message, None, ""))
                continue
            symbol = _echo(row.symbol)

            def refused(message: str, row: TradeRow = row, symbol: str = symbol) -> Line:
                return Line(row.line, "refused", message, None, symbol)

            stock = stocks[_name(row)]
            if isinstance(stock, str):
                lines.append(refused(stock))
                continue
            into: int | None = portfolio_id
            if row.portfolio is not None:
                if row.portfolio not in portfolios:
                    named = find_portfolio(session, row.portfolio)
                    portfolios[row.portfolio] = None if named is None else named.id
                into = portfolios[row.portfolio]
            if into is None:
                lines.append(
                    refused(
                        _(
                            "There is no portfolio called {name}. Make it first, or "
                            "bring this row into another."
                        ).format(name=_echo(row.portfolio or ""))
                    )
                )
                continue
            price = row.price
            if stock.quote_unit_scale == _PENCE_SCALE:
                if pence_in is None:
                    lines.append(refused(_("Say whether these prices are in pounds or pence.")))
                    continue
                if pence_in == "pence":
                    # Exactly: the digits two places down, none of them lost.
                    with maths():
                        price = price.scaleb(_PENCE_PLACES)
            new = NewTrade(
                portfolio_id=into,
                instrument_id=stock.id,
                side=row.side,
                trade_date=row.trade_date,
                quantity=row.quantity,
                price=price,
                fees=row.fees,
                fee_currency=row.fee_currency,
                paid_currency=row.paid_currency,
                paid_total=row.paid_total,
                fx_rate=row.fx_rate,
                note=row.note,
            )
            lines.append(Line(row.line, "add", "", new, symbol))
    return lines


def _called(stock: Instrument) -> str:
    """A stored stock as it is written: ``XLON:VOD``, or its ticker when it has no such name yet."""
    return stock.canonical_id or stock.ticker


async def _splits_fetched(data: DataLayer, stocks: Sequence[Instrument]) -> list[str]:
    """Fetch the splits of each stock, once, one after another. The ones it failed for.

    A stock whose splits were fetched within ``Settings.split_guard_minutes`` is not
    asked for again: a preview shown twice, or worked out again before the rows are
    written, costs its source nothing more.
    """
    fresh = timedelta(minutes=data.settings.split_guard_minutes)
    now = data.clock.now()
    unsynced: list[str] = []
    for stock in sorted(stocks, key=lambda each: each.id):
        if stock.kind not in SPLITTABLE:
            continue
        synced_at = data.splits.synced_at(stock.id)
        if synced_at is not None and now - synced_at <= fresh:
            continue
        try:
            synced = await after_trade.splits_synced(data, stock.id)
        except Exception as error:
            # Only the class: a database error's text repeats the row it could not write.
            logger.warning(
                "The splits of a stock in a file of trades could not be brought in (%s)",
                type(error).__name__,
            )
            synced = False
        if not synced:
            unsynced.append(_called(stock))
    return unsynced


_Key = tuple[int, int, Side, date, Decimal, Decimal]
# What else a trade says: its fees and their currency, the currency paid in, the
# total, the rate and the note.
_Rest = tuple[Decimal, str | None, str | None, Decimal | None, Decimal | None, str]


def _key_of(new: NewTrade) -> _Key:
    return (
        new.portfolio_id,
        new.instrument_id,
        new.side,
        new.trade_date,
        new.quantity,
        new.price,
    )


def _key_of_stored(row: Transaction) -> _Key:
    return (
        row.portfolio_id,
        row.instrument_id,
        row.side,
        row.trade_date,
        row.quantity,
        row.price,
    )


def _rest_of_stored(row: Transaction) -> _Rest:
    return (
        row.fees,
        row.fee_currency,
        row.paid_currency,
        row.paid_total,
        row.fx_rate,
        row.note,
    )


def _paired(session: Session, news: Sequence[NewTrade]) -> list[bool | None]:
    """Each trade set against a stored trade it is equal to, or against none. In the
    order given: True for one paired with a stored trade that is the same in
    everything, False for one paired with a stored trade equal only in the six things
    of decision 18, None for one that no stored trade is left for.

    A stored trade is paired once. The rows that are the same in everything take
    theirs first, wherever they stand in the file, and only then the rest, in the
    order of the file. So of two rows equal to one stored trade, the one that says
    exactly what is stored is the one left out, and the one that says something else
    (other fees, another note) is the one that comes in: what the file says is then
    what is stored. Reads the database; writes nothing.
    """
    quotes: dict[int, str | None] = {}
    for instrument_id in sorted({new.instrument_id for new in news}):
        stock = session.get(Instrument, instrument_id)
        quotes[instrument_id] = None if stock is None else stock.quote_currency
    stored: dict[_Key, list[_Rest]] = {}
    for portfolio_id, instrument_id in sorted({(n.portfolio_id, n.instrument_id) for n in news}):
        for row in trades_of(session, portfolio_id, instrument_id):
            stored.setdefault(_key_of_stored(row), []).append(_rest_of_stored(row))
    paired: list[bool | None] = [None] * len(news)
    for index, new in enumerate(news):
        quote = quotes[new.instrument_id]
        # An empty currency is the stock's own, as it is stored.
        rest: _Rest = (
            new.fees,
            new.fee_currency or quote,
            new.paid_currency or quote,
            new.paid_total,
            new.fx_rate,
            new.note,
        )
        left = stored.get(_key_of(new), [])
        if rest in left:
            left.remove(rest)
            paired[index] = True
    for index, new in enumerate(news):
        left = stored.get(_key_of(new), [])
        if paired[index] is None and left:
            left.pop()
            paired[index] = False
    return paired


def _judged(
    session: Session, news: Sequence[NewTrade], *, now: datetime, locale: str
) -> list[tuple[Outcome, str, str]]:
    """What becomes of each trade against what is stored now: its outcome, the sentence
    for one not added and the field a refusal names. In the order given. Writes nothing.

    Steps 5 and 6 of the preview, and what ``bring_in`` holds the preview to.
    """
    there = [pairing is not None for pairing in _paired(session, news)]
    rest = [new for new, is_there in zip(news, there, strict=True) if not is_there]
    refusals = iter(check_trades(session, rest, now=now, locale=locale))
    judged: list[tuple[Outcome, str, str]] = []
    for is_there in there:
        if is_there:
            judged.append(("there", _("This trade is already there."), ""))
            continue
        refusal = next(refusals)
        if refusal is None:
            judged.append(("add", "", ""))
        else:
            judged.append(("refused", refusal.message, refusal.field))
    return judged


def _settled(data: DataLayer, drafts: Sequence[Line], locale: str) -> list[Line]:
    """The drafted lines with the outcome of each that has a trade. For a worker thread."""
    with data.session_factory() as session:
        judged = iter(
            _judged(
                session,
                [line.new for line in drafts if line.new is not None],
                now=data.clock.now(),
                locale=locale,
            )
        )
        lines: list[Line] = []
        for line in drafts:
            if line.new is None:
                lines.append(line)
                continue
            outcome, message, _field = next(judged)
            lines.append(Line(line.line, outcome, message, line.new, line.symbol))
    return lines


def _token(lines: Sequence[Line]) -> str:
    """A digest of how every row fared and the trade it would be written as."""
    digest = hashlib.sha256()
    for line in lines:
        trade = "" if line.new is None else "\x1f".join(str(value) for value in astuple(line.new))
        digest.update(f"{line.line}\x1f{line.outcome}\x1f{trade}\x1e".encode())
    return digest.hexdigest()


async def preview(
    data: DataLayer,
    rows: Sequence[TradeRow | RowRefused],
    *,
    portfolio_id: int,
    pence_in: PenceIn | None,
    locale: str,
) -> Preview:
    """What bringing ``rows`` in would do, row by row. No trade is written.

    ``portfolio_id`` is where a row goes that names no portfolio of its own.
    ``pence_in`` is the answer to "are the prices of the stocks quoted in pence
    written in pounds or in pence": None when it has not been given, and then
    ``asks_pence`` says whether it is needed (``pence_answer`` answers it for a file
    of stocker's own). ``locale`` is the one the numbers in a refusal are written for.

    It may store stocks that are new and, through a sync of each stock's splits, what
    any sync stores and does. It asks a source for one description of each stock that
    is not stored and one set of splits a stock, each in its turn at the router.

    Raises ``CsvRefused`` for a file that names more than ``MAX_STOCKS`` stocks,
    before any source is asked.
    """
    stocks = await _stocks(data, rows, locale)
    drafts = await asyncio.to_thread(_drafted, data, rows, stocks, portfolio_id, pence_in)
    traded = {line.new.instrument_id for line in drafts if line.new is not None}
    found = {stock.id: stock for stock in stocks.values() if isinstance(stock, Instrument)}
    unsynced = await _splits_fetched(data, [found[instrument_id] for instrument_id in traded])
    lines = await asyncio.to_thread(_settled, data, drafts, locale)

    in_pence = {
        _called(stock)
        for stock in stocks.values()
        if isinstance(stock, Instrument) and stock.quote_unit_scale == _PENCE_SCALE
    }
    count = Counter(line.outcome for line in lines)
    return Preview(
        lines=lines,
        adding=count["add"],
        there=count["there"],
        refused=count["refused"],
        instrument_ids=frozenset(
            line.new.instrument_id
            for line in lines
            if line.new is not None and line.outcome == "add"
        ),
        asks_pence=pence_in is None and bool(in_pence),
        unsynced=unsynced,
        in_pence=sorted(in_pence),
        token=_token(lines),
    )


def differing(session: Session, shown: Preview) -> frozenset[int]:
    """The lines of ``shown`` that are "already there" and yet not as the stored trade
    is: their fees, what was paid or their note differ. By the line of the file.

    A row is left out for being equal to a stored trade in six things (decision 18).
    What else it says is not written, and the person is told so beside the row. Each
    such row is set against a stored trade of its own, as ``_paired`` pairs them: one
    that is the same in everything first. Reads the database; writes nothing.
    """
    there = [line for line in shown.lines if line.outcome == "there" and line.new is not None]
    paired = _paired(session, [line.new for line in there if line.new is not None])
    return frozenset(
        line.line for line, pairing in zip(there, paired, strict=True) if pairing is not True
    )


def bring_in(
    session: Session,
    shown: Preview,
    *,
    now: datetime,
    locale: str,
    token: str | None = None,
) -> list[Transaction]:
    """Write every line of ``shown`` marked ``add``, or nothing. The rows stored, in
    the order of the file.

    ``token`` is the token of the preview the person saw, when ``shown`` was worked
    out again since (a page does, between showing and writing). If it is not
    ``shown.token``, ``NotAsShown`` is raised with nothing written: what would be
    written is not what was seen.

    For the caller's write transaction (``pages.writing``, off the event loop), which
    holds the write lock: every row that became a trade is judged again here against
    what is stored now, and if one would fare differently from what was shown, added
    where it was not or not where it was, ``Changed`` is raised with nothing written.
    So what is written is what was shown, also when a trade was typed, or the same
    file sent, since. No source is asked for anything, and no alert is written.
    """
    if token is not None and token != shown.token:
        raise NotAsShown
    judged = [line for line in shown.lines if line.new is not None]
    again = _judged(
        session,
        [line.new for line in judged if line.new is not None],
        now=now,
        locale=locale,
    )
    for line, (outcome, _message, field) in zip(judged, again, strict=True):
        if outcome != line.outcome:
            raise Changed(line.line, outcome, field or "id")
    adding = [line.new for line in judged if line.new is not None and line.outcome == "add"]
    return add_trades(session, adding, now=now, locale=locale)
