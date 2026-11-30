"""Trades brought in from a CSV file, in three steps on one address.

1. **The file.** It is sent with the portfolio its trades go into. Its size is judged
   before it is read (411 with no length, 413 over the limit), and it must read as a
   table at all.
2. **The columns.** Which column holds what, how the dates and the numbers are
   written and, for shares quoted in pence, whether their prices are in pounds or in
   pence. Each is chosen already only where the file allows one reading.
3. **The preview.** What every row would become: added, left out because that trade
   is already there, or refused, and why. Only then is anything written.

Then what came in, on a page of its own. Bringing a file in is answered with that
page's address and not with the page: a reload of it is a GET, and sends nothing
again. What it says is kept in ``web/results.py``, as counts and nothing of the file.

**Where the file is kept between the steps.** As a file of its own in the data folder,
``imports/<32 hex>.csv``, readable by its owner alone, and that random name is all a
page carries of it. Not in a hidden field: a file of 2 MB would go back and forth with
every step, and a form field is not read that long. Not in the memory of the process:
it would be lost at a restart and nothing would bound it. Not in a session: stocker
has none unless a password is set. The file is removed once its trades are in, when
the person starts again, when it is ``STAGED_FOR`` old (looked for at the start of
stocker and at every upload), and when more than ``MAX_STAGED`` are kept, the oldest
first.

**What is written is what was shown.** Nothing of a preview is sent back to be
written. When the person confirms, the kept file is read again with the same choices,
the preview is worked out again, and its token must be the one the page was shown
with; ``trade_import.bring_in`` then judges every row once more under the write lock.
If anything differs, nothing is written and the preview as it now is takes the page.

**A reading belongs to the columns it was worked out for.** A browser sends a choice
that was made for the person exactly as it sends one they made. So each form says
which matching of columns its choices were shown for, and a choice sent with another
matching is not taken: the file is read again for the new columns, and what it leaves
open is asked.

Nothing a file holds is trusted. Every cell shown is escaped and cut short. No alert
is written, armed or edited here.
"""

import asyncio
import logging
import os
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, get_args
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from starlette.exceptions import HTTPException as RefusedUnread

from stocker import after_trade
from stocker.data_dir import PRIVATE_DIR_MODE, create_private_file
from stocker.db.models import Instrument, Transaction
from stocker.domain.lots import Side
from stocker.i18n import _, format_date, format_money, format_number, ngettext
from stocker.services import csv_reader, trade_import
from stocker.services.csv_reader import (
    FIELDS,
    NUMBER_FIELDS,
    REQUIRED,
    CsvRefused,
    DateForm,
    DecimalSign,
    Field,
    RowRefused,
    Table,
    TradeRow,
)
from stocker.services.portfolios import list_portfolios
from stocker.services.trade_import import PenceIn, Preview, Readings
from stocker.services.trades import TradeError
from stocker.web import figures, uploads
from stocker.web.pages import data_of, is_htmx, locale_of, render, see_other, writing
from stocker.web.results import Results

logger = logging.getLogger(__name__)

router = APIRouter()

IMPORT_PATH = "/import"
# Where what came in is said: this, then the id its result is kept under.
DONE_PATH = IMPORT_PATH + "/done"
SAMPLE_PATH = "/static/sample-trades.csv"
# The field of the first form the file is sent in.
FILE_FIELD = "file"
# The folder of the data folder the files are kept in between the steps.
IMPORTS = "imports"
# How long a file that was sent and never brought in is kept.
STAGED_FOR = timedelta(hours=24)
# The most files kept at once. One more, and the oldest goes: nothing sent here over
# and over can fill the disk.
MAX_STAGED = 20
# The name of a kept file is its id: 32 hex characters, as ``secrets.token_hex`` writes.
_UPLOAD_ID = re.compile(r"[0-9a-f]{32}", re.ASCII)
_KEPT_NAME = re.compile(r"[0-9a-f]{32}\.csv", re.ASCII)
_MEGABYTE = 1_048_576
# How the second and third forms are sent, and the most of one that is read: thirteen
# short choices and a handful of words.
_FORM = "application/x-www-form-urlencoded"
_MAX_FORM = 32 * 1024
_MAX_FIELDS = 32
# The most of a cell of the file that is shown, and of a note.
MAX_SHOWN = trade_import.MAX_ECHO
MAX_NOTE_SHOWN = 80
# The rows of the file shown above the choices, as the file has them.
SAMPLE_ROWS = 3
_CUT = "…"
# The name of the field a column is chosen in.
_COLUMN = "col_"


