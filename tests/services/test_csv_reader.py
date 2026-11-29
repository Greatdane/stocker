"""Reading a CSV of trades: what it says, and what it asks where it could be read two ways."""

import dataclasses
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from money_data import instrument, portfolio, trade
from sqlalchemy.orm import Session
from test_export import THIRDS, TINY, _h12, _zzze

from stocker.services import csv_reader
from stocker.services.csv_reader import (
    MAX_CELL,
    MAX_COLUMNS,
    MAX_ROWS,
    REQUIRED,
    Choices,
    CsvRefused,
    Field,
    Guess,
    RowRefused,
    Table,
    TradeRow,
    guess,
    is_stockers_own,
    read_rows,
    read_table,
)
from stocker.services.export import CSV_COLUMNS, trades_csv, trades_file

OWN_MAPPING = {name: index for index, name in enumerate(CSV_COLUMNS)}


def _table(text: str) -> Table:
    return read_table(text.encode())


def _chosen(found: Guess, **instead: object) -> Choices:
    """What ``guess`` found as what was chosen, with ``instead`` where it found nothing."""
    choices = Choices(
        mapping=found.mapping,
        date_form=found.date_form or "iso",
        decimal_sign=found.decimal_sign or "point",
    )
    return dataclasses.replace(choices, **instead)  # type: ignore[arg-type]


def _read(text: str, **instead: object) -> list[TradeRow | RowRefused]:
    table = _table(text)
    return read_rows(table, _chosen(guess(table), **instead))


def _trades(read: list[TradeRow | RowRefused]) -> list[TradeRow]:
    assert all(isinstance(row, TradeRow) for row in read), read
    return [row for row in read if isinstance(row, TradeRow)]


def _one(text: str, **instead: object) -> TradeRow:
    [row] = _trades(_read(text, **instead))
    return row


def _refused(text: str, **instead: object) -> RowRefused:
    [row] = _read(text, **instead)
    assert isinstance(row, RowRefused), row
    return row


# The stocker's own file: ruling 142 and ruling 177.


def test_a_file_stocker_exported_reads_back_with_nothing_to_choose(session: Session) -> None:
    _h12(session)
    table = read_table(trades_file(session))
    assert table.header == list(CSV_COLUMNS)
    assert table.delimiter == ","
    assert table.encoding == "utf-8"
    found = guess(table)
    assert found == Guess(mapping=OWN_MAPPING, date_form="iso", decimal_sign="point")
    assert set(found.mapping) >= REQUIRED
    assert is_stockers_own(table)
    rows = _trades(read_rows(table, _chosen(found)))
    assert [
        (row.line, row.portfolio, row.symbol, row.trade_date, row.side, row.quantity, row.price)
        for row in rows
    ] == [
        (2, "ISA", "XETR:ZZZE", date(2026, 1, 5), "buy", Decimal(20), Decimal(50)),
        (3, "ISA", "XETR:ZZZE", date(2026, 2, 2), "buy", Decimal(20), Decimal(70)),
        (4, "ISA", "XETR:ZZZE", date(2026, 3, 2), "sell", Decimal(10), Decimal(80)),
    ]
    for row in rows:
        assert (row.fees, row.fee_currency, row.paid_currency) == (Decimal(0), "EUR", "EUR")
        assert (row.paid_total, row.fx_rate, row.exchange, row.note) == (None, None, None, "")


