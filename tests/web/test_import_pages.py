"""Trades brought in from a CSV file: the file, its columns, what would come in, and then
bringing it in. Every symbol, price and name is made up."""

import asyncio
import os
import re
from collections.abc import Callable, Collection
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html import unescape
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from test_access_gate import At
from test_settings_pages import text_of

from stocker import after_trade
from stocker.after_trade import Followed
from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.models import Alert, Instrument, Transaction
from stocker.domain.errors import ProviderUnavailable
from stocker.main import create_app
from stocker.providers.fake import FakeProvider
from stocker.services import csv_reader, export, trade_import
from stocker.services.portfolios import create_portfolio
from stocker.web import results, routes_import, uploads
from stocker.web.pages import STATIC_DIR

AddStock = Callable[..., Instrument]
D = Decimal
NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
IMPORT = "/import"
HEAD = "symbol,date,side,quantity,price\n"
H12 = (
    HEAD
    + "ZZZE,2026-01-05,buy,20,50\n"
    + "ZZZE,2026-02-02,buy,20,70\n"
    + "ZZZE,2026-03-02,sell,10,80\n"
)
# Nothing in an answer may run: this is what a cell of a file would have run.
MARKUP = "<script>alert(1)</script>"
# Where the browser is sent once a file is in: nothing of the file is in it.
DONE = re.compile(r"/import/done/[0-9a-f]{32}", re.ASCII)
# H11: a share quoted in pence, its price cell 74.2, 20 shares.
H11 = "symbol,date,quantity,price\nZZZP,2026-01-05,20,74.2\n"
NOT_KEPT = "This result is no longer kept. What was brought in is on the Holdings page."


@pytest.fixture
def broker(db: sessionmaker[Session]) -> int:
    """One portfolio, and its number."""
    with db.begin() as session:
        return create_portfolio(session, "Broker A", "fifo", now=NOW).id


@pytest.fixture
def zzze(add_stock: AddStock, fake_provider: FakeProvider) -> Instrument:
    fake_provider.set_quote("ZZZE", D("65"), "EUR")
    return add_stock("ZZZE", "Made-up SE")


@pytest.fixture
def zzzp(add_stock: AddStock, fake_provider: FakeProvider) -> Instrument:
    """A share quoted in pence."""
    fake_provider.set_quote("ZZZP", D("0.75"), "GBP")
    return add_stock("ZZZP", "Made-up plc", currency="GBP", scale=100)


def kept(settings: Settings) -> list[str]:
    folder = settings.data_dir / routes_import.IMPORTS
    return sorted(one.name for one in folder.iterdir()) if folder.exists() else []


async def send(client: AsyncClient, file: str | bytes, portfolio: int | str = 1) -> Response:
    raw = file.encode() if isinstance(file, str) else file
    return await client.post(
        IMPORT,
        files={"file": ("trades.csv", raw, "text/csv")},
        data={"portfolio_id": str(portfolio)},
    )


def upload_id(html: str) -> str:
    found = re.search(r'action="/import/([0-9a-f]{32})/preview"', html)
    assert found is not None
    return found.group(1)


def chosen(html: str) -> dict[str, str]:
    """What sending the page's first form with nothing changed would send."""
    form = re.split(r'<form[^>]*action="/import/', html, maxsplit=1)[1].split("</form>", 1)[0]
    sent: dict[str, str] = {}
    for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form):
        sent[name] = unescape(value)
    for name, value in re.findall(
        r'<input type="radio" name="([^"]+)" value="([^"]*)" checked>', form
    ):
        sent[name] = value
    for name, body in re.findall(r'<select[^>]* name="([^"]+)"[^>]*>(.*?)</select>', form, re.S):
        picked = re.search(r'<option value="([^"]*)" selected>', body)
        first = re.search(r'<option value="([^"]*)"', body)
        assert first is not None
        sent[name] = (picked or first).group(1)
    return sent


async def shown(
    client: AsyncClient, file: str | bytes, portfolio: int = 1, **answers: str
) -> tuple[str, Response]:
    """Send a file and its columns as guessed, with ``answers`` over them. The id it
    is kept under, and the answer to the second step."""
    r = await send(client, file, portfolio)
    assert r.status_code == 200, text_of(r.text)
    kept_as = upload_id(r.text)
    r = await client.post(f"{IMPORT}/{kept_as}/preview", data=chosen(r.text) | answers)
    return kept_as, r


async def confirm(client: AsyncClient, kept_as: str, preview_html: str) -> Response:
    return await client.post(f"{IMPORT}/{kept_as}", data=chosen(preview_html))


async def brought(client: AsyncClient, kept_as: str, preview_html: str) -> Response:
    """Bring the file in, and read the page the answer sends the browser to."""
    r = await confirm(client, kept_as, preview_html)
    assert r.status_code == 303, text_of(r.text)
    assert DONE.fullmatch(r.headers["location"]) is not None
    return await client.get(r.headers["location"])


def going_back(html: str) -> dict[str, str]:
    """What the preview's "Change the columns" sends."""
    form = re.split(r'<form[^>]*action="/import/[0-9a-f]{32}/preview"', html)[1]
    sent = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', form.split("</form>", 1)[0]))
    assert sent["again"] == "1" and "token" not in sent
    return sent


def section_of(html: str) -> str:
    """The page's own part, without what is around every page."""
    return html.split('<div class="sheet bring">', 1)[1]


def trades(db: sessionmaker[Session]) -> list[tuple[str, str, str, str]]:
    with db() as session:
        return [
            (row.side, row.trade_date.isoformat(), str(row.quantity), str(row.price))
            for row in session.scalars(select(Transaction).order_by(Transaction.id))
        ]


# --- the three steps ---------------------------------------------------------------------