# --- the file, kept between the steps ----------------------------------------------------


def _folder(data_dir: Path) -> Path:
    """The folder the files are kept in, made for its owner alone if it is missing."""
    folder = data_dir / IMPORTS
    try:
        folder.mkdir(mode=PRIVATE_DIR_MODE)
    except FileExistsError:
        return folder
    folder.chmod(PRIVATE_DIR_MODE)
    return folder


def _kept(data_dir: Path) -> list[tuple[float, Path]]:
    """The files stocker keeps here, with when each was written, the oldest first.

    Only a file with a name stocker gives one: anything else was put there by a
    person, and is theirs.
    """
    found: list[tuple[float, Path]] = []
    try:
        names = list((data_dir / IMPORTS).iterdir())
    except OSError:
        return []
    for one in names:
        try:
            if _KEPT_NAME.fullmatch(one.name) is None or one.is_symlink() or not one.is_file():
                continue
            found.append((one.stat().st_mtime, one))
        except OSError:
            continue
    return sorted(found)


def clear_stale(data_dir: Path, now: datetime, *, room_for: int = 0) -> int:
    """Remove the kept files older than ``STAGED_FOR``, and the oldest of the rest
    until ``room_for`` more would fit under ``MAX_STAGED``. How many went. Never raises.
    """
    oldest_kept = (now - STAGED_FOR).timestamp()
    kept = _kept(data_dir)
    going = [path for written, path in kept if written < oldest_kept]
    young = [path for written, path in kept if written >= oldest_kept]
    over = len(young) + room_for - MAX_STAGED
    if over > 0:
        going += young[:over]
    removed = 0
    for path in going:
        try:
            path.unlink(missing_ok=True)
            removed += 1
        except OSError as error:
            logger.warning("A file of trades could not be removed (%s)", type(error).__name__)
    return removed


def keep(data_dir: Path, raw: bytes, now: datetime) -> str:
    """Keep ``raw`` for the next step, and answer the id it is kept under.

    What was left too long goes first. For a worker thread.
    """
    clear_stale(data_dir, now, room_for=1)
    folder = _folder(data_dir)
    upload_id = secrets.token_hex(16)
    path = folder / f"{upload_id}.csv"
    create_private_file(path)
    path.write_bytes(raw)
    # Written at the clock's time, which is what its age is counted from.
    os.utime(path, (now.timestamp(), now.timestamp()))
    return upload_id


def _path(data_dir: Path, upload_id: str) -> Path:
    """Where the file with this id is kept. A 404 for what is no id, before any file
    is looked for: the id is part of a path."""
    if _UPLOAD_ID.fullmatch(upload_id) is None:
        raise HTTPException(status_code=404)
    return data_dir / IMPORTS / f"{upload_id}.csv"


def _read_kept(data_dir: Path, upload_id: str) -> bytes:
    """The kept file. A 404 when it is not there: brought in already, or removed."""
    path = _path(data_dir, upload_id)
    try:
        if path.is_symlink():
            raise HTTPException(status_code=404)
        return path.read_bytes()
    except OSError:
        raise HTTPException(status_code=404) from None


def remove(data_dir: Path, upload_id: str) -> None:
    """Remove the kept file, if it is there. Never raises but the 404 for no id."""
    path = _path(data_dir, upload_id)
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        logger.warning("A file of trades could not be removed (%s)", type(error).__name__)


# --- what a form sent --------------------------------------------------------------------


@dataclass(frozen=True)
class Typed:
    """What the second or third form sent, as text. Nothing of it is trusted."""

    portfolio_id: str = ""
    # The column chosen for each field: its number in the file, or "" for none.
    columns: dict[Field, str] = field(default_factory=dict)
    date_form: str = ""
    decimal_sign: str = ""
    pence_in: str = ""
    # The matching of columns the choices above were shown for.
    shown_for: str = ""
    token: str = ""
    # Asked to go back to the columns.
    again: str = ""


