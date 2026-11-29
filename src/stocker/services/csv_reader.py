"""Reading a CSV of trades: the bytes of a file and what a person chose go in, and rows
or refusals come out.

Three steps, each pure: no database, no network, and nothing is written.

- ``read_table`` makes the bytes into a header and rows of cells, or refuses the whole
  file with a ``CsvRefused``: too much of something, or not text.
- ``guess`` says which column is which by the words of the header, and how the days
  and the numbers are written, but only where the file allows one reading. Where it
  allows two it says ``None``, and the person is asked: ``04/03/2026`` is in March or
  in April, and ``1,234`` is 1234 or 1.234.
- ``read_rows`` reads each row by what was chosen into a ``TradeRow``, or into a
  ``RowRefused`` that names its line and its field. One bad row refuses itself alone.

A ``TradeRow`` is a line read, not yet a trade of any stock: which stock its symbol
names, which portfolio, whether its currencies are ones, whether the sell can be
covered, and whether a price is in pounds or pence are for what reads the database to
say. Nothing here scales or rounds a number: each is a ``Decimal`` read from its text,
with every digit it was written with. No float is ever made.

A file whose header is exactly ``export.CSV_COLUMNS`` is one stocker wrote
(``is_stockers_own``). Its numbers are written with a point and its prices are in the
major unit, pounds for a share quoted in pence, so its decimal sign is not asked for
and its prices are not to be asked about either.

No sentence of a refusal repeats a cell but the word a side was written as, and that
is cut short.
"""

import csv
import io
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal, get_args

from stocker.domain.lots import Side
from stocker.i18n import AmountError, _, parse_amount
from stocker.services.export import CSV_COLUMNS

MAX_ROWS = 2000
MAX_COLUMNS = 40
MAX_CELL = 1000

Field = Literal[
    "symbol",
    "exchange",
    "date",
    "side",
    "quantity",
    "price",
    "fees",
    "fee_currency",
    "paid_currency",
    "paid_total",
    "fx_rate",
    "note",
    "portfolio",
]
FIELDS: tuple[Field, ...] = get_args(Field)
REQUIRED: frozenset[Field] = frozenset({"symbol", "date", "quantity", "price"})
# 2026-03-04 · 04/03/2026, 04.03.2026 or 04-03-2026 · 03/04/2026, 03.04.2026 or 03-04-2026
DateForm = Literal["iso", "dmy", "mdy"]
DecimalSign = Literal["point", "comma"]

# The fields that hold a number, and so are read by the decimal sign that was chosen.
NUMBER_FIELDS: tuple[Field, ...] = ("quantity", "price", "fees", "paid_total", "fx_rate")

# Tried in this order, so of a tie the comma (ruling 165).
_DELIMITERS = (",", ";", "\t")
# A locale that writes numbers with each decimal sign, for ``parse_amount``.
_LOCALES: dict[DecimalSign, str] = {"point": "en_GB", "comma": "de_DE"}
_MINUS = ("-", "\N{MINUS SIGN}")
# What ``export.as_text_cell`` puts a ``'`` before.
_QUOTED_FIRST = ("=", "+", "-", "@", "'", "\t", "\r")
# How much of a cell a sentence repeats at most.
_ECHO = 40

# The words a header cell names each field by, case and punctuation aside. Three that
# look like one and are none, each left for the person to match: ``isin`` is not a
# symbol, ``amount`` is not a quantity (it is as often the money), and a bare
# ``currency`` is no field (it does not say which of the two it is).
_HEADER_WORDS: dict[Field, tuple[str, ...]] = {
    "symbol": ("symbol", "ticker", "instrument"),
    "date": ("date", "trade date", "traded"),
    "side": ("side", "type", "action", "buy sell"),
    "quantity": ("quantity", "qty", "shares", "units"),
    "price": ("price", "unit price"),
    "fees": ("fees", "fee", "commission", "charges"),
    "fee_currency": ("fee currency",),
    "paid_currency": ("paid currency", "currency paid"),
    "paid_total": ("paid total", "total", "consideration", "net amount"),
    "fx_rate": ("fx rate", "exchange rate", "rate"),
    "note": ("note", "notes", "comment", "description"),
    "portfolio": ("portfolio", "account"),
    "exchange": ("exchange", "market", "mic"),
}
_FIELD_BY_WORDS: dict[str, Field] = {
    words: field for field, all_words in _HEADER_WORDS.items() for words in all_words
}