def test_every_value_of_a_file_stocker_exported_comes_back_as_it_was_stored(
    session: Session,
) -> None:
    # Ruling 177. Every number here would be read two ways, or the wrong way, by a
    # reader that did not know whose file this is: 1.234 is 1234 with a comma.
    isa = portfolio(session, "ISA")
    zzze = _zzze(session)
    pence = instrument(session, currency="GBP", ticker="ZZZL", mic="XLON")
    pence.quote_unit_scale = 100
    session.flush()
    trade(session, isa, pence, "buy", date(2026, 1, 5), "1.234", "0.742", note="café, 1,5")
    trade(
        session,
        isa,
        zzze,
        "buy",
        date(2026, 1, 6),
        TINY,
        THIRDS,
        fees=Decimal("1.500"),
        fee_currency="USD",
        paid_currency="USD",
        fx_rate=Decimal("1.087"),
    )
    trade(
        session,
        isa,
        zzze,
        "buy",
        date(2026, 2, 3),
        "1.000",
        "1.234",
        paid_currency="USD",
        paid_total=Decimal("9.125"),
    )
    written = trades_file(session)
    assert written.startswith(b"\xef\xbb\xbf")
    for data in (written, trades_csv(session).encode()):
        table = read_table(data)
        found = guess(table)
        assert found == Guess(mapping=OWN_MAPPING, date_form="iso", decimal_sign="point")
        assert is_stockers_own(table)
        first, second, third = _trades(read_rows(table, _chosen(found)))
        # A share quoted in pence: stocker wrote its price in pounds, and it is read in
        # pounds, not a digit moved. Nothing here ever scales a price.
        assert (first.symbol, first.side, first.trade_date) == (
            "XLON:ZZZL",
            "buy",
            date(2026, 1, 5),
        )
        assert (str(first.quantity), str(first.price)) == ("1.234", "0.742")
        assert (first.fee_currency, first.paid_currency, first.note) == (
            "GBP",
            "GBP",
            "café, 1,5",
        )
        assert (format(second.quantity, "f"), str(second.price)) == (TINY, THIRDS)
        assert (str(second.fees), second.fee_currency, second.paid_currency) == (
            "1.500",
            "USD",
            "USD",
        )
        assert (second.paid_total, str(second.fx_rate)) == (None, "1.087")
        assert (third.side, third.trade_date) == ("buy", date(2026, 2, 3))
        assert (str(third.quantity), str(third.price), str(third.paid_total)) == (
            "1.000",
            "1.234",
            "9.125",
        )
        assert third.fx_rate is None

    # 0.742 can only be read with a point, whoever wrote it. 1.234 alone is 1234 with
    # a comma: in anybody's file it is asked about, and in stocker's own it is not.
    cells = "ISA,XLON:ZZZL,2026-01-05,buy,1.234,1.234,0,GBP,GBP,,,\n"
    own = _table(",".join(CSV_COLUMNS) + "\n" + cells)
    assert is_stockers_own(own)
    assert guess(own).decimal_sign == "point"
    other = _table(",".join(CSV_COLUMNS).replace("portfolio", "account") + "\n" + cells)
    assert not is_stockers_own(other)
    assert guess(other).mapping == OWN_MAPPING
    assert guess(other).decimal_sign is None
    # In another order it is not stocker's writing either.
    turned = _table("symbol,portfolio," + ",".join(CSV_COLUMNS[2:]) + "\n" + cells)
    assert not is_stockers_own(turned)
    assert guess(turned).decimal_sign is None


def test_a_file_of_stockers_that_a_spreadsheet_wrote_again_with_commas_is_asked_about() -> None:
    header = ";".join(CSV_COLUMNS)
    table = _table(f"{header}\nISA;XLON:ZZZL;2026-01-05;buy;1,234;0,742;0;GBP;GBP;;;\n")
    # Still stocker's columns, so its prices are still in pounds.
    assert is_stockers_own(table)
    # 0,742 can only be read with a comma, and that settles 1,234 too.
    assert guess(table).decimal_sign == "comma"
    row = _one(f"{header}\nISA;XLON:ZZZL;2026-01-05;buy;1,234;0,742;0;GBP;GBP;;;\n")
    assert (str(row.quantity), str(row.price)) == ("1.234", "0.742")
    alone = _table(f"{header}\nISA;XLON:ZZZL;2026-01-05;buy;1,234;7;0;GBP;GBP;;;\n")
    assert guess(alone).decimal_sign is None


def test_a_note_round_trips_through_the_csv_whatever_it_starts_with(session: Session) -> None:
    # Ruling 142a.
    notes = ["=1", "'=1", "-5", "'", "+1", "@SUM(A1)", "\tx", "\rx", "''", "it's", " kept "]
    notes.append('half now, half "later"\nsee the letter; ünïcode €')
    isa = portfolio(session, "=cmd|' /C calc'!A0")
    zzze = _zzze(session)
    for number, note in enumerate(notes, start=1):
        trade(session, isa, zzze, "buy", date(2026, 1, number), 1, 2, note=note)
    table = read_table(trades_file(session))
    rows = _trades(read_rows(table, _chosen(guess(table))))
    assert [row.note for row in rows] == notes
    assert {row.portfolio for row in rows} == {"=cmd|' /C calc'!A0"}
    assert {row.symbol for row in rows} == {"XETR:ZZZE"}
    # A note that spans two lines moves the lines after it: each row is named by the
    # line it starts on (ruling 165). The note that begins with a carriage return is
    # the eighth, on line 9, and ends on line 10.
    assert [row.line for row in rows] == [2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 14]

    # Only the one mark the export puts there is taken off, and only before what it
    # puts it before.
    row = _one("symbol,date,quantity,price,note\nZZZT,2026-01-05,1,2,'quoted'\n")
    assert row.note == "'quoted'"
    row = _one("symbol,date,quantity,price,note\n'-ZZZT,2026-01-05,1,2,''-5\n")
    assert (row.symbol, row.note) == ("-ZZZT", "'-5")


# A file as it comes from somewhere else.

SPREADSHEET = (
    "Date;Ticker;Type;Shares;Price;Fees;Note\r\n"
    "04.03.2026;XETR:ZZZE;Buy;20;1.234,56;1,50;café\r\n"
    "13.03.2026;XETR:ZZZE;Sell;5;80,5;;\r\n"
    ";;;;;;\r\n"
    ";;;;\r\n"
    "Total;;;;4.200,00;;\r\n"
    ";;;;\r\n"
    "\r\n"
)