async def test_the_three_steps_bring_in_h12(
    client: AsyncClient, db: sessionmaker[Session], broker: int, zzze: Instrument
) -> None:
    r = await client.get(IMPORT)
    assert r.status_code == 200
    assert 'type="file" name="file"' in r.text and "Broker A" in r.text
    assert 'href="/static/sample-trades.csv"' in r.text
    assert "A file of 2 MB at most, with 2,000 rows, 40 columns and 100 different stocks" in r.text

    kept_as, r = await shown(client, H12, broker)
    assert r.status_code == 200
    said = text_of(r.text)
    assert "3 trades will be added." in said
    assert "0 are already there" in said and "0 cannot be brought in" in said
    assert "Bring in 3 trades" in said
    assert trades(db) == []  # A preview writes no trade.

    r = await brought(client, kept_as, r.text)
    assert r.status_code == 200
    assert "3 trades were brought in." in text_of(r.text)
    assert 'href="/holdings"' in r.text
    assert trades(db) == [
        ("buy", "2026-01-05", "20", "50"),
        ("buy", "2026-02-02", "20", "70"),
        ("sell", "2026-03-02", "10", "80"),
    ]
    # FIFO: 10 x 50 + 20 x 70 = 1,900 left for 30.
    holdings = text_of((await client.get("/holdings")).text)
    assert "€1,900.00" in holdings and "30" in holdings
    assert "Import trades from a CSV file" in holdings


async def test_the_way_in_is_on_holdings_and_in_settings(client: AsyncClient, broker: int) -> None:
    html = (await client.get(f"/holdings?portfolio={broker}")).text
    assert f'href="/import?portfolio={broker}">Import trades from a CSV file</a>' in html
    r = await client.get(f"/import?portfolio={broker}")
    assert f'<option value="{broker}" selected>Broker A</option>' in r.text
    assert (
        'href="/import">Import trades from a CSV file</a>' in (await client.get("/settings")).text
    )


async def test_with_no_portfolio_the_page_says_to_add_one(client: AsyncClient) -> None:
    r = await client.get(IMPORT)
    assert r.status_code == 200
    assert "There is no portfolio yet" in r.text and 'href="/holdings"' in r.text
    assert 'type="file"' not in r.text
    r = await send(client, H12, 1)
    assert r.status_code == 422


# --- the file ----------------------------------------------------------------------------


async def test_a_file_one_byte_too_big_is_413_and_nothing_is_kept(
    client: AsyncClient, settings: Settings, broker: int
) -> None:
    # H8: 2,097,152 bytes are taken, 2,097,153 are not.
    head = b"symbol,date,quantity,price\n"
    row = b"ZZZE,2026-01-05,1,1\n"
    fits = head + row + b"\n" * (uploads.MAX_CSV_BYTES - len(head) - len(row))
    assert len(fits) == 2_097_152
    r = await send(client, fits, broker)
    assert r.status_code == 200
    assert len(kept(settings)) == 1

    r = await send(client, fits + b"\n", broker)
    assert r.status_code == 413
    assert "too large: a CSV of trades can be 2 MB at most" in r.text
    assert len(kept(settings)) == 1


async def test_a_file_with_no_length_or_a_long_one_is_refused_before_it_is_read(
    app: FastAPI, settings: Settings, broker: int
) -> None:
    def unread() -> bytes:
        raise AssertionError("the body was read")

    async def status(headers: dict[str, str]) -> int:
        sent: list[int] = []

        async def receive() -> dict[str, object]:
            return {"type": "http.request", "body": unread()}

        async def send_(message: dict[str, object]) -> None:
            if message["type"] == "http.response.start":
                sent.append(int(str(message["status"])))

        scope = {
            "type": "http",
            "method": "POST",
            "path": IMPORT,
            "raw_path": IMPORT.encode(),
            "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "server": ("localhost", 80),
            "scheme": "http",
            "http_version": "1.1",
            "app": app,
        }
        await app(scope, receive, send_)
        return sent[0]

    base = {
        "Host": "localhost",
        "Origin": "http://localhost",
        "Content-Type": "multipart/form-data; boundary=x",
    }
    assert await status(base) == 411
    over = uploads.MAX_CSV_BYTES + uploads.FORM_ROOM + 1
    assert await status(base | {"Content-Length": str(over)}) == 413
    assert kept(settings) == []


@pytest.mark.parametrize(
    "raw",
    [
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06",
        b'{"stocker_export": 1, "portfolios": []}',
        b"",
        b"symbol,date,quantity,price\n",
    ],
)
async def test_a_file_that_is_no_csv_is_refused_with_a_sentence(
    client: AsyncClient, settings: Settings, broker: int, raw: bytes
) -> None:
    r = await send(client, raw, broker)
    assert r.status_code == 422
    assert re.search(r'<p class="error" id="import-csv-error" role="alert">[^<]{12,}\.</p>', r.text)
    assert 'type="file"' in r.text  # The first step again.
    assert kept(settings) == []


async def test_a_file_sent_as_text_or_to_no_portfolio_is_refused_beside_its_field(
    client: AsyncClient, settings: Settings, broker: int
) -> None:
    r = await client.post(IMPORT, data={"file": MARKUP, "portfolio_id": str(broker)})
    assert r.status_code in (400, 411, 422)
    r = await client.post(
        IMPORT,
        files={"other": ("x.csv", H12.encode(), "text/csv")},
        data={"file": MARKUP, "portfolio_id": str(broker)},
    )
    assert r.status_code == 422
    assert "Choose a file first" in r.text and MARKUP not in r.text

    r = await send(client, H12, "99")
    assert r.status_code == 422
    assert "Choose the portfolio these trades go into." in r.text
    assert kept(settings) == []


# --- the columns -------------------------------------------------------------------------


async def test_the_columns_are_chosen_as_guessed(client: AsyncClient, broker: int) -> None:
    file = (
        "Ticker;Trade Date;Type;Qty;Unit price;Commission;Weather\n"
        "ZZZE;13/03/2026;buy;2;1.234,56;1,5;rain\n"
    )
    r = await send(client, file, broker)
    assert r.status_code == 200
    sent = chosen(r.text)
    assert sent == {
        "shown_for": "symbol=0,date=1,side=2,quantity=3,price=4,fees=5",
        "portfolio_id": str(broker),
        "col_symbol": "0",
        "col_exchange": "",
        "col_date": "1",
        "col_side": "2",
        "col_quantity": "3",
        "col_price": "4",
        "col_fees": "5",
        "col_fee_currency": "",
        "col_paid_currency": "",
        "col_paid_total": "",
        "col_fx_rate": "",
        "col_note": "",
        "col_portfolio": "",
        # Each chosen already: 13 can only be a day, and 1.234,56 has a comma for its decimals.
        "date_form": "dmy",
        "decimal_sign": "comma",
    }
    assert "Not in this file" in r.text
    # The start of the file, as it is written.
    assert '<th scope="col">Weather</th>' in r.text and "<td>1.234,56</td>" in r.text
    # Nothing has been judged, and the pence question is not asked of a file unseen.
    assert "will be added" not in r.text and 'name="pence_in"' not in r.text