_SIDE_WORDS: dict[Side, tuple[str, ...]] = {
    "buy": ("buy", "bought", "b", "purchase"),
    "sell": ("sell", "sold", "s", "sale"),
    "received": ("received", "receive", "reward", "airdrop", "staking"),
}
_SIDE_BY_WORD: dict[str, Side] = {
    word: side for side, words in _SIDE_WORDS.items() for word in words
}

_PLAIN_NUMBER = re.compile(r"[0-9.,]+")
_ISO = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")
_BY_DAY_OR_MONTH = re.compile(r"([0-9]{1,2})([/.-])([0-9]{1,2})\2([0-9]{4})")


class CsvRefused(ValueError):
    """A file that is not read at all. ``message`` is a sentence for the person."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class Table:
    """A file as cells. ``lines[i]`` is the line of the file ``rows[i]`` starts on, as a
    person counts them: the first line of the file is line 1. Every row is at least as
    long as the header; one that is longer holds a cell under no heading."""

    header: list[str]
    rows: list[list[str]]
    delimiter: str
    encoding: str
    lines: list[int]


@dataclass(frozen=True)
class Choices:
    """Which column each field is read from, counted from 0, and how days and numbers
    are written."""

    mapping: dict[Field, int]
    date_form: DateForm
    decimal_sign: DecimalSign


@dataclass(frozen=True)
class Guess:
    """What the file itself says. ``None``: the file allows more than one reading, or
    none, and the person is asked."""

    mapping: dict[Field, int]
    date_form: DateForm | None
    decimal_sign: DecimalSign | None


@dataclass(frozen=True)
class TradeRow:
    """One line read, not yet a trade of any stock."""

    line: int
    symbol: str
    exchange: str | None
    portfolio: str | None
    side: Side
    trade_date: date
    quantity: Decimal
    price: Decimal
    fees: Decimal
    fee_currency: str | None
    paid_currency: str | None
    paid_total: Decimal | None
    fx_rate: Decimal | None
    note: str


@dataclass(frozen=True)
class RowRefused:
    """One line that is not a trade, and why. ``field`` is None when it is about the
    line as a whole."""

    line: int
    field: Field | None
    message: str


class _Refusal(Exception):
    """A row that is refused, on its way out of the reading of a cell."""

    def __init__(self, field: Field | None, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message


def _decoded(data: bytes) -> tuple[str, str]:
    if b"\x00" in data:
        raise CsvRefused(
            _(
                "This file holds a NUL byte, so it is not a CSV file as text. If it came "
                'from a spreadsheet, save it there as "CSV UTF-8" and choose it again.'
            )
        )
    try:
        return data.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp1252"), "cp1252"
    except UnicodeDecodeError:
        raise CsvRefused(
            _(
                "This file is not text stocker can read. If it came from a spreadsheet, "
                'save it there as "CSV UTF-8" and choose it again.'
            )
        ) from None


def _trimmed(cells: list[str]) -> list[str]:
    """``cells`` without the empty ones at its end."""
    end = len(cells)
    while end and not cells[end - 1].strip():
        end -= 1
    return cells[:end]


def _records(text: str, delimiter: str) -> Iterator[tuple[int, list[str]]]:
    """Each line of the file that holds something, with the line it starts on. A cell
    in quotes can run over several lines, and the lines it runs over are counted."""
    # With ``newline=""`` a line ends where the file ends it, and the ending is kept, so
    # the new line inside a quoted note comes out as it went in.
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    read = 0
    while True:
        try:
            cells = next(reader)
        except StopIteration:
            return
        except csv.Error:
            # What the reader gives up on: a cell far longer than any may be.
            raise CsvRefused(_too_long_a_cell(read + 1)) from None
        line, read = read + 1, reader.line_num
        cells = _trimmed(cells)
        if cells:
            yield line, cells


def _too_long_a_cell(line: int) -> str:
    return _(
        "A cell that starts on line {line} holds more than {most} characters, the most "
        "a cell can hold. Is a quotation mark left open there?"
    ).format(line=line, most=MAX_CELL)


def _delimiter(text: str) -> str:
    """The one of comma, semicolon and tab that gives the header the most columns."""
    best, most = _DELIMITERS[0], 0
    for delimiter in _DELIMITERS:
        first = next(_records(text, delimiter), None)
        columns = 0 if first is None else len(first[1])
        if columns > most:
            best, most = delimiter, columns
    return best


def read_table(data: bytes) -> Table:
    """The bytes of a file as a header and rows of cells, or a ``CsvRefused``.

    UTF-8 with or without a byte-order mark, else cp1252. Lines that are empty or all
    delimiters are dropped, and line numbers still count them. Refused: a NUL byte,
    more than ``MAX_COLUMNS`` columns, more than ``MAX_ROWS`` rows, a cell of more than
    ``MAX_CELL`` characters, and a file with no row under its header.
    """
    text, encoding = _decoded(data)
    delimiter = _delimiter(text)
    header: list[str] | None = None
    rows: list[list[str]] = []
    lines: list[int] = []
    for line, cells in _records(text, delimiter):
        if len(cells) > MAX_COLUMNS:
            raise CsvRefused(
                _(
                    "Line {line} of this file has {count} columns. stocker reads a file "
                    "of at most {most} columns."
                ).format(line=line, count=len(cells), most=MAX_COLUMNS)
            )
        if any(len(cell) > MAX_CELL for cell in cells):
            raise CsvRefused(_too_long_a_cell(line))
        if header is None:
            header = [cell.strip() for cell in cells]
            continue
        if len(rows) == MAX_ROWS:
            raise CsvRefused(
                _(
                    "This file has more than {most} rows, the most stocker reads from "
                    "one file. Split it into smaller files and bring them in one by one."
                ).format(most=MAX_ROWS)
            )
        rows.append(cells + [""] * (len(header) - len(cells)))
        lines.append(line)
    if header is None:
        raise CsvRefused(_("This file is empty."))
    if not rows:
        raise CsvRefused(
            _("This file has a header and no row under it, so there is nothing to bring in.")
        )
    return Table(header=header, rows=rows, delimiter=delimiter, encoding=encoding, lines=lines)


def is_stockers_own(table: Table) -> bool:
    """Whether stocker wrote this file: its header is exactly ``export.CSV_COLUMNS``,
    every name and in that order.

    Such a file's prices are in the major unit, pounds for a share quoted in pence, so
    nothing is to be asked about them and nothing scaled. It stays one after a
    spreadsheet saved it again, with another delimiter or without the byte-order mark.
    """
    return tuple(table.header) == CSV_COLUMNS


def _words(cell: str) -> str:
    """A header cell as its words: lower case, anything that is no letter or digit a gap."""
    return " ".join(re.sub(r"[^0-9a-z]+", " ", cell.casefold()).split())


def _mapping(header: list[str]) -> dict[Field, int]:
    mapping: dict[Field, int] = {}
    for index, cell in enumerate(header):
        field = _FIELD_BY_WORDS.get(_words(cell))
        if field is not None and field not in mapping:
            mapping[field] = index
    return mapping


def _day(cell: str, form: DateForm) -> date | None:
    """The day ``cell`` is in ``form``, or None when it is none."""
    cleaned = cell.strip()
    try:
        if form == "iso":
            found = _ISO.fullmatch(cleaned)
            if found is None:
                return None
            return date(int(found[1]), int(found[2]), int(found[3]))
        found = _BY_DAY_OR_MONTH.fullmatch(cleaned)
        if found is None:
            return None
        first, second, year = int(found[1]), int(found[3]), int(found[4])
        if form == "dmy":
            return date(year, second, first)
        return date(year, first, second)
    except ValueError:
        return None


def _without_minus(cell: str) -> tuple[str, bool]:
    """``cell`` without the space around it and without one leading minus, and whether
    it had one."""
    cleaned = cell.strip()
    if cleaned.startswith(_MINUS):
        return cleaned[1:], True
    return cleaned, False


def _number(cell: str, sign: DecimalSign) -> Decimal | None:
    """The number ``cell`` is when ``sign`` is the decimal sign, or None when it is none.

    Less its currency signs and the space around it, a number is the digits 0 to 9, a
    comma and a point, and nothing else. ``Decimal`` would take the digits of any
    script and an underscore between them, and no check of where the signs stand is
    made for those: a full-width ``1,234`` would be read as one and a bit, unasked.
    """
    bare = "".join(ch for ch in cell if unicodedata.category(ch) != "Sc").strip()
    if _PLAIN_NUMBER.fullmatch(bare) is None:
        return None
    try:
        return parse_amount(cell, _LOCALES[sign])
    except AmountError:
        return None


def _is_a_column(table: Table, column: object) -> bool:
    return type(column) is int and 0 <= column < len(table.header)


def _cells(table: Table, column: int) -> Iterator[str]:
    for row in table.rows:
        if row[column].strip():
            yield row[column]


def _date_form(table: Table, column: int | None) -> DateForm | None:
    """The only form every date cell can be read by. A cell no form reads says nothing:
    its row is refused whichever is chosen."""
    if column is None or not _is_a_column(table, column):
        return None
    forms: tuple[DateForm, ...] = get_args(DateForm)
    fitting = set(forms)
    told = False
    for cell in _cells(table, column):
        readable = {form for form in forms if _day(cell, form) is not None}
        if readable:
            told = True
            fitting &= readable
    if told and len(fitting) == 1:
        return next(iter(fitting))
    return None


def _decimal_sign(table: Table, mapping: dict[Field, int]) -> DecimalSign | None:
    """The only decimal sign every number cell can be read by with no doubt.

    A cell that reads one way only settles it: ``1.234,56``, ``12,5``, ``0.742``. A cell
    that reads both ways as two numbers is in doubt: ``1,234``. With cells settling it
    both ways there is no reading of the whole file, and with a cell in doubt and none
    that settles it there are two: the person is asked. With no sign in any cell it
    makes no difference, and it is the point.
    """
    columns = [
        mapping[field]
        for field in NUMBER_FIELDS
        if field in mapping and _is_a_column(table, mapping[field])
    ]
    number_cells = [cell for column in columns for cell in _cells(table, column)]
    # stocker writes every number with a point and no grouping (ruling 177): 1.234 in
    # its own file is one and a bit, and is never asked about. A comma in one says a
    # spreadsheet wrote it again its own way, and then it is read as any file is.
    if is_stockers_own(table) and not any("," in cell for cell in number_cells):
        return "point"
    settled: set[DecimalSign] = set()
    in_doubt = False
    for cell in number_cells:
        if "," not in cell and "." not in cell:
            continue
        cleaned, _minus = _without_minus(cell)
        with_point, with_comma = _number(cleaned, "point"), _number(cleaned, "comma")
        if with_point is not None and with_comma is not None:
            in_doubt = in_doubt or with_point != with_comma
        elif with_point is not None:
            settled.add("point")
        elif with_comma is not None:
            settled.add("comma")
    if len(settled) == 1:
        return next(iter(settled))
    if settled or in_doubt:
        return None
    return "point"


def guess(table: Table, mapping: dict[Field, int] | None = None) -> Guess:
    """Which column is which, and how the days and the numbers are written where the
    file allows one reading only.

    With no ``mapping`` the columns are matched by the words of the header: each field
    goes to the first column whose words name it, and no column to two fields. A field
    with no such column is not in the mapping.

    With a ``mapping``, what a person chose, the columns are those and no other, and the
    two readings are worked out from them: from every cell of the column the date is
    read from, and of every column a number is read from. The readings belong to the
    columns they were worked out from. When the columns change, ask again: a column
    matched by hand may hold ``1,234`` where the ones matched by the header held no
    sign at all. A column of ``mapping`` that the file does not have says nothing.
    """
    if mapping is None:
        mapping = _mapping(table.header)
    return Guess(
        mapping=mapping,
        date_form=_date_form(table, mapping.get("date")),
        decimal_sign=_decimal_sign(table, mapping),
    )


def _echo(cell: str) -> str:
    """As much of a cell as a sentence repeats: its start, on one line."""
    shown = "".join(ch if ch.isprintable() else " " for ch in cell.strip())
    return shown if len(shown) <= _ECHO else shown[:_ECHO] + "…"


def _as_typed(cell: str) -> str:
    """A text cell without the one ``'`` that ``export.as_text_cell`` put before it."""
    if cell.startswith("'") and cell[1:].startswith(_QUOTED_FIRST):
        return cell[1:]
    return cell