@pytest.mark.parametrize(
    ("data", "encoding"),
    [
        (b"\xef\xbb\xbf" + SPREADSHEET.encode("utf-8"), "utf-8"),
        (SPREADSHEET.encode("cp1252"), "cp1252"),
    ],
)
def test_a_file_as_a_spreadsheet_saves_it(data: bytes, encoding: str) -> None:
    # Review Focus 2.
    assert (b"caf\xe9" in data) == (encoding == "cp1252")
    table = read_table(data)
    assert table.header == ["Date", "Ticker", "Type", "Shares", "Price", "Fees", "Note"]
    assert (table.delimiter, table.encoding) == (";", encoding)
    assert table.lines == [2, 3, 6]
    found = guess(table)
    assert found == Guess(
        mapping={
            "date": 0,
            "symbol": 1,
            "side": 2,
            "quantity": 3,
            "price": 4,
            "fees": 5,
            "note": 6,
        },
        date_form="dmy",
        decimal_sign="comma",
    )
    bought, sold, total = read_rows(table, _chosen(found))
    assert bought == TradeRow(
        line=2,
        symbol="XETR:ZZZE",
        exchange=None,
        portfolio=None,
        side="buy",
        trade_date=date(2026, 3, 4),
        quantity=Decimal(20),
        price=Decimal("1234.56"),
        fees=Decimal("1.50"),
        fee_currency=None,
        paid_currency=None,
        paid_total=None,
        fx_rate=None,
        note="café",
    )
    assert isinstance(sold, TradeRow)
    assert (sold.line, sold.side, sold.trade_date) == (3, "sell", date(2026, 3, 13))
    assert (sold.quantity, str(sold.price), sold.fees, sold.note) == (5, "80.5", 0, "")
    # The row that is no trade is named, and is not fatal.
    assert isinstance(total, RowRefused)
    assert (total.line, total.field) == (6, "symbol")
    assert total.message


def test_a_file_in_neither_encoding_is_refused() -> None:
    # 0x81 is no character of cp1252, and alone it is not UTF-8 either.
    with pytest.raises(CsvRefused):
        read_table(b"symbol,date,quantity,price\nZZZT,2026-01-05,1,2\x81\n")


def test_the_delimiter_is_the_one_that_gives_the_header_the_most_columns() -> None:
    tabs = _table("symbol\tdate\tquantity\tprice\tnote\nZZZT\t2026-01-05\t1\t2\ta, b; c\n")
    assert (tabs.delimiter, tabs.rows) == ("\t", [["ZZZT", "2026-01-05", "1", "2", "a, b; c"]])
    # Of a tie, the comma (ruling 165).
    assert _table("a,b;c\n1,2;3\n").delimiter == ","
    assert _table("a;b,c\n1;2,3\n").delimiter == ","
    assert _table("one\n1\n").delimiter == ","
    # A delimiter inside quotes is not one.
    quoted = _table('"a,b,c";d;e\n1;2;3\n')
    assert (quoted.delimiter, quoted.header) == (";", ["a,b,c", "d", "e"])


# H9: the date.


def test_the_date_is_guessed_only_when_one_reading_fits() -> None:
    head = "symbol,date,quantity,price\n"
    assert guess(_table(head + "ZZZT,04/03/2026,1,2\n")).date_form is None
    both = head + "ZZZT,04/03/2026,1,2\nZZZT,13/03/2026,1,2\n"
    assert guess(_table(both)).date_form == "dmy"
    assert guess(_table(head + "ZZZT,04/03/2026,1,2\nZZZT,03/13/2026,1,2\n")).date_form == "mdy"
    assert guess(_table(head + "ZZZT,2026-03-04,1,2\n")).date_form == "iso"
    # With a point or a dash between them it is still one of two.
    assert guess(_table(head + "ZZZT,04.03.2026,1,2\n")).date_form is None
    assert guess(_table(head + "ZZZT,04-03-2026,1,2\n")).date_form is None
    assert guess(_table(head + "ZZZT,04-03-2026,1,2\nZZZT,25-03-2026,1,2\n")).date_form == "dmy"
    # Two that cannot both be: no reading fits the file, and it is asked.
    assert guess(_table(head + "ZZZT,13/03/2026,1,2\nZZZT,03/13/2026,1,2\n")).date_form is None
    # A cell that is no date at all says nothing.
    assert guess(_table(both + "ZZZT,Total,1,2\nZZZT,,1,2\n")).date_form == "dmy"
    assert guess(_table(head + "ZZZT,soon,1,2\n")).date_form is None
    # No date column: nothing to say.
    assert guess(_table("symbol,quantity,price\nZZZT,1,2\n")).date_form is None


def test_one_cell_two_days() -> None:
    text = "symbol,date,quantity,price\nZZZT,04/03/2026,1,2\n"
    assert _one(text, date_form="dmy").trade_date == date(2026, 3, 4)
    assert _one(text, date_form="mdy").trade_date == date(2026, 4, 3)
    refused = _refused(text, date_form="iso")
    assert (refused.line, refused.field) == (2, "date")