async def test_a_date_that_could_be_two_days_must_be_chosen(
    client: AsyncClient, db: sessionmaker[Session], broker: int, zzze: Instrument
) -> None:
    # H9: 04/03/2026 is 4 March day first and 3 April month first.
    file = "symbol,date,quantity,price\nZZZE,04/03/2026,2,50\n"
    r = await send(client, file, broker)
    sent = chosen(r.text)
    assert "date_form" not in sent  # Not chosen for the person.
    assert sent["decimal_sign"] == "point" or "decimal_sign" not in sent

    kept_as = upload_id(r.text)
    r = await client.post(f"{IMPORT}/{kept_as}/preview", data=sent | {"decimal_sign": "point"})
    assert r.status_code == 422
    assert '<p class="error" role="alert">Choose how the dates are written.</p>' in r.text
    assert "will be added" not in r.text  # Nothing judged.

    r = await client.post(
        f"{IMPORT}/{kept_as}/preview", data=sent | {"decimal_sign": "point", "date_form": "mdy"}
    )
    assert r.status_code == 200
    assert "3 Apr 2026" in r.text
    await confirm(client, kept_as, r.text)
    assert trades(db) == [("buy", "2026-04-03", "2", "50")]


async def test_a_number_that_could_be_two_must_be_chosen(
    client: AsyncClient, broker: int, zzze: Instrument
) -> None:
    # H10: 1,234 is 1234 with a point for the decimals, and 1.234 with a comma.
    file = 'symbol,date,quantity,price\nZZZE,2026-01-05,"1,234",50\n'
    _kept_as, r = await shown(client, file, broker)
    assert r.status_code == 422
    assert '<p class="error" role="alert">Choose how the numbers are written.</p>' in r.text
    assert "will be added" not in r.text


async def test_a_reading_chosen_for_other_columns_is_not_taken_for_these(
    client: AsyncClient, db: sessionmaker[Session], broker: int, zzze: Instrument
) -> None:
    """A browser sends a choice made for the person as it sends their own. Under the
    columns guessed the numbers read one way and "point" is shown chosen; with the
    amount column matched to the quantity, 1,234 is 1234 or 1.234, and must be asked."""
    file = 'symbol,date,amount,quantity,price\nZZZE,2026-01-05,"1,234",5.5,50\n'
    r = await send(client, file, broker)
    sent = chosen(r.text)
    assert sent["decimal_sign"] == "point" and sent["col_quantity"] == "3"
    kept_as = upload_id(r.text)

    moved = sent | {"col_quantity": "2"}
    r = await client.post(f"{IMPORT}/{kept_as}/preview", data=moved)
    assert r.status_code == 422
    assert "Choose how the numbers are written." in r.text
    again = chosen(r.text)
    assert "decimal_sign" not in again  # Nothing chosen for the person now.
    assert again["col_quantity"] == "2"
    assert trades(db) == []

    # Answered for these columns, it is taken.
    r = await client.post(f"{IMPORT}/{kept_as}/preview", data=again | {"decimal_sign": "comma"})
    assert r.status_code == 200
    await confirm(client, kept_as, r.text)
    assert trades(db) == [("buy", "2026-01-05", "1.234", "50")]


async def test_what_is_wrong_with_the_columns_is_said_beside_each(
    client: AsyncClient, broker: int
) -> None:
    r = await send(client, H12, broker)
    kept_as, sent = upload_id(r.text), chosen(r.text)
    wrong = sent | {"col_price": "", "col_quantity": "0", "col_note": "77", "portfolio_id": "x"}
    r = await client.post(f"{IMPORT}/{kept_as}/preview", data=wrong)
    assert r.status_code == 422
    assert "Choose the column that holds the price." in r.text
    assert "That column is already chosen above for something else." in r.text
    assert "Choose one of the columns of this file." in r.text
    assert "Choose the portfolio these trades go into." in r.text

    # A form that is no form at all is refused the same way, and nothing sent is repeated.
    r = await client.post(
        f"{IMPORT}/{kept_as}/preview",
        files={"col_symbol": ("a.txt", MARKUP.encode(), "text/plain")},
    )
    assert r.status_code == 422
    assert "Choose the column that names the stock." in r.text and MARKUP not in r.text
    r = await client.post(f"{IMPORT}/{kept_as}/preview", json={"col_symbol": MARKUP})
    assert r.status_code == 422 and MARKUP not in r.text


# --- pence -------------------------------------------------------------------------------


async def test_pounds_or_pence_is_asked_only_for_a_pence_share(
    client: AsyncClient,
    db: sessionmaker[Session],
    broker: int,
    zzze: Instrument,
    zzzp: Instrument,
) -> None:
    # No pence share: never asked.
    kept_as, r = await shown(client, H12, broker)
    assert r.status_code == 200 and "quoted in pence" not in r.text

    # H11: ZZZP, price cell 74.2, 20 shares.
    file = "symbol,date,quantity,price\nZZZP,2026-01-05,20,74.2\n"
    kept_as, r = await shown(client, file, broker)
    assert r.status_code == 422
    assert "Prices of shares quoted in pence are written in" in r.text
    assert "Say whether these prices are in pounds or pence." in r.text
    assert "<li>ZZZP</li>" in r.text
    assert "will be added" not in r.text  # Nothing judged (ruling 166).
    sent = chosen(r.text)
    assert "pence_in" not in sent  # Never chosen for the person.

    r = await client.post(f"{IMPORT}/{kept_as}/preview", data=sent | {"pence_in": "pence"})
    assert r.status_code == 200
    assert "were read as pence" in r.text
    # 74.2 / 100 = 0.742, shown as its market quotes it.
    assert "<td>74.2p</td>" in r.text
    await confirm(client, kept_as, r.text)
    assert trades(db) == [("buy", "2026-01-05", "20", "0.742")]