def _checked(table: Table, choices: Choices) -> dict[Field, int]:
    """``choices.mapping``, or a ``CsvRefused`` when the file cannot be read by it."""
    mapping = choices.mapping
    missing = [field for field in FIELDS if field in REQUIRED and field not in mapping]
    if missing:
        raise CsvRefused(
            _("Say which column holds each of these, they are needed: {fields}.").format(
                fields=", ".join(missing)
            )
        )
    columns = list(mapping.values())
    if (
        any(field not in FIELDS for field in mapping)
        or any(type(column) is not int for column in columns)
        or any(not 0 <= column < len(table.header) for column in columns)
    ):
        raise CsvRefused(_("A column that was chosen is not one of this file's."))
    if len(set(columns)) != len(columns):
        raise CsvRefused(_("One column was chosen for two things. Choose each column once."))
    if choices.date_form not in get_args(DateForm) or choices.decimal_sign not in _LOCALES:
        raise CsvRefused(_("Say how the days and the numbers of this file are written."))
    return mapping


def _amount(cell: str, field: Field, sign: DecimalSign) -> Decimal:
    value = _number(cell, sign)
    if value is None:
        raise _Refusal(
            field,
            _(
                "This is not a number stocker can read: plain digits, not below zero, and "
                "the decimal sign that was chosen."
            ),
        )
    return value