@pytest.mark.parametrize(
    ("cell", "form"),
    [
        ("30/02/2026", "dmy"),
        ("13/13/2026", "dmy"),
        ("13/03/2026", "mdy"),
        ("2026-02-30", "iso"),
        ("2026-3-4", "iso"),
        ("04/03/26", "dmy"),
        ("04/03.2026", "dmy"),
        ("2026-03-04 00:00", "iso"),
        ("", "iso"),
    ],
)
def test_a_date_no_calendar_has_refuses_its_row(cell: str, form: str) -> None:
    refused = _refused(f"symbol,date,quantity,price\nZZZT,{cell},1,2\n", date_form=form)
    assert (refused.line, refused.field) == (2, "date")
    assert cell == "" or cell not in refused.message


# H10: the decimal sign.


def _sign(*cells: str) -> str | None:
    rows = "".join(f'ZZZT,2026-01-05,"{cell}",2\n' for cell in cells)
    return guess(_table("symbol,date,quantity,price\n" + rows)).decimal_sign


def test_the_decimal_sign_is_guessed_only_when_no_cell_is_in_doubt() -> None:
    assert _sign("1,234") is None
    assert _sign("1.234") is None
    assert _sign("1,234", "1.234,56") == "comma"
    assert _sign("1,234", "1,234.56") == "point"
    assert _sign("1,234.56") == "point"
    assert _sign("1.234,56") == "comma"
    # One sign, and not three digits after it: it can only be the decimal sign.
    assert _sign("12,5") == "comma"
    assert _sign("12.5") == "point"
    assert _sign("1,234", "12,5") == "comma"
    # Nobody writes 742 as 0,742.
    assert _sign("0.742") == "point"
    assert _sign("0,742") == "comma"
    # Twice the same sign: it groups, so the other is the decimal sign.
    assert _sign("1,234,567") == "point"
    assert _sign("1.234.567") == "comma"
    # A currency sign, a space and a minus are not the number.
    assert _sign("£ 1,234.50") == "point"
    assert _sign("-1.234,50") == "comma"
    # No sign in any cell: it makes no difference (ruling 142b).
    assert _sign("20", "1234") == "point"
    # Two cells that cannot both be: asked.
    assert _sign("12,5", "12.5") is None
    # A cell that is no number at all says nothing.
    assert _sign("n/a", "1.2.3", "12,5") == "comma"
    # Every number column is looked at, not the quantity alone.
    head = "symbol,date,quantity,price,fees,total,rate\n"
    for cells in ("1,1.234,0,,", "1,2,1.234,,", "1,2,0,1.234,", "1,2,0,,1.234"):
        assert guess(_table(head + "ZZZT,2026-01-05," + cells + "\n")).decimal_sign is None
    # And no other column is: a note is not a number.
    noted = 'symbol,date,quantity,price,note\nZZZT,2026-01-05,1,2,"1,234"\n'
    assert guess(_table(noted)).decimal_sign == "point"


def test_the_readings_are_of_the_columns_that_were_chosen() -> None:
    # A column the header does not name, matched by hand, is read like any other.
    table = _table('symbol,date,amount,price\nA,2026-03-04,"1,234",50\n')
    found = guess(table)
    assert found.mapping == {"symbol": 0, "date": 1, "price": 3}
    # Of the columns the header names, no number has a sign in it.
    assert found.decimal_sign == "point"
    chosen: dict[Field, int] = {**found.mapping, "quantity": 2}
    again = guess(table, chosen)
    assert again.mapping == chosen
    # 1,234 is 1234 or 1.234: asked, not chosen already.
    assert again.decimal_sign is None
    assert again.date_form == "iso"

    # The date likewise: it is read from the column that was chosen.
    table = _table("symbol,date,settled,quantity,price\nA,2026-03-04,04/03/2026,1,2\n")
    assert guess(table).date_form == "iso"
    moved: dict[Field, int] = {"symbol": 0, "date": 2, "quantity": 3, "price": 4}
    assert guess(table, moved).date_form is None
    table = _table("symbol,date,settled,quantity,price\nA,2026-03-04,13/03/2026,1,2\n")
    assert guess(table, moved).date_form == "dmy"

    # A column that is taken away again no longer says anything.
    table = _table('symbol,date,quantity,price,total\nA,2026-03-04,1,2,"1,234"\n')
    assert guess(table).decimal_sign is None
    assert guess(table, {"symbol": 0, "date": 1, "quantity": 2, "price": 3}).decimal_sign == (
        "point"
    )
    # Nothing chosen: nothing to read, and nothing raises for a column the file lacks.
    assert guess(table, {}) == Guess(mapping={}, date_form=None, decimal_sign="point")
    astray: dict[Field, int] = {"date": 9, "quantity": -1, "price": 4}
    assert guess(table, astray) == Guess(mapping=astray, date_form=None, decimal_sign=None)

    # stocker's own file is its own whatever was chosen (ruling 177).
    own = _table(
        ",".join(CSV_COLUMNS) + "\nISA,XLON:ZZZL,2026-01-05,buy,1.234,1.234,0,GBP,GBP,,,\n"
    )
    assert guess(own, {"symbol": 1, "date": 2, "quantity": 4, "price": 5}).decimal_sign == "point"