async def test_changing_the_columns_asks_about_pence_again_with_the_answer_given(
    client: AsyncClient, db: sessionmaker[Session], broker: int, zzzp: Instrument
) -> None:
    # W-4. H11 answered "pounds", which is wrong for it: 74.2 pounds a share.
    kept_as, r = await shown(client, H11, broker, pence_in="pounds")
    assert r.status_code == 200 and "were read as pounds" in r.text
    assert "<td>7,420p</td>" in r.text

    sent = going_back(r.text)
    assert sent["pence_in"] == "pounds"
    r = await client.post(f"{IMPORT}/{kept_as}/preview", data=sent)
    assert r.status_code == 200
    # The question is on the page again, with what was answered, and can be changed.
    assert "Prices of shares quoted in pence are written in" in r.text
    assert "<li>ZZZP</li>" in r.text
    assert '<input type="radio" name="pence_in" value="pounds" checked>' in r.text
    assert '<input type="radio" name="pence_in" value="pence">' in r.text
    assert 'type="hidden" name="pence_in"' not in r.text
    assert "Say whether these prices are in pounds or pence." not in r.text
    assert trades(db) == []

    r = await client.post(
        f"{IMPORT}/{kept_as}/preview", data=chosen(r.text) | {"pence_in": "pence"}
    )
    assert r.status_code == 200
    assert "were read as pence" in r.text and "<td>74.2p</td>" in r.text
    await confirm(client, kept_as, r.text)
    # 74.2 / 100
    assert trades(db) == [("buy", "2026-01-05", "20", "0.742")]


async def test_a_file_with_no_pence_share_is_still_not_asked(
    client: AsyncClient, broker: int, zzze: Instrument, zzzp: Instrument
) -> None:
    kept_as, r = await shown(client, H12, broker)
    assert r.status_code == 200
    again = going_back(r.text)
    # Even with an answer made by hand.
    r = await client.post(f"{IMPORT}/{kept_as}/preview", data=again | {"pence_in": "pence"})
    assert r.status_code == 200 and "Step 2 of 3" in r.text
    assert "quoted in pence" not in r.text and 'name="pence_in"' not in r.text


async def test_changing_the_columns_of_stockers_own_file_does_not_ask_about_pence(
    client: AsyncClient, broker: int, zzzp: Instrument
) -> None:
    # Ruling 183: its prices are in pounds, whatever is answered.
    own = ",".join(export.CSV_COLUMNS) + "\nBroker A,ZZZP,2026-01-05,buy,20,0.742,0,GBP,GBP,,,\n"
    kept_as, r = await shown(client, own, broker)
    again = going_back(r.text)
    r = await client.post(f"{IMPORT}/{kept_as}/preview", data=again)
    assert r.status_code == 200 and "Step 2 of 3" in r.text
    assert 'name="pence_in"' not in r.text


async def test_a_pence_shares_added_price_reads_in_pence(
    client: AsyncClient, db: sessionmaker[Session], broker: int, zzzp: Instrument
) -> None:
    # Told "pounds": 0.742 pounds is stored as it is, and shown as 74.2p.
    file = "symbol,date,quantity,price\nZZZP,2026-01-05,20,0.742\n"
    kept_as, r = await shown(client, file, broker, pence_in="pounds")
    assert r.status_code == 200
    assert "<td>74.2p</td>" in r.text and "were read as pounds" in r.text
    await confirm(client, kept_as, r.text)
    assert trades(db) == [("buy", "2026-01-05", "20", "0.742")]


async def test_stockers_own_file_is_not_asked_about_pence(
    client: AsyncClient, db: sessionmaker[Session], broker: int, zzzp: Instrument
) -> None:
    # Ruling 183: the export writes every price in pounds.
    own = ",".join(export.CSV_COLUMNS) + "\nBroker A,ZZZP,2026-01-05,buy,20,0.742,0,GBP,GBP,,,\n"
    _kept_as, r = await shown(client, own, broker)
    assert r.status_code == 200
    assert "every price in it was read as pounds" in r.text and "<td>74.2p</td>" in r.text


# --- the preview -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rows", "said", "button"),
    [
        (1, "1 trade will be added.", "Bring in 1 trade"),
        (2, "2 trades will be added.", "Bring in 2 trades"),
    ],
)
async def test_the_preview_counts_with_their_plurals(
    client: AsyncClient, broker: int, zzze: Instrument, rows: int, said: str, button: str
) -> None:
    file = HEAD + "ZZZE,2026-01-05,buy,20,50\n" * rows + "ZZZE,2026-01-06,buy,x,50\n"
    _kept_as, r = await shown(client, file, broker)
    assert r.status_code == 200
    text = text_of(r.text)
    assert said in text and f">{button}</button>" in r.text
    assert "1 cannot be brought in, and is left out." in text
    assert "0 are already there, and are left as they are." in text


async def test_with_nothing_to_add_the_button_is_off_and_nothing_is_written(
    client: AsyncClient,
    db: sessionmaker[Session],
    settings: Settings,
    broker: int,
    zzze: Instrument,
) -> None:
    kept_as, r = await shown(client, HEAD + "ZZZE,2026-01-06,buy,x,50\n", broker)
    assert '<button class="btn" disabled>Bring in 0 trades</button>' in r.text
    r = await confirm(client, kept_as, r.text)
    assert r.status_code == 422
    assert "There is nothing to bring in" in r.text
    assert trades(db) == [] and len(kept(settings)) == 1