def _row(table: Table, row: list[str], line: int, choices: Choices) -> TradeRow:
    mapping = choices.mapping
    sign = choices.decimal_sign

    def cell(field: Field) -> str:
        column = mapping.get(field)
        return "" if column is None else row[column]

    def text(field: Field) -> str | None:
        return _as_typed(cell(field)).strip() or None

    def optional(field: Field) -> Decimal | None:
        return _amount(cell(field), field, sign) if cell(field).strip() else None

    if any(extra.strip() for extra in row[len(table.header) :]):
        raise _Refusal(None, _("This line has more cells than the header has columns."))

    symbol = text("symbol")
    if symbol is None:
        raise _Refusal("symbol", _("This line names no stock."))

    if not cell("date").strip():
        raise _Refusal("date", _("This line has no date."))
    trade_date = _day(cell("date"), choices.date_form)
    if trade_date is None:
        raise _Refusal(
            "date",
            _("This is not a day of the calendar, written the way that was chosen."),
        )

    quantity_cell = cell("quantity").strip()
    side: Side
    if "side" in mapping:
        word = cell("side").strip().casefold()
        found = _SIDE_BY_WORD.get(word)
        if found is None:
            if not word:
                raise _Refusal("side", _("This line does not say whether it is a buy or a sell."))
            raise _Refusal(
                "side",
                _(
                    '"{word}" is not a buy, a sell or shares received, so this line is not a trade.'
                ).format(word=_echo(cell("side"))),
            )
        side = found
    else:
        # With no column to say it, the sign of the quantity does (ruling 142c).
        quantity_cell, below_zero = _without_minus(quantity_cell)
        side = "sell" if below_zero else "buy"
    if not quantity_cell:
        raise _Refusal("quantity", _("This line has no quantity."))
    quantity = _amount(quantity_cell, "quantity", sign)
    if quantity == 0:
        raise _Refusal("quantity", _("The quantity has to be more than zero."))

    if not cell("price").strip():
        raise _Refusal("price", _("This line has no price."))
    price = _amount(cell("price"), "price", sign)

    fees = optional("fees")
    return TradeRow(
        line=line,
        symbol=symbol,
        exchange=text("exchange"),
        portfolio=text("portfolio"),
        side=side,
        trade_date=trade_date,
        quantity=quantity,
        price=price,
        fees=Decimal(0) if fees is None else fees,
        fee_currency=text("fee_currency"),
        paid_currency=text("paid_currency"),
        paid_total=optional("paid_total"),
        fx_rate=optional("fx_rate"),
        note=_as_typed(cell("note")),
    )


def read_rows(table: Table, choices: Choices) -> list[TradeRow | RowRefused]:
    """Each row of ``table`` read by ``choices``, in the order of the file.

    A ``CsvRefused`` when a required field has no column, or a column chosen is not
    one of the file's. Otherwise nothing raises: a row that cannot be read is a
    ``RowRefused`` naming its line and the first of its fields that would not read.

    Nothing is scaled or rounded, and a currency and a symbol are text as they were
    written, less the space around them: what they name is for the caller to say.
    """
    _checked(table, choices)
    read: list[TradeRow | RowRefused] = []
    for row, line in zip(table.rows, table.lines, strict=True):
        try:
            read.append(_row(table, row, line, choices))
        except _Refusal as refusal:
            read.append(RowRefused(line=line, field=refusal.field, message=refusal.message))
    return read