FULL_WIDTH = "\uff11,\uff12\uff13\uff14"  # 1,234 in full-width digits
FULL_WIDTH_POINT = FULL_WIDTH.replace(",", ".")
ARABIC_INDIC = "\N{ARABIC-INDIC DIGIT ONE}\N{ARABIC-INDIC DIGIT TWO}\N{ARABIC-INDIC DIGIT THREE}"
FULL_WIDTH_PLAIN = "\N{FULLWIDTH DIGIT ONE}\N{FULLWIDTH DIGIT TWO}"


@pytest.mark.parametrize(
    "cell",
    [
        FULL_WIDTH,
        FULL_WIDTH_POINT,
        ARABIC_INDIC,
        FULL_WIDTH_PLAIN,
        "1_5",
        "1__0",
        "1_000",
        "1_000.5",
    ],
)
def test_a_number_is_plain_digits_and_nothing_that_only_looks_like_them(cell: str) -> None:
    # Digits of another script and an underscore are not read as a number, either way,
    for sign in ("point", "comma"):
        for head, cells in (
            ("symbol,date,quantity,price", f'"{cell}",2'),
            ("symbol,date,quantity,price", f'1,"{cell}"'),
            ("symbol,date,quantity,price,fees", f'1,2,"{cell}"'),
            ("symbol,date,quantity,price,total", f'1,2,"{cell}"'),
            ("symbol,date,quantity,price,rate", f'1,2,"{cell}"'),
        ):
            refused = _refused(f"{head}\nZZZT,2026-01-05,{cells}\n", decimal_sign=sign)
            assert refused.line == 2
            assert refused.field in csv_reader.NUMBER_FIELDS
    # and they settle nothing: a full-width 1,234 does not say the comma is the decimal
    # sign, and the cell beside it that is in doubt is still asked about.
    assert _sign(cell) == "point"
    assert _sign(cell, "1,234") is None
    assert _sign(cell, "12,5") == "comma"
    assert _sign(cell, "12.5") == "point"


def test_one_cell_two_numbers() -> None:
    text = 'symbol,date,quantity,price\nZZZT,2026-01-05,"1,234","1,234"\n'
    with_point = _one(text, decimal_sign="point")
    assert (str(with_point.quantity), str(with_point.price)) == ("1234", "1234")
    with_comma = _one(text, decimal_sign="comma")
    assert (str(with_comma.quantity), str(with_comma.price)) == ("1.234", "1.234")
    # Read its own way each is the same number.
    own = 'symbol,date,quantity,price\nZZZT,2026-01-05,1,"{cell}"\n'
    assert _one(own.format(cell="1,234.56"), decimal_sign="point").price == Decimal("1234.56")
    assert _one(own.format(cell="1.234,56"), decimal_sign="comma").price == Decimal("1234.56")
    # And read the other's way it is refused, not read as some third number.
    for cell, sign in (("1,234.56", "comma"), ("1.234,56", "point"), ("12,5", "point")):
        refused = _refused(own.format(cell=cell), decimal_sign=sign)
        assert (refused.line, refused.field) == (2, "price")


def test_no_digit_is_lost_or_added() -> None:
    # H22.
    row = _one(f"symbol,date,quantity,price,fees\nZZZT,2026-01-05,{TINY},{THIRDS},1.50\n")
    assert format(row.quantity, "f") == TINY
    assert str(row.price) == THIRDS
    assert str(row.fees) == "1.50"
    assert all(isinstance(value, Decimal) for value in (row.quantity, row.price, row.fees))
    row = _one(
        "symbol;date;quantity;price\nZZZT;2026-01-05;0,000000000000000001;13,333333\n",
        decimal_sign="comma",
    )
    assert (format(row.quantity, "f"), str(row.price)) == (TINY, THIRDS)
    # A currency sign and the space around a number are dropped.
    row = _one('symbol,date,quantity,price,fees\nZZZT,2026-01-05, 20 ,"£ 1,234.50",€1.5\n')
    assert (str(row.quantity), str(row.price), str(row.fees)) == ("20", "1234.50", "1.5")


# The side.


@pytest.mark.parametrize(
    ("word", "side"),
    [
        ("BUY", "buy"),
        ("buy", "buy"),
        ("Bought", "buy"),
        ("b", "buy"),
        ("Purchase", "buy"),
        ("Sell", "sell"),
        ("Sold", "sell"),
        ("S", "sell"),
        (" sale ", "sell"),
        ("received", "received"),
        ("Receive", "received"),
        ("Reward", "received"),
        ("AIRDROP", "received"),
        ("Staking", "received"),
    ],
)
def test_a_side_by_its_words(word: str, side: str) -> None:
    row = _one(f"symbol,date,side,quantity,price\nZZZT,2026-01-05,{word},3,2\n")
    assert (row.side, row.quantity) == (side, Decimal(3))