async def test_a_refused_line_names_its_line_and_why(
    client: AsyncClient, db: sessionmaker[Session], broker: int, zzze: Instrument
) -> None:
    # H14: 30 held, so the sell of 50 on line 5 is refused and the three come in.
    file = (
        H12 + "ZZZE,2026-03-03,sell,50,80\n" + "NOPE,2026-03-03,buy,1,1\n" + "ZZZE,soon,buy,1,1\n"
    )
    kept_as, r = await shown(client, file, broker)
    assert r.status_code == 200
    left = r.text.split('<table class="left-out-rows">', 1)[1].split("</table>", 1)[0]
    rows = [text_of(row) for row in left.split("<tr>")[2:]]
    assert len(rows) == 3
    assert rows[0].strip().startswith("5 ZZZE That sells more than there is")
    assert rows[1].strip().startswith("6 NOPE No stored stock has the ticker NOPE.")
    assert rows[2].strip().startswith("7 ") and "In the column date." in rows[2]
    said = text_of(r.text)
    assert "3 trades will be added." in said
    # Two of the three were read, and then refused: the count does not say otherwise.
    assert "3 cannot be brought in, and are left out." in said
    assert "cannot be read" not in said
    r = await brought(client, kept_as, r.text)
    assert len(trades(db)) == 3
    done = text_of(r.text)
    assert "3 rows could not be brought in, and were left out." in done
    assert "could not be read" not in done


async def test_a_note_with_markup_is_shown_as_text(
    client: AsyncClient, db: sessionmaker[Session], broker: int, zzze: Instrument
) -> None:
    # Review Focus 4: in a header, a symbol, a refused cell and a note, and on Holdings after.
    formula = '=HYPERLINK(""http://evil.example"",""x"")'
    file = (
        f'symbol,date,side,quantity,price,note,"{MARKUP}"\n'
        f'ZZZE,2026-01-05,buy,20,50,"{MARKUP}<b>bold</b>",x\n'
        f'ZZZE,2026-01-06,buy,1,50,"{formula}",x\n'
        f'"<img src=x onerror=alert(1)>",2026-01-05,buy,1,1,,x\n'
        f'ZZZE,2026-01-05,"<i>buy</i>",1,1,,x\n'
    )
    r = await send(client, file, broker)
    assert "<script>alert" not in r.text and "&lt;script&gt;alert(1)&lt;/script&gt;" in r.text
    kept_as = upload_id(r.text)
    r = await client.post(f"{IMPORT}/{kept_as}/preview", data=chosen(r.text))
    assert r.status_code == 200
    for raw in ("<script>alert", "<b>bold", "<img src=x", "<i>buy"):
        assert raw not in r.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;&lt;b&gt;bold&lt;/b&gt;" in r.text
    assert "&lt;img src=x onerror=alert(1)&gt;" in r.text
    assert "=HYPERLINK(" in unescape(r.text)

    await confirm(client, kept_as, r.text)
    with db() as session:
        notes = [row.note for row in session.scalars(select(Transaction).order_by(Transaction.id))]
    # Stored as text, as it was written.
    assert notes == [MARKUP + "<b>bold</b>", '=HYPERLINK("http://evil.example","x")']
    for path in ("/holdings", f"/stocks/{zzze.id}"):
        html = (await client.get(path)).text
        assert "<script>alert" not in html and "<b>bold" not in html


async def test_no_more_than_forty_characters_of_a_cell_are_shown(
    client: AsyncClient, broker: int, zzze: Instrument
) -> None:
    long = "Z" * 300
    file = f"symbol,date,side,quantity,price,{long}\n{long},2026-01-05,{long},1,1,{long}\n"
    r = await send(client, file, broker)
    assert "Z" * 41 not in r.text and "Z" * 40 in r.text
    kept_as = upload_id(r.text)
    r = await client.post(f"{IMPORT}/{kept_as}/preview", data=chosen(r.text))
    assert r.status_code == 200
    assert "Z" * 41 not in r.text


async def test_a_stock_whose_splits_could_not_be_fetched_is_named(
    client: AsyncClient, broker: int, zzze: Instrument, fake_provider: FakeProvider
) -> None:
    # Ruling 186 (M1).
    fake_provider.fail("ZZZE", ProviderUnavailable("made-up words"))
    _kept_as, r = await shown(client, H12, broker)
    assert r.status_code == 200
    said = text_of(r.text)
    assert "The splits of these stocks could not be fetched just now." in said
    assert "may come out differently once the splits are fetched" in said
    assert "<li>ZZZE</li>" in r.text and "made-up words" not in r.text


async def test_a_row_already_there_that_says_something_else_is_told_so(
    client: AsyncClient, db: sessionmaker[Session], broker: int, zzze: Instrument
) -> None:
    # Ruling 186 (M2): equal in the six things, and not in its fees or its note.
    first = "symbol,date,side,quantity,price,fees,note\nZZZE,2026-01-05,buy,20,50,1.5,first\n"
    kept_as, r = await shown(client, first, broker)
    await confirm(client, kept_as, r.text)

    told = "Its fees, what was paid or its note are not as the stored trade has them."
    kept_as, r = await shown(client, first, broker)
    assert "1 is already there, and is left as it is." in text_of(r.text)
    assert "This trade is already there." in r.text and told not in r.text

    other = first.replace("1.5,first", "2.5,first")
    kept_as, r = await shown(client, other, broker)
    assert "This trade is already there." in r.text and told in r.text
    assert "to change it, edit it on the Holdings page" in r.text
    r = await confirm(client, kept_as, r.text)
    with db() as session:
        (row,) = session.scalars(select(Transaction)).all()
        assert row.fees == D("1.5")  # The stored trade is kept.


async def test_of_two_equal_rows_the_one_already_there_is_the_one_that_is_the_same(
    client: AsyncClient, db: sessionmaker[Session], broker: int, zzze: Instrument
) -> None:
    # One stored with fees 1.5. Line 2 says fees 9, line 3 is as the stored trade is.
    head = "symbol,date,side,quantity,price,fees,note\n"
    same = "ZZZE,2026-01-05,buy,20,50,1.5,first\n"
    kept_as, r = await shown(client, head + same, broker)
    await confirm(client, kept_as, r.text)

    kept_as, r = await shown(client, head + "ZZZE,2026-01-05,buy,20,50,9,other\n" + same, broker)
    said = text_of(r.text)
    assert "1 trade will be added." in said and "1 is already there" in said
    left = r.text.split('<table class="left-out-rows">', 1)[1].split("</table>", 1)[0]
    (row,) = [text_of(each) for each in left.split("<tr>")[2:]]
    # Line 3, the identical one, and nothing is said of its fees: they are the same.
    assert row.strip().startswith("3 ZZZE This trade is already there.")
    assert "are not as the stored trade has them" not in r.text
    added = r.text.split("Rows that will be added", 1)[1]
    assert "€9.00" in added and "other" in added

    await confirm(client, kept_as, r.text)
    with db() as session:
        fees = sorted(row.fees for row in session.scalars(select(Transaction)))
    assert fees == [D("1.5"), D(9)]