async def _typed(request: Request) -> Typed:
    """Read the form here: only a form as a browser sends this one, no more of it than
    its choices come to, and of a field sent twice neither value.

    FastAPI is not asked to read the fields, so it has nothing to refuse and nothing
    to repeat.
    """
    kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if kind != _FORM:
        return Typed()
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_FORM:
            return Typed()
    try:
        sent = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=_MAX_FIELDS)
    except ValueError:
        return Typed()

    def once(name: str) -> str:
        values = sent.get(name, ())
        return values[0] if len(values) == 1 else ""

    return Typed(
        portfolio_id=once("portfolio_id"),
        columns={each: once(_COLUMN + each) for each in FIELDS},
        date_form=once("date_form"),
        decimal_sign=once("decimal_sign"),
        pence_in=once("pence_in"),
        shown_for=once("shown_for"),
        token=once("token"),
        again=once("again"),
    )


def _matching(mapping: dict[Field, int]) -> str:
    """A matching of columns as one word, to tell one from another."""
    return ",".join(f"{each}={mapping[each]}" for each in FIELDS if each in mapping)


def _labels() -> dict[Field, str]:
    return {
        "symbol": _("Stock"),
        "exchange": _("Exchange"),
        "date": _("Date"),
        "side": _("Bought, sold or received"),
        "quantity": _("Quantity"),
        "price": _("Price per share"),
        "fees": _("Fees"),
        "fee_currency": _("Currency of the fees"),
        "paid_currency": _("Currency paid in"),
        "paid_total": _("Total paid or received"),
        "fx_rate": _("Exchange rate"),
        "note": _("Note"),
        "portfolio": _("Portfolio"),
    }


def _hints() -> dict[Field, str]:
    return {
        "symbol": _(
            "The ticker with its exchange, like XLON:VOD. A ticker alone is taken "
            "when exactly one stock stored here has it."
        ),
        "exchange": _("Only when the stock column holds the ticker alone."),
        "side": _("Without it, every row is a buy, and a row with a quantity below zero a sell."),
        "portfolio": _(
            "Without it, and for a row that leaves it empty, the portfolio chosen above."
        ),
    }


def _needed() -> dict[Field, str]:
    return {
        "symbol": _("Choose the column that names the stock."),
        "date": _("Choose the column that holds the date."),
        "quantity": _("Choose the column that holds the quantity."),
        "price": _("Choose the column that holds the price."),
    }


def _cut(cell: str, most: int = MAX_SHOWN) -> str:
    """A cell as it is shown: nothing in it that moves the line, and no longer than ``most``."""
    shown = "".join(char if char.isprintable() else " " for char in cell)
    return shown if len(shown) <= most else shown[:most] + _CUT


@dataclass(frozen=True)
class Asked:
    """The second form, judged: what to read the file with, or what is still wanting."""

    portfolio_id: int | None
    mapping: dict[Field, int]
    read: Readings
    # The person's own answers, each None when not given for these columns.
    pence_in: PenceIn | None
    # What is wrong, by the name of the field it is said beside.
    errors: dict[str, str]

    own_date: DateForm | None = None
    own_sign: DecimalSign | None = None

    @property
    def date_form(self) -> str:
        """How the dates are written, to show chosen: the person's own answer for
        these columns, or else the one reading these columns allow. "" for neither."""
        return self.own_date or self.read.allowed.date_form or ""

    @property
    def decimal_sign(self) -> str:
        """How the numbers are written, to show chosen, by the same rule."""
        return self.own_sign or self.read.allowed.decimal_sign or ""


def _one_of(sent: str, words: tuple[str, ...]) -> Any:
    return next((word for word in words if word == sent), None)