def test_a_word_that_is_no_side_refuses_its_row_alone() -> None:
    read = _read(
        "symbol,date,type,quantity,price\n"
        "ZZZT,2026-01-05,Buy,1,2\n"
        "ZZZT,2026-01-06,Dividend,1,2\n"
        "ZZZT,2026-01-07,Transfer,1,2\n"
        "ZZZT,2026-01-08,,1,2\n"
        "ZZZT,2026-01-09,Sell,1,2\n"
    )
    assert [type(row) for row in read] == [TradeRow, RowRefused, RowRefused, RowRefused, TradeRow]
    assert [(row.line, row.field) for row in read if isinstance(row, RowRefused)] == [
        (3, "side"),
        (4, "side"),
        (5, "side"),
    ]
    assert isinstance(read[1], RowRefused)
    assert "Dividend" in read[1].message
    # With a side column the quantity carries no minus (ruling 142c).
    refused = _refused("symbol,date,side,quantity,price\nZZZT,2026-01-05,sell,-10,2\n")
    assert refused.field == "quantity"


def test_a_refusal_repeats_no_more_of_a_cell_than_its_start() -> None:
    long = "<script>" + "x" * 900
    refused = _refused(f"symbol,date,side,quantity,price\nZZZT,2026-01-05,{long},1,2\n")
    assert refused.field == "side"
    assert len(refused.message) < 160
    assert "x" * 41 not in refused.message
    # No other cell is repeated at all.
    for text in (
        "symbol,date,quantity,price\nZZZT,HOSTILE,1,2\n",
        "symbol,date,quantity,price\nZZZT,2026-01-05,HOSTILE,2\n",
        "symbol,date,quantity,price\nZZZT,2026-01-05,1,HOSTILE\n",
        "symbol,date,quantity,price,fees\nZZZT,2026-01-05,1,2,HOSTILE\n",
    ):
        assert "HOSTILE" not in _refused(text).message


def test_with_no_side_column_the_sign_of_the_quantity_says_it() -> None:
    read = _trades(
        _read(
            "symbol,date,quantity,price\n"
            "ZZZT,2026-01-05,10,2\n"
            "ZZZT,2026-01-06,-10,2\n"
            "ZZZT,2026-01-07,\N{MINUS SIGN}10,2\n"
            "ZZZT,2026-01-08, -2.5 ,2\n"
        )
    )
    assert [(row.side, str(row.quantity)) for row in read] == [
        ("buy", "10"),
        ("sell", "10"),
        ("sell", "10"),
        ("sell", "2.5"),
    ]
    # A minus on any other number refuses its row.
    head = "symbol,date,quantity,price,fees,total,rate\n"
    for cells, field in (
        ("1,-2,0,,", "price"),
        ("1,2,-1,,", "fees"),
        ("1,2,0,-5,", "paid_total"),
        ("1,2,0,,-1.1", "fx_rate"),
    ):
        refused = _refused(head + "ZZZT,2026-01-05," + cells + "\n")
        assert (refused.line, refused.field) == (2, field)


@pytest.mark.parametrize("cell", ["0", "", "abc", "1e5", "NaN", "Infinity", "--5", "1.2.3"])
def test_a_quantity_that_is_none_refuses_its_row(cell: str) -> None:
    for head, side in (
        ("symbol,date,quantity,price", ""),
        ("symbol,date,quantity,price,side", "buy"),
    ):
        refused = _refused(f"{head}\nZZZT,2026-01-05,{cell},2,{side}\n")
        assert (refused.line, refused.field) == (2, "quantity")


@pytest.mark.parametrize("cell", ["0.0", "-0", "1 234", "1'234", "(10)", "10%", "ten", "1/2"])
def test_a_quantity_that_is_none_refuses_its_row_whatever_it_looks_like(cell: str) -> None:
    refused = _refused(f"symbol,date,quantity,price\nZZZT,2026-01-05,{cell},2\n")
    assert (refused.line, refused.field) == (2, "quantity")


def test_what_else_refuses_a_row() -> None:
    head = "symbol,date,quantity,price,fees,total,rate\n"
    for cells, field in (
        (",2026-01-05,1,2,,,", "symbol"),
        ("ZZZT,2026-01-05,1,,,,", "price"),
        ("ZZZT,2026-01-05,1,abc,,,", "price"),
        ("ZZZT,2026-01-05,1,2,abc,,", "fees"),
        ("ZZZT,2026-01-05,1,2,,1e5,", "paid_total"),
        ("ZZZT,2026-01-05,1,2,,,NaN", "fx_rate"),
        # More digits than can be stored exactly.
        ("ZZZT,2026-01-05,1,1234567890123,,,", "price"),
        ("ZZZT,2026-01-05,1,0.0000000000000000001,,,", "price"),
    ):
        refused = _refused(head + cells + "\n")
        assert (refused.line, refused.field) == (2, field), cells
    # A price of nothing is a price: shares received cost nothing.
    assert _one(head + "ZZZT,2026-01-05,1,0,,,\n").price == 0
    # Fees left empty are 0, and what else is left empty is not there.
    row = _one(head + "ZZZT,2026-01-05,1,2,,,\n")
    assert (row.fees, row.paid_total, row.fx_rate) == (Decimal(0), None, None)
    row = _one(head + "ZZZT,2026-01-05,1,2,0.5,108.75,1.0875\n")
    assert (str(row.fees), str(row.paid_total), str(row.fx_rate)) == ("0.5", "108.75", "1.0875")
    # A cell under no heading: the line is not what the header says it is.
    refused = _refused("symbol,date,quantity,price\nZZZT,2026-01-05,1,2,3\n")
    assert (refused.line, refused.field) == (2, None)
    # A short line is one with empty cells at its end.
    refused = _refused("symbol,date,quantity,price\nZZZT,2026-01-05\n")
    assert refused.field == "quantity"