# --- bringing in -------------------------------------------------------------------------


async def test_bringing_in_twice_adds_once(
    client: AsyncClient,
    db: sessionmaker[Session],
    settings: Settings,
    broker: int,
    zzze: Instrument,
) -> None:
    kept_as, r = await shown(client, H12, broker)
    page = r.text
    assert len(kept(settings)) == 1
    r = await confirm(client, kept_as, page)
    assert r.status_code == 303
    where = r.headers["location"]
    assert kept(settings) == []  # The file is gone once its trades are in.
    # Sent again, as a double-click sends it: the page of what came in, not a sentence
    # saying nothing was, and nothing written twice.
    r = await confirm(client, kept_as, page)
    assert r.status_code == 303 and r.headers["location"] == where
    assert "3 trades were brought in." in text_of((await client.get(where)).text)
    r = await client.post(f"{IMPORT}/{kept_as}", data=chosen(page), headers={"HX-Request": "true"})
    assert r.status_code == 200 and r.headers["HX-Redirect"] == where
    assert len(trades(db)) == 3
    # Another token for the same file is not the one that brought it in: still 404.
    r = await client.post(f"{IMPORT}/{kept_as}", data=chosen(page) | {"token": "0" * 64})
    assert r.status_code == 404

    # Review Focus 1: the same file sent again adds nothing.
    kept_as, r = await shown(client, H12, broker)
    said = text_of(r.text)
    assert "0 trades will be added." in said and "3 are already there" in said


async def test_a_double_click_brings_in_once_and_both_answers_are_the_result(
    client: AsyncClient,
    db: sessionmaker[Session],
    settings: Settings,
    broker: int,
    zzze: Instrument,
) -> None:
    """Bring in is a plain form: a double-click sends it twice, the second while the
    first is still writing, and the browser shows the second answer."""
    kept_as, r = await shown(client, H12, broker)
    first, second = await asyncio.gather(
        confirm(client, kept_as, r.text), confirm(client, kept_as, r.text)
    )
    assert (first.status_code, second.status_code) == (303, 303), text_of(second.text)
    assert first.headers["location"] == second.headers["location"]
    said = text_of((await client.get(second.headers["location"])).text)
    assert "3 trades were brought in." in said
    assert len(trades(db)) == 3
    assert kept(settings) == []


async def test_what_changed_since_it_was_shown_is_not_written(
    client: AsyncClient,
    db: sessionmaker[Session],
    settings: Settings,
    broker: int,
    zzze: Instrument,
) -> None:
    """Ruling 186 (M6): the same file from two tabs. The second is shown the preview
    as it now is, and writes nothing."""
    one, first = await shown(client, H12, broker)
    two, second = await shown(client, H12, broker)
    assert (await confirm(client, one, first.text)).status_code == 303

    r = await confirm(client, two, second.text)
    assert r.status_code == 422
    said = text_of(r.text)
    assert "Something has changed since this was shown, so nothing was brought in." in said
    assert "0 trades will be added." in said and "3 are already there" in said
    assert len(trades(db)) == 3
    assert kept(settings) == [f"{two}.csv"]


async def test_a_preview_is_never_made_from_what_a_page_sends(
    client: AsyncClient, db: sessionmaker[Session], broker: int, zzze: Instrument
) -> None:
    kept_as, r = await shown(client, H12, broker)
    sent = chosen(r.text)
    # A token that is not this preview's: nothing is written.
    r = await client.post(f"{IMPORT}/{kept_as}", data=sent | {"token": "0" * 64})
    assert r.status_code == 422 and trades(db) == []
    r = await client.post(
        f"{IMPORT}/{kept_as}", data={k: v for k, v in sent.items() if k != "token"}
    )
    assert r.status_code == 422 and trades(db) == []
    # Rows sent in the form are nothing: only the kept file is read.
    r = await client.post(
        f"{IMPORT}/{kept_as}", data=sent | {"quantity": "9999", "lines": "ZZZE,2026-01-05,buy,9,9"}
    )
    assert r.status_code == 303
    assert [row[2] for row in trades(db)] == ["20", "20", "10"]