def _asked(table: Table, typed: Typed, portfolios: list[tuple[int, str]]) -> Asked:
    """Judge the choices of a form against the file they are about."""
    errors: dict[str, str] = {}
    portfolio_id = next(
        (number for number, _name in portfolios if str(number) == typed.portfolio_id), None
    )
    if portfolio_id is None:
        errors["portfolio_id"] = _("Choose the portfolio these trades go into.")

    mapping: dict[Field, int] = {}
    taken: set[int] = set()
    for each in FIELDS:
        sent = typed.columns.get(each, "")
        if not sent:
            continue
        known = sent.isascii() and sent.isdigit() and len(sent) <= 3
        if not known or int(sent) >= len(table.header):
            errors[_COLUMN + each] = _("Choose one of the columns of this file.")
            continue
        if int(sent) in taken:
            errors[_COLUMN + each] = _(
                "That column is already chosen above for something else. "
                "A column is read as one thing only."
            )
            continue
        taken.add(int(sent))
        mapping[each] = int(sent)
    for each, sentence in _needed().items():
        if each not in mapping and _COLUMN + each not in errors:
            errors[_COLUMN + each] = sentence

    # A choice counts only when it was shown for these very columns: one that was
    # chosen for the person under another matching says nothing of this one.
    same = typed.shown_for == _matching(mapping)
    own_date: DateForm | None = _one_of(typed.date_form, get_args(DateForm)) if same else None
    own_sign: DecimalSign | None = (
        _one_of(typed.decimal_sign, get_args(DecimalSign)) if same else None
    )
    pence_in: PenceIn | None = _one_of(typed.pence_in, get_args(PenceIn)) if same else None
    read = trade_import.readings(table, mapping, date_form=own_date, decimal_sign=own_sign)
    if read.asks_date and "date" in mapping:
        errors["date_form"] = _("Choose how the dates are written.")
    if read.asks_sign and any(each in mapping for each in NUMBER_FIELDS):
        errors["decimal_sign"] = _("Choose how the numbers are written.")
    return Asked(portfolio_id, mapping, read, pence_in, errors, own_date, own_sign)


# --- the pages ---------------------------------------------------------------------------


def _portfolios(request: Request) -> list[tuple[int, str]]:
    """The portfolios, by number and name. For a worker thread."""
    with request.app.state.session_factory() as session:
        return [(row.id, row.name) for row in list_portfolios(session)]


def _page(request: Request, status_code: int = 200, **context: Any) -> HTMLResponse:
    return render(request, "import.html", status_code, section="holdings", **context)