def test_text_cells_are_as_written_less_the_space_around_them() -> None:
    row = _one(
        "symbol,exchange,date,quantity,price,fee currency,paid currency,account,note\n"
        " zzzt , xlon ,2026-01-05,1,2, GBp , usd , My ISA ,  two  words \n"
    )
    # Nothing is put into capitals: GBp is pence and GBP is pounds, and which a file
    # means is not for the reader to say.
    assert (row.symbol, row.exchange, row.fee_currency, row.paid_currency) == (
        "zzzt",
        "xlon",
        "GBp",
        "usd",
    )
    assert (row.portfolio, row.note) == ("My ISA", "  two  words ")
    row = _one("symbol,exchange,date,quantity,price,account\nZZZT,,2026-01-05,1,2, \n")
    assert (row.exchange, row.portfolio, row.fee_currency, row.paid_currency) == (
        None,
        None,
        None,
        None,
    )


# The header.


def test_a_header_maps_by_its_words_and_no_column_twice() -> None:
    def mapped(header: str) -> dict[Field, int]:
        cells = header.split("|")
        return guess(_table(",".join(cells) + "\n" + ",".join("1" for _ in cells) + "\n")).mapping

    assert mapped(
        "Trade Date|TICKER|Buy/Sell|Qty|Unit price|Commission|Fee currency|Currency paid"
        "|Net amount|Exchange rate|Comment|Account|Market"
    ) == {
        "date": 0,
        "symbol": 1,
        "side": 2,
        "quantity": 3,
        "price": 4,
        "fees": 5,
        "fee_currency": 6,
        "paid_currency": 7,
        "paid_total": 8,
        "fx_rate": 9,
        "note": 10,
        "portfolio": 11,
        "exchange": 12,
    }
    # Case and punctuation aside.
    assert mapped("trade_date| Symbol |FX-Rate|paid.total|UNITS") == {
        "date": 0,
        "symbol": 1,
        "fx_rate": 2,
        "paid_total": 3,
        "quantity": 4,
    }
    # Each field goes to the first column that names it, and the next is left alone.
    assert mapped("Date|Trade date|Traded|Ticker|Symbol|Fee|Fees") == {
        "date": 0,
        "symbol": 3,
        "fees": 5,
    }
    # No column goes to two fields.
    every = mapped("|".join(word for words in csv_reader._HEADER_WORDS.values() for word in words))
    assert len(set(every.values())) == len(every) == 13
    # Every word of the list, each to its own field.
    for field, words in csv_reader._HEADER_WORDS.items():
        for word in words:
            assert mapped(f"x|{word.upper()}") == {field: 1}, word
    assert mapped("Buy/Sell") == {"side": 0}
    # A word that only holds one of them names nothing.
    assert mapped("Price paid|Dated|Symbols|Total fees|My notes") == {}