@pytest.mark.parametrize(
    "bad",
    ["..%2Fstocker", "0123456789abcdef0123456789abcde", "0123456789ABCDEF0123456789ABCDEF", "x"],
)
async def test_an_upload_id_that_is_no_id_is_404(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    def looked(self: Path) -> bytes:
        raise AssertionError("a file was looked for")

    monkeypatch.setattr(Path, "read_bytes", looked)
    monkeypatch.setattr(Path, "unlink", looked)
    assert (await client.post(f"{IMPORT}/{bad}/preview", data={})).status_code == 404
    assert (await client.post(f"{IMPORT}/{bad}", data={})).status_code == 404
    assert (await client.delete(f"{IMPORT}/{bad}")).status_code == 404


async def test_an_id_with_no_file_is_404(client: AsyncClient) -> None:
    gone = "0123456789abcdef" * 2
    assert (await client.post(f"{IMPORT}/{gone}/preview", data={})).status_code == 404
    assert (await client.post(f"{IMPORT}/{gone}", data={})).status_code == 404


async def test_an_upload_left_a_day_is_removed(
    client: AsyncClient, app: FastAPI, settings: Settings, broker: int
) -> None:
    start = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
    app.state.clock = At(start)
    first = upload_id((await send(client, H12, broker)).text)
    # Whatever else is in the folder is a person's own, and is left.
    own = settings.data_dir / routes_import.IMPORTS / "mine.csv"
    own.write_text("mine")
    os.utime(own, (0, 0))

    app.state.clock = At(start + routes_import.STAGED_FOR - timedelta(minutes=1))
    second = upload_id((await send(client, H12, broker)).text)
    assert kept(settings) == sorted([f"{first}.csv", f"{second}.csv", "mine.csv"])

    app.state.clock = At(start + routes_import.STAGED_FOR + timedelta(minutes=1))
    third = upload_id((await send(client, H12, broker)).text)
    assert kept(settings) == sorted([f"{second}.csv", f"{third}.csv", "mine.csv"])
    assert (await client.post(f"{IMPORT}/{first}/preview", data={})).status_code == 404
    assert timedelta(hours=24) == routes_import.STAGED_FOR


async def test_an_upload_left_a_day_is_removed_at_the_start(settings: Settings) -> None:
    folder = settings.data_dir / routes_import.IMPORTS
    folder.mkdir(parents=True)
    old, young = folder / ("a" * 32 + ".csv"), folder / ("b" * 32 + ".csv")
    for one in (old, young):
        one.write_text(H12)
    long_ago = datetime.now(UTC).timestamp() - 25 * 3600
    os.utime(old, (long_ago, long_ago))
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        assert kept(settings) == [young.name]


async def test_no_more_than_twenty_files_are_kept(
    client: AsyncClient, settings: Settings, broker: int
) -> None:
    first = upload_id((await send(client, H12, broker)).text)
    for _each in range(routes_import.MAX_STAGED):
        await send(client, H12, broker)
    names = kept(settings)
    assert len(names) == routes_import.MAX_STAGED and f"{first}.csv" not in names


async def test_the_file_is_kept_for_its_owner_alone(
    client: AsyncClient, settings: Settings, broker: int
) -> None:
    kept_as = upload_id((await send(client, H12, broker)).text)
    folder = settings.data_dir / routes_import.IMPORTS
    assert (folder / f"{kept_as}.csv").stat().st_mode & 0o777 == 0o600
    assert folder.stat().st_mode & 0o777 == 0o700
    assert (folder / f"{kept_as}.csv").read_bytes() == H12.encode()


async def test_start_again_removes_the_file(
    client: AsyncClient, settings: Settings, broker: int
) -> None:
    r = await send(client, H12, broker)
    kept_as = upload_id(r.text)
    assert f'hx-delete="/import/{kept_as}"' in r.text
    r = await client.delete(f"{IMPORT}/{kept_as}")
    assert r.status_code == 204 and r.headers["HX-Redirect"] == "/import"
    assert kept(settings) == []
    # Gone already: the same answer.
    assert (await client.delete(f"{IMPORT}/{kept_as}")).status_code == 204


async def test_another_website_can_send_nothing_here(app: FastAPI, broker: int) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Origin": "http://evil.example"},
    ) as c:
        assert (await send(c, H12, broker)).status_code == 403


async def test_the_answer_does_not_wait_for_what_follows(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    broker: int,
    zzze: Instrument,
) -> None:
    release = asyncio.Event()
    followed: list[Collection[int]] = []
    real = after_trade.after_import

    async def slow(layer: DataLayer, ids: Collection[int], *, rates: bool = True) -> Followed:
        await release.wait()
        result = await real(layer, ids, rates=rates)
        followed.append(ids)
        return result

    monkeypatch.setattr(after_trade, "after_import", slow)
    kept_as, r = await shown(client, H12, broker)
    r = await confirm(client, kept_as, r.text)
    # The answer is here, the trades are stored, and what follows has not finished.
    assert r.status_code == 303 and len(trades(db)) == 3
    assert followed == []
    release.set()
    for _wait in range(200):
        if followed:
            break
        await asyncio.sleep(0.01)
    assert followed == [frozenset({zzze.id})]


async def test_bringing_trades_in_arms_no_alert(
    client: AsyncClient,
    db: sessionmaker[Session],
    broker: int,
    add_alert: Callable[..., int],
    fake_provider: FakeProvider,
) -> None:
    add_alert(status="paused")
    add_alert(status="fired")
    fake_provider.set_quote("VOW3.DE", D("69.36"), "EUR")

    def alerts() -> list[tuple[object, ...]]:
        with db() as session:
            return [
                (a.id, a.status, a.armed, a.threshold, a.last_fired_at)
                for a in session.scalars(select(Alert).order_by(Alert.id))
            ]

    before = alerts()
    file = HEAD + "VOW3.DE,2026-01-05,buy,20,50\n"
    kept_as, r = await shown(client, file, broker)
    r = await confirm(client, kept_as, r.text)
    assert r.status_code == 303
    assert alerts() == before


# --- the sample file ---------------------------------------------------------------------


def test_the_sample_file_reads_with_nothing_asked_but_pence() -> None:
    """Ruling 183: the sample must not have exactly the columns of stocker's own
    export, or a sample filled in by hand in pence would never be asked about pence."""
    raw = (Path(STATIC_DIR) / "sample-trades.csv").read_bytes()
    table = csv_reader.read_table(raw)
    assert tuple(table.header) != export.CSV_COLUMNS
    assert not csv_reader.is_stockers_own(table)
    assert trade_import.pence_answer(table, None) is None
    found = csv_reader.guess(table)
    assert set(found.mapping) >= csv_reader.REQUIRED
    assert len(found.mapping) == len(table.header)  # Every column is matched by its name.
    read = trade_import.readings(table, found.mapping)
    assert read.choices is not None and not read.asks_date and not read.asks_sign
    rows = csv_reader.read_rows(table, read.choices)
    assert rows and all(isinstance(row, csv_reader.TradeRow) for row in rows)
    # Made-up stocks only.
    assert {
        row.symbol.split(":")[1][:3] for row in rows if isinstance(row, csv_reader.TradeRow)
    } == {"ZZZ"}


async def test_the_sample_filled_in_in_pence_is_asked_about_pence(
    client: AsyncClient, broker: int, zzzp: Instrument
) -> None:
    assert (await client.get("/static/sample-trades.csv")).status_code == 200
    head = (Path(STATIC_DIR) / "sample-trades.csv").read_text().splitlines()[0]
    file = head + "\nZZZP,2026-01-05,buy,20,74.2,0,\n"
    _kept_as, r = await shown(client, file, broker)
    assert r.status_code == 422
    assert "Prices of shares quoted in pence are written in" in r.text