def _megabytes(request: Request) -> str:
    return format_number(Decimal(uploads.MAX_CSV_BYTES // _MEGABYTE), locale_of(request), 0)


def _file_step(
    request: Request,
    portfolios: list[tuple[int, str]],
    status_code: int = 200,
    *,
    chosen: str = "",
    errors: dict[str, str] | None = None,
) -> HTMLResponse:
    locale = locale_of(request)
    return _page(
        request,
        status_code,
        step="file",
        portfolios=portfolios,
        chosen=chosen,
        errors=errors or {},
        limits=_(
            "A file of {megabytes} MB at most, with {rows} rows, {columns} columns "
            "and {stocks} different stocks at most."
        ).format(
            megabytes=_megabytes(request),
            rows=format_number(Decimal(csv_reader.MAX_ROWS), locale, 0),
            columns=format_number(Decimal(csv_reader.MAX_COLUMNS), locale, 0),
            stocks=format_number(Decimal(trade_import.MAX_STOCKS), locale, 0),
        ),
        sample=SAMPLE_PATH,
    )


def _columns_step(
    request: Request,
    upload_id: str,
    table: Table,
    portfolios: list[tuple[int, str]],
    status_code: int = 200,
    *,
    portfolio_id: str,
    columns: dict[Field, str],
    shown_for: str,
    date_form: str,
    decimal_sign: str,
    pence_in: str = "",
    in_pence: list[str] | None = None,
    errors: dict[str, str] | None = None,
    refused: str = "",
) -> HTMLResponse:
    labels, hints = _labels(), _hints()
    return _page(
        request,
        status_code,
        step="columns",
        upload_id=upload_id,
        portfolios=portfolios,
        portfolio_id=portfolio_id,
        header=[_cut(cell) for cell in table.header],
        sample=[
            [_cut(cell) for cell in row[: len(table.header)]] for row in table.rows[:SAMPLE_ROWS]
        ],
        fields=[
            {
                "name": _COLUMN + each,
                "label": labels[each],
                "hint": hints.get(each, ""),
                "needed": each in REQUIRED,
                "chosen": columns.get(each, ""),
            }
            for each in FIELDS
        ],
        shown_for=shown_for,
        date_form=date_form,
        decimal_sign=decimal_sign,
        pence_in=pence_in,
        in_pence=in_pence or [],
        errors=errors or {},
        refused=refused,
    )


def _columns_as_asked(
    request: Request,
    upload_id: str,
    table: Table,
    portfolios: list[tuple[int, str]],
    typed: Typed,
    asked: Asked,
    status_code: int = 422,
    *,
    in_pence: list[str] | None = None,
    errors: dict[str, str] | None = None,
    refused: str = "",
) -> HTMLResponse:
    """The columns again, as they were sent: what is wrong said beside it."""
    return _columns_step(
        request,
        upload_id,
        table,
        portfolios,
        status_code,
        portfolio_id=typed.portfolio_id,
        columns=typed.columns,
        # The choices shown now are for the columns as they now are.
        shown_for=_matching(asked.mapping),
        date_form=asked.date_form,
        decimal_sign=asked.decimal_sign,
        pence_in=asked.pence_in or "",
        in_pence=in_pence,
        errors=asked.errors if errors is None else errors,
        refused=refused,
    )


def _what(side: Side) -> str:
    if side == "buy":
        return _("Bought")
    if side == "sell":
        return _("Sold")
    return _("Received")


@dataclass(frozen=True)
class _Looked:
    """What the preview's page needs of the database."""

    stocks: dict[int, Instrument]
    portfolios: dict[int, str]
    differing: frozenset[int]


def _looked_up(request: Request, shown: Preview) -> _Looked:
    """For a worker thread: it reads the database."""
    wanted = {line.new.instrument_id for line in shown.lines if line.new is not None}
    with request.app.state.session_factory() as session:
        stocks = {}
        for instrument_id in sorted(wanted):
            stock = session.get(Instrument, instrument_id)
            if stock is not None:
                stocks[instrument_id] = stock
        names = {row.id: row.name for row in list_portfolios(session)}
        differing = trade_import.differing(session, shown)
        session.expunge_all()
    return _Looked(stocks, names, differing)


def _added_rows(shown: Preview, looked: _Looked, locale: str) -> list[dict[str, Any]]:
    """The rows that will be added, each written as the trades table writes a trade."""
    rows = []
    for line in shown.lines:
        new = line.new
        if line.outcome != "add" or new is None:
            continue
        stock = looked.stocks.get(new.instrument_id)
        if stock is None:
            continue
        quote = stock.quote_currency
        paid = new.paid_currency or quote
        rows.append(
            {
                "line": line.line,
                "date": format_date(new.trade_date, locale),
                "symbol": line.symbol,
                "name": _cut(stock.name),
                "portfolio": looked.portfolios.get(new.portfolio_id, ""),
                "what": _what(new.side),
                "quantity": figures.quantity(new.quantity, locale=locale),
                # In full, as the trades table has a price that was typed: a share
                # quoted in pence in pence.
                "price": figures.per_share(
                    new.price, quote, unit_scale=stock.quote_unit_scale, locale=locale
                )[1],
                "fees": (
                    format_money(new.fees, new.fee_currency or quote, locale) if new.fees else ""
                ),
                "paid": (
                    "" if new.paid_total is None else format_money(new.paid_total, paid, locale)
                ),
                "rate": (
                    ""
                    if new.fx_rate is None
                    else _("at 1 {quote} = {rate} {paid}").format(
                        quote=quote, rate=format_number(new.fx_rate, locale), paid=paid
                    )
                ),
                "note": _cut(new.note, MAX_NOTE_SHOWN),
            }
        )
    return rows


def _left_rows(
    shown: Preview,
    looked: _Looked,
    table: Table,
    mapping: dict[Field, int],
    rows: list[TradeRow | RowRefused],
) -> list[dict[str, Any]]:
    """The rows that will not be added, each with its line and why."""
    column = {
        row.line: _cut(table.header[mapping[row.field]])
        for row in rows
        if isinstance(row, RowRefused) and row.field is not None and row.field in mapping
    }
    left = []
    for line in shown.lines:
        if line.outcome == "add":
            continue
        left.append(
            {
                "line": line.line,
                "symbol": line.symbol,
                "why": line.message,
                "column": column.get(line.line, ""),
                "there": line.outcome == "there",
                "differs": line.line in looked.differing,
            }
        )
    return left


def _whole(count: int, locale: str) -> str:
    """A count as the locale writes it. The count itself chooses the plural."""
    return format_number(Decimal(count), locale, 0)


def _counts(shown: Preview, locale: str) -> list[str]:
    return [
        ngettext(
            "{count} trade will be added.", "{count} trades will be added.", shown.adding
        ).format(count=_whole(shown.adding, locale)),
        ngettext(
            "{count} is already there, and is left as it is.",
            "{count} are already there, and are left as they are.",
            shown.there,
        ).format(count=_whole(shown.there, locale)),
        ngettext(
            "{count} cannot be brought in, and is left out.",
            "{count} cannot be brought in, and are left out.",
            shown.refused,
        ).format(count=_whole(shown.refused, locale)),
    ]


@dataclass(frozen=True)
class Brought:
    """What bringing a file in did, counted: all that is kept of it for its page."""

    added: int
    there: int
    refused: int


def done_sentences(brought: Brought, locale: str) -> list[str]:
    """What came in, then what was left and why: a sentence for each there is one of."""
    said = [
        ngettext(
            "{count} trade was brought in.", "{count} trades were brought in.", brought.added
        ).format(count=_whole(brought.added, locale))
    ]
    if brought.there:
        said.append(
            ngettext(
                "{count} row was already there, and was left as it is.",
                "{count} rows were already there, and were left as they are.",
                brought.there,
            ).format(count=_whole(brought.there, locale))
        )
    if brought.refused:
        said.append(
            ngettext(
                "{count} row could not be brought in, and was left out.",
                "{count} rows could not be brought in, and were left out.",
                brought.refused,
            ).format(count=_whole(brought.refused, locale))
        )
    return said


def _preview_step(
    request: Request,
    upload_id: str,
    table: Table,
    asked: Asked,
    rows: list[TradeRow | RowRefused],
    shown: Preview,
    looked: _Looked,
    status_code: int = 200,
    *,
    changed: str = "",
) -> HTMLResponse:
    locale = locale_of(request)
    choices = asked.read.choices
    assert choices is not None and asked.portfolio_id is not None
    own = csv_reader.is_stockers_own(table)
    return _page(
        request,
        status_code,
        step="preview",
        upload_id=upload_id,
        counts=_counts(shown, locale),
        adding=shown.adding,
        bring=ngettext("Bring in {count} trade", "Bring in {count} trades", shown.adding).format(
            count=_whole(shown.adding, locale)
        ),
        unsynced=shown.unsynced,
        in_pence=shown.in_pence,
        pence_read=("own" if own else asked.pence_in) if shown.in_pence else "",
        left=_left_rows(shown, looked, table, asked.mapping, rows),
        added=_added_rows(shown, looked, locale),
        portfolio=looked.portfolios.get(asked.portfolio_id, ""),
        changed=changed,
        # What the third form sends back: the choices, never the rows.
        kept={
            "portfolio_id": str(asked.portfolio_id),
            **{_COLUMN + each: str(index) for each, index in asked.mapping.items()},
            "date_form": choices.date_form,
            "decimal_sign": choices.decimal_sign,
            "pence_in": asked.pence_in or "",
            "shown_for": _matching(asked.mapping),
        },
        token=shown.token,
    )


# --- the routes --------------------------------------------------------------------------


@router.get(IMPORT_PATH)
def file_step(request: Request, portfolio: str = "") -> Response:
    """The first step: the file, and the portfolio its trades go into."""
    return _file_step(request, _portfolios(request), chosen=portfolio)


@router.post(IMPORT_PATH)
async def take_file(request: Request) -> Response:
    """Take the file, keep it, and answer with the second step: its columns.

    No ``File()`` and no ``Form()`` parameter: the size is judged before the body is
    read. A file that cannot be read as a table is refused with the reader's
    sentence, 422, and nothing of it is kept.
    """
    state = request.app.state
    try:
        raw, form = await uploads.read_upload(
            request, field=FILE_FIELD, limit=uploads.MAX_CSV_BYTES
        )
    except RefusedUnread as refused:
        if refused.status_code != 413:
            raise
        too_large = _(
            "That file is too large: a CSV of trades can be {megabytes} MB at most. "
            "Nothing was kept."
        ).format(megabytes=_megabytes(request))
        portfolios = await asyncio.to_thread(_portfolios, request)
        return _file_step(request, portfolios, 413, errors={"file": too_large})
    sent = form.get("portfolio_id")
    chosen = sent if isinstance(sent, str) else ""
    portfolios = await asyncio.to_thread(_portfolios, request)
    errors: dict[str, str] = {}
    if not any(str(number) == chosen for number, _name in portfolios):
        errors["portfolio_id"] = _("Choose the portfolio these trades go into.")
    table: Table | None = None
    if not raw:
        errors["file"] = _("Choose a file first: a CSV of trades.")
    else:
        try:
            table = await asyncio.to_thread(csv_reader.read_table, raw)
        except CsvRefused as refused:
            errors["file"] = refused.message
    if errors or table is None:
        return _file_step(request, portfolios, 422, chosen=chosen, errors=errors)
    upload_id = await asyncio.to_thread(keep, state.settings.data_dir, raw, state.clock.now())
    # As the header's words have it. The readings are of those columns, and are shown
    # chosen only where the file allows one alone.
    mapping = csv_reader.guess(table).mapping
    allowed = csv_reader.guess(table, mapping)
    return _columns_step(
        request,
        upload_id,
        table,
        portfolios,
        portfolio_id=chosen,
        columns={each: str(index) for each, index in mapping.items()},
        shown_for=_matching(mapping),
        date_form=allowed.date_form or "",
        decimal_sign=allowed.decimal_sign or "",
    )


@dataclass(frozen=True)
class _Worked:
    """A preview worked out from the kept file and a form's choices."""

    table: Table
    asked: Asked
    rows: list[TradeRow | RowRefused]
    shown: Preview


async def _worked(
    request: Request, upload_id: str, typed: Typed
) -> tuple[_Worked | None, Response | None]:
    """The preview for the kept file read with what the form chose, or the page that
    says why there is none yet: the columns again, with what is wanting beside it.

    On the event loop: a preview asks sources, each in its turn. It writes no trade.
    """
    state = request.app.state
    raw = await asyncio.to_thread(_read_kept, state.settings.data_dir, upload_id)
    portfolios = await asyncio.to_thread(_portfolios, request)
    try:
        table = await asyncio.to_thread(csv_reader.read_table, raw)
    except CsvRefused:
        # It was read when it was taken: what is kept is no longer that file.
        raise HTTPException(status_code=404) from None
    asked = _asked(table, typed, portfolios)

    def again(status_code: int = 422, **said: Any) -> Response:
        return _columns_as_asked(
            request, upload_id, table, portfolios, typed, asked, status_code, **said
        )

    if asked.errors or asked.read.choices is None or asked.portfolio_id is None:
        return None, again()
    locale = locale_of(request)
    try:
        rows = await asyncio.to_thread(csv_reader.read_rows, table, asked.read.choices)
        shown = await trade_import.preview(
            data_of(request),
            rows,
            portfolio_id=asked.portfolio_id,
            pence_in=trade_import.pence_answer(table, asked.pence_in),
            locale=locale,
        )
    except CsvRefused as refused:
        return None, again(refused=refused.message)
    if typed.again and not typed.token:
        # Asked for by the preview's own button: nothing is wrong with what was chosen.
        # The pence question is on the page again whenever the file has a row it is
        # about, with what was answered, so that the answer can be seen and changed. A
        # file of stocker's own is never asked: its prices are in pounds (ruling 183).
        own = csv_reader.is_stockers_own(table)
        return None, again(200, in_pence=[] if own else shown.in_pence)
    if shown.asks_pence:
        # Nothing judged is shown until it is answered (ruling 166).
        return None, again(
            in_pence=shown.in_pence,
            errors={"pence_in": _("Say whether these prices are in pounds or pence.")},
        )
    return _Worked(table, asked, rows, shown), None


@router.post(IMPORT_PATH + "/{upload_id}/preview")
async def preview_step(request: Request, upload_id: str) -> Response:
    """The third step: what every row of the kept file would become. Writes no trade.

    What is wanting is answered with the second step again, 422, the sentence beside
    the choice.
    """
    _path(request.app.state.settings.data_dir, upload_id)
    typed = await _typed(request)
    worked, answer = await _worked(request, upload_id, typed)
    if worked is None:
        assert answer is not None
        return answer
    looked = await asyncio.to_thread(_looked_up, request, worked.shown)
    return _preview_step(
        request, upload_id, worked.table, worked.asked, worked.rows, worked.shown, looked
    )


@router.post(IMPORT_PATH + "/{upload_id}")
async def bring_in(request: Request, upload_id: str) -> Response:
    """Bring in the rows the preview showed as added: all of them, or none.

    The kept file is read again with the same choices and the preview worked out
    again; nothing a page sends is written. It must have the token the page was shown
    with, and every row is judged once more under the write lock: if anything is no
    longer as it was shown, nothing is written and the preview as it now is is the
    answer, 422. The file is then removed. What follows an import is begun and not
    waited for.

    What came in is kept as three counts, and the answer is the address of the page
    that says them: 303, or for a request HTMX sent 200 with ``HX-Redirect``. The same
    form sent again, as a double-click sends it, waits for the first and is answered
    with that same address: its trades are in, and nothing is written twice. Anything
    else sent for a file that is gone is a 404.
    """
    state = request.app.state
    _path(state.settings.data_dir, upload_id)
    typed = await _typed(request)
    # One at a time, so that a second send sees what the first did. Only one person
    # brings files in, and each waits only for the other's write.
    async with state.bringing_in:
        return await _bring_in(request, upload_id, typed)


def _brought_in_at(request: Request, where: str) -> Response:
    """The answer that sends the browser to the page of what came in, at ``where``."""
    if is_htmx(request):
        # A 303 would be followed where the person cannot see it, and the page it
        # leads to put into a part of this one, under this address.
        return Response(status_code=200, headers={"HX-Redirect": where})
    return see_other(where)


async def _bring_in(request: Request, upload_id: str, typed: Typed) -> Response:
    state = request.app.state
    results: Results = state.results
    # The file and the preview this form was shown: the same form, sent again.
    sent = f"{upload_id}:{typed.token}"
    done_before = results.kept_for(sent) if typed.token else None
    if done_before is not None:
        return _brought_in_at(request, f"{DONE_PATH}/{done_before}")
    worked, answer = await _worked(request, upload_id, typed)
    if worked is None:
        assert answer is not None
        return answer
    data = data_of(request)
    locale = locale_of(request)
    shown = worked.shown

    def write() -> list[Transaction]:
        with writing(request) as session:
            # The data layer's clock: the one the preview judged the days by.
            return trade_import.bring_in(
                session, shown, now=data.clock.now(), locale=locale, token=typed.token
            )

    refused = ""
    if not shown.adding and shown.token == typed.token:
        refused = _("There is nothing to bring in: no row of this file will be added.")
    else:
        try:
            stored = await asyncio.to_thread(write)
        except TradeError:
            # ``NotAsShown`` or ``Changed``: nothing was written. Worked out again, so
            # that what is shown now is how things now are.
            again, answer = await _worked(request, upload_id, typed)
            if again is None:
                assert answer is not None
                return answer
            worked, shown = again, again.shown
            refused = _(
                "Something has changed since this was shown, so nothing was brought in. "
                "This is what would come in now. Look at it again."
            )
    if refused:
        looked = await asyncio.to_thread(_looked_up, request, shown)
        return _preview_step(
            request,
            upload_id,
            worked.table,
            worked.asked,
            worked.rows,
            shown,
            looked,
            422,
            changed=refused,
        )
    await asyncio.to_thread(remove, state.settings.data_dir, upload_id)
    # Only a count: a row may hold a note.
    logger.info("Trades were brought in from a CSV file: %d", len(stored))
    # Never raises, and what it follows is stored already. Begun and not waited for: a
    # long history asks for a rate for each of its days.
    data.in_background(after_trade.after_import(data, shown.instrument_ids))
    kept_as = results.keep(Brought(len(stored), shown.there, shown.refused), key=sent)
    return _brought_in_at(request, f"{DONE_PATH}/{kept_as}")


@router.get(DONE_PATH + "/{result_id}")
def done(request: Request, result_id: str) -> Response:
    """What a file that was brought in did. Reading it writes nothing, however often.

    A result that is no longer kept, or an id that never was one, is answered 200
    with a sentence saying so: the trades are stored, and nothing has failed.
    """
    brought = request.app.state.results.get(result_id)
    if not isinstance(brought, Brought):
        return _page(request, step="done", said=[])
    return _page(request, step="done", said=done_sentences(brought, locale_of(request)))


@router.delete(IMPORT_PATH + "/{upload_id}")
def start_again(request: Request, upload_id: str) -> Response:
    """Remove the kept file, and send the page back to the first step.

    The same answer whether or not it was still there: it is gone either way.
    """
    remove(request.app.state.settings.data_dir, upload_id)
    return Response(status_code=204, headers={"HX-Redirect": IMPORT_PATH})