def test_the_words_of_the_header_are_the_list() -> None:
    assert csv_reader._HEADER_WORDS == {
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
    # No word names two fields.
    words = [word for all_words in csv_reader._HEADER_WORDS.values() for word in all_words]
    assert len(set(words)) == len(words)
    assert set(csv_reader._HEADER_WORDS) == set(csv_reader.FIELDS)
    assert frozenset({"symbol", "date", "quantity", "price"}) == REQUIRED


def test_isin_and_amount_are_not_taken_for_a_symbol_and_a_quantity() -> None:
    table = _table("ISIN,Amount,Currency,Date,Price\nGB0000000001,10,GBP,2026-01-05,2\n")
    assert guess(table).mapping == {"date": 3, "price": 4}
    # What the header does not say, the person does.
    with pytest.raises(CsvRefused) as refused:
        read_rows(
            table, Choices(mapping={"date": 3, "price": 4}, date_form="iso", decimal_sign="point")
        )
    assert "symbol" in refused.value.message
    assert "quantity" in refused.value.message
    matched = Choices(
        mapping={"symbol": 0, "quantity": 1, "paid_currency": 2, "date": 3, "price": 4},
        date_form="iso",
        decimal_sign="point",
    )
    [row] = _trades(read_rows(table, matched))
    assert (row.symbol, row.quantity, row.paid_currency) == ("GB0000000001", Decimal(10), "GBP")


def test_choices_that_do_not_fit_the_file_are_refused() -> None:
    table = _table("symbol,date,quantity,price\nZZZT,2026-01-05,1,2\n")
    good: dict[Field, int] = {"symbol": 0, "date": 1, "quantity": 2, "price": 3}
    assert _trades(read_rows(table, Choices(good, "iso", "point")))
    for required in REQUIRED:
        without = {field: column for field, column in good.items() if field != required}
        with pytest.raises(CsvRefused) as refused:
            read_rows(table, Choices(without, "iso", "point"))
        assert required in refused.value.message
    for mapping in (
        {**good, "note": 4},
        {**good, "note": -1},
        {**good, "note": 3},
        {**good, "nothing": 0},
    ):
        with pytest.raises(CsvRefused):
            read_rows(table, Choices(mapping, "iso", "point"))  # type: ignore[arg-type]
    with pytest.raises(CsvRefused):
        read_rows(table, Choices(good, "ymd", "point"))  # type: ignore[arg-type]
    with pytest.raises(CsvRefused):
        read_rows(table, Choices(good, "iso", "dot"))  # type: ignore[arg-type]


# How much, and where.


def test_too_much_is_refused_whole_with_the_number_in_the_sentence() -> None:
    assert (MAX_ROWS, MAX_COLUMNS, MAX_CELL) == (2000, 40, 1000)
    head = "symbol,date,quantity,price\n"
    line = "ZZZT,2026-01-05,1,2\n"
    # H8: 2,000 rows are taken, and empty lines are not rows (ruling 165).
    assert len(_table(head + (line + "\n,,,\n") * 2000).rows) == 2000
    with pytest.raises(CsvRefused) as refused:
        _table(head + line * 2001)
    assert "2000" in refused.value.message

    wide = ",".join(f"c{number}" for number in range(40))
    assert len(_table(wide + "\n" + ",".join("1" for _ in range(40)) + "\n").header) == 40
    # Empty columns at the end of a line are not columns.
    assert len(_table(wide + ",,,\n" + ",".join("1" for _ in range(40)) + ",,,,\n").header) == 40
    with pytest.raises(CsvRefused) as refused:
        _table(wide + ",c40\n1\n")
    assert "40" in refused.value.message
    with pytest.raises(CsvRefused) as refused:
        _table(head + ",".join("1" for _ in range(41)) + "\n")
    assert "40" in refused.value.message

    assert _table(head + "ZZZT,2026-01-05,1,2," + "n" * 1000 + "\n").rows[0][4] == "n" * 1000
    with pytest.raises(CsvRefused) as refused:
        _table(head + "ZZZT,2026-01-05,1,2," + "n" * 1001 + "\n")
    assert "1000" in refused.value.message
    assert "nnnn" not in refused.value.message
    with pytest.raises(CsvRefused) as refused:
        _table("s" * 1001 + ",date\n1,2\n")
    assert "1000" in refused.value.message
    # A quotation mark left open swallows the rest of the file into one cell.
    with pytest.raises(CsvRefused) as refused:
        _table(head + 'ZZZT,2026-01-05,1,2,"open\n' + line * 100)
    assert "1000" in refused.value.message
    with pytest.raises(CsvRefused) as refused:
        _table(head + 'ZZZT,2026-01-05,1,2,"open\n' + line * 10000)
    assert "1000" in refused.value.message

    with pytest.raises(CsvRefused) as refused:
        read_table(b"symbol,date,quantity,price\nZZ\x00ZT,2026-01-05,1,2\n")
    assert "NUL" in refused.value.message
    # As a spreadsheet's "Unicode text" is: two bytes a character.
    with pytest.raises(CsvRefused):
        read_table((head + line).encode("utf-16"))


def test_a_file_with_a_header_and_nothing_else_is_refused() -> None:
    for text in (
        "symbol,date,quantity,price\n",
        "symbol,date,quantity,price",
        "symbol,date,quantity,price\r\n\r\n,,,\r\n",
        "",
        "\n\n",
        ";;;\n",
    ):
        with pytest.raises(CsvRefused) as refused:
            _table(text)
        assert refused.value.message
        assert str(refused.value) == refused.value.message


def test_line_numbers_are_the_files_own() -> None:
    read = _read(
        "symbol,date,quantity,price,note\n"
        "ZZZT,2026-01-05,1,2,\n"
        "\n"
        'ZZZT,2026-01-06,1,2,"over\ntwo lines"\n'
        ",,,,\n"
        "ZZZT,2026-01-07,0,2,\n"
        "ZZZT,2026-01-08,1,2,\n"
    )
    assert [(type(row), row.line) for row in read] == [
        (TradeRow, 2),
        (TradeRow, 4),
        (RowRefused, 7),
        (TradeRow, 8),
    ]
    assert isinstance(read[1], TradeRow)
    assert read[1].note == "over\ntwo lines"
    # Whatever ends a line: CR LF, or the lone CR of an old Mac.
    for ending in ("\r\n", "\r"):
        table = _table(f"symbol,date,quantity,price{ending}{ending}ZZZT,2026-01-05,1,2{ending}")
        assert (table.lines, table.rows) == ([3], [["ZZZT", "2026-01-05", "1", "2"]])
    # Empty lines above the header are lines too.
    assert _table("\n\nsymbol,date,quantity,price\nZZZT,2026-01-05,1,2\n").lines == [4]


def test_nothing_here_is_a_float() -> None:
    source = Path(csv_reader.__file__).read_text(encoding="utf-8")
    assert "float(" not in source