async def test_a_long_note_is_shown_cut_and_stored_whole(
    client: AsyncClient, db: sessionmaker[Session], broker: int, zzze: Instrument
) -> None:
    note = "n" * 300
    file = f"symbol,date,side,quantity,price,note\nZZZE,2026-01-05,buy,1,1,{note}\n"
    kept_as, r = await shown(client, file, broker)
    assert "n" * 80 + "…" in r.text and "n" * 81 not in r.text
    await confirm(client, kept_as, r.text)
    with db() as session:
        assert session.scalars(select(Transaction.note)).one() == note


# --- what came in, read again ------------------------------------------------------------


async def test_a_bring_in_answers_with_an_address_that_can_be_reloaded(
    client: AsyncClient, db: sessionmaker[Session], broker: int, zzze: Instrument
) -> None:
    # W-5, J13: three trades, once.
    kept_as, r = await shown(client, H12 + "ZZZE,2026-03-03,sell,x,80\n", broker)
    r = await confirm(client, kept_as, r.text)
    assert r.status_code == 303 and r.text == ""
    where = r.headers["location"]
    for _time in range(2):
        r = await client.get(where)
        assert r.status_code == 200
        said = text_of(r.text)
        assert "3 trades were brought in." in said
        assert "1 row could not be brought in, and was left out." in said
        assert "already there" not in said
        assert 'href="/holdings"' in r.text and 'href="/import"' in r.text
        # Nothing on the page sends anything again.
        assert "<form" not in section_of(r.text) and "Step " not in said
    assert len(trades(db)) == 3


async def test_an_htmx_bring_in_is_sent_to_the_result_address(
    client: AsyncClient, db: sessionmaker[Session], broker: int, zzze: Instrument
) -> None:
    # Ruling 206: a 303 would be followed inside the swap.
    kept_as, r = await shown(client, H12, broker)
    r = await client.post(
        f"{IMPORT}/{kept_as}", data=chosen(r.text), headers={"HX-Request": "true"}
    )
    assert r.status_code == 200 and r.content == b""
    assert "location" not in r.headers
    where = r.headers["HX-Redirect"]
    assert DONE.fullmatch(where) is not None
    assert len(trades(db)) == 3
    assert "3 trades were brought in." in text_of((await client.get(where)).text)


@pytest.mark.parametrize("result_id", ["0" * 32, "f" * 32, "nothing", "A" * 32, "0" * 33, "%2e%2e"])
async def test_a_result_no_longer_kept_says_so(
    client: AsyncClient, broker: int, result_id: str
) -> None:
    r = await client.get(f"{IMPORT}/done/{result_id}")
    assert r.status_code == 200
    said = text_of(r.text)
    assert NOT_KEPT in said
    assert "brought in." not in said and "was left" not in said
    assert 'href="/holdings"' in r.text


async def test_a_result_pushed_out_by_twenty_more_says_so(
    client: AsyncClient, app: FastAPI, broker: int, zzze: Instrument
) -> None:
    kept_as, r = await shown(client, H12, broker)
    where = (await confirm(client, kept_as, r.text)).headers["location"]
    for _more in range(results.KEPT):
        app.state.results.keep(object())
    r = await client.get(where)
    assert r.status_code == 200 and NOT_KEPT in text_of(r.text)


async def test_a_result_of_another_kind_is_not_shown_as_trades(
    client: AsyncClient, app: FastAPI, broker: int
) -> None:
    other = app.state.results.keep(object())
    r = await client.get(f"{IMPORT}/done/{other}")
    assert r.status_code == 200 and NOT_KEPT in text_of(r.text)


async def test_a_result_address_holds_nothing_of_the_file(
    client: AsyncClient, broker: int, zzze: Instrument
) -> None:
    file = HEAD.replace("price", "price,note") + "ZZZE,2026-01-05,buy,20,50,secretnote\n"
    kept_as, r = await shown(client, file, broker)
    r = await confirm(client, kept_as, r.text)
    where = r.headers["location"]
    assert DONE.fullmatch(where) is not None
    # Not the name the file was kept under either: that one is spent.
    assert kept_as not in where
    assert "secretnote" not in (await client.get(where)).text


async def test_a_result_is_behind_the_gate(settings: Settings, tmp_path: Path) -> None:
    locked = create_app(
        settings.model_copy(update={"password": "correct horse", "data_dir": tmp_path / "locked"})
    )
    async with (
        locked.router.lifespan_context(locked),
        AsyncClient(
            transport=ASGITransport(app=locked),
            base_url="http://localhost",
            headers={"Origin": "http://localhost"},
        ) as c,
    ):
        kept_as = locked.state.results.keep(routes_import.Brought(3, 0, 0))
        r = await c.get(f"{IMPORT}/done/{kept_as}")
        assert r.status_code == 303 and r.headers["location"].startswith("/login")
        assert "brought in" not in r.text


# --- counts, as the locale writes them ---------------------------------------------------


@pytest.mark.parametrize(("locale", "written"), [("en_GB", "2,000"), ("de_DE", "2.000")])
async def test_two_thousand_is_written_as_the_locale_writes_it(
    client: AsyncClient,
    app: FastAPI,
    db: sessionmaker[Session],
    settings: Settings,
    broker: int,
    zzze: Instrument,
    locale: str,
    written: str,
) -> None:
    # W-6. The most rows a file may have.
    app.state.settings = settings.model_copy(update={"locale": locale})
    day = datetime(2020, 1, 1).date()
    file = HEAD + "".join(
        f"ZZZE,{(day + timedelta(days=number)).isoformat()},buy,1,50\n"
        for number in range(csv_reader.MAX_ROWS)
    )
    kept_as, r = await shown(client, file, broker)
    assert r.status_code == 200
    said = text_of(r.text)
    assert f"{written} trades will be added." in said
    assert f">Bring in {written} trades</button>" in r.text
    r = await brought(client, kept_as, r.text)
    assert f"{written} trades were brought in." in text_of(r.text)
    assert len(trades(db)) == csv_reader.MAX_ROWS


def test_the_counts_of_rows_left_are_written_as_the_locale_writes_them() -> None:
    said = routes_import.done_sentences(routes_import.Brought(1000, 2000, 3000), "de_DE")
    assert said == [
        "1.000 trades were brought in.",
        "2.000 rows were already there, and were left as they are.",
        "3.000 rows could not be brought in, and were left out.",
    ]
