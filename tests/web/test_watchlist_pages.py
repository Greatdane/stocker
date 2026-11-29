"""The Watchlists page: which list, a row for each stock on it, and the lists themselves.

Every symbol, name, price and rate is made up. Times are in UTC.
"""

import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from html import unescape

import money_data
import pytest
import time_machine
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.datalayer import DataLayer
from stocker.db.models import (
    Alert,
    CorporateAction,
    Instrument,
    Portfolio,
    Watchlist,
    WatchlistItem,
)
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.types import Bar, BarSeries, SearchHit
from stocker.providers.fake import FakeProvider
from stocker.services import user_settings, watchlists
from stocker.services.history import DAILY_START
from stocker.services.instruments import instrument_refs
from stocker.services.pins import add_pin

# A Friday afternoon: New York is open, Frankfurt has closed.
FRIDAY = datetime(2026, 3, 6, 16, 30, tzinfo=UTC)
SATURDAY = datetime(2026, 3, 7, 12, 0, tzinfo=UTC)
HX = {"HX-Request": "true"}
PAGE = "#watchlists-page"

AddStock = Callable[..., Instrument]


def text_of(html: str) -> str:
    """What a page says, with its tags taken out and its spaces brought together."""
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def make_list(db: sessionmaker[Session], name: str, *stocks: Instrument) -> int:
    with db.begin() as session:
        made = watchlists.create_watchlist(session, name, now=FRIDAY)
        for stock in stocks:
            watchlists.add_item(session, made.id, stock.id, now=FRIDAY)
        return made.id


def lists(db: sessionmaker[Session]) -> list[str]:
    with db() as session:
        return [row.name for row in session.scalars(select(Watchlist).order_by(Watchlist.id))]


def on(db: sessionmaker[Session], watchlist_id: int) -> list[str]:
    """The tickers on a list, in its order."""
    with db() as session:
        return [each.ticker for each in watchlists.items(session, watchlist_id)]


def row_of(html: str, instrument_id: int) -> str:
    """The part of a page that is one stock's own row."""
    opening = f'<tbody id="watch-{instrument_id}">'
    assert opening in html
    return html.split(opening, 1)[1].split("</tbody>", 1)[0]


def rows_in(html: str) -> list[int]:
    """The stocks a page has a row for, in the order of the rows."""
    return [int(found) for found in re.findall(r'<tbody id="watch-([0-9]+)">', html)]


async def store_closes(
    data: DataLayer, db: sessionmaker[Session], fake: FakeProvider, stock: Instrument, *closes: str
) -> None:
    """Daily closes of the stock, the last of them yesterday's, as the application stores them."""
    now = datetime.now(UTC)
    days = [now.date() - timedelta(days=len(closes) - n) for n in range(len(closes))]
    fake.set_history(
        stock.ticker,
        BarSeries(
            symbol=stock.ticker,
            interval="1d",
            currency=stock.quote_currency,
            bars=tuple(
                Bar(
                    ts=datetime(day.year, day.month, day.day, tzinfo=UTC),
                    open=D(close),
                    high=D(close),
                    low=D(close),
                    close=D(close),
                    volume=1000,
                )
                for day, close in zip(days, closes, strict=True)
            ),
            adjusted_through=now.date(),
            source="fake",
        ),
    )
    with db() as session:
        ref = instrument_refs(session, [stock.id])[stock.id]
    await data.history.get(ref, "1d", DAILY_START, now)


def alert(
    db: sessionmaker[Session],
    instrument_id: int,
    direction: str,
    threshold: str,
    *,
    follow: str | None = None,
    known: bool = True,
    armed: bool = True,
    status: str = "active",
) -> None:
    with db.begin() as session:
        session.add(
            Alert(
                status=status,
                user_id=1,
                instrument_id=instrument_id,
                kind="pct_day"
                if direction == "moves"
                else "price"
                if follow is None
                else "pct_cost",
                direction=direction,
                threshold=D(threshold),
                original_threshold=D(threshold),
                created_at=FRIDAY,
                follow_pct=None if follow is None else D(follow),
                target_known=known,
                armed=armed,
                after_fire="spend" if armed else "keep",
            )
        )


# --- no list yet ---------------------------------------------------------------------------


async def test_no_lists_says_how_to_start(client: AsyncClient) -> None:
    r = await client.get("/watchlists")
    assert r.status_code == 200
    assert "Make a list to start watching stocks." in r.text
    # The form is there, and open: it is the page's whole point.
    assert 'hx-post="/watchlists"' in r.text and 'action="/watchlists"' in r.text
    assert '<details id="watchlist-add" open>' in r.text
    assert 'id="watchlist-table"' not in r.text and 'name="then"' not in r.text
    assert 'href="/watchlists" class="here" aria-current="page"' in r.text


# --- the lists themselves ------------------------------------------------------------------


async def test_lists_can_be_made_renamed_and_deleted_and_the_stocks_stay(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    r = await client.post("/watchlists", data={"name": "  Makers "}, headers=HX)
    assert r.status_code == 200 and lists(db) == ["Makers"]
    # The page's own part, on the new list, which can now be added to.
    assert r.text.lstrip().startswith('<div id="watchlists-page"') and "<html" not in r.text
    assert r.headers["HX-Push-Url"] == "/watchlists?list=1"
    assert '<a href="/watchlists?list=1" class="on" aria-current="true">Makers (0)</a>' in r.text
    assert "Nothing is on this list yet." in r.text
    assert '<input type="hidden" name="then" value="watchlist:1">' in r.text

    # The same name in other capitals: refused beside the field, and what was typed is kept.
    r = await client.post("/watchlists", data={"name": "makers"}, headers=HX)
    assert r.status_code == 422 and "There is already a watchlist called Makers." in r.text
    assert 'value="makers"' in r.text and 'aria-invalid="true"' in r.text
    assert "HX-Push-Url" not in r.headers
    r = await client.post("/watchlists", data={"name": "   "}, headers=HX)
    assert r.status_code == 422 and "A watchlist needs a name." in r.text
    assert lists(db) == ["Makers"]

    stock = add_stock("ZZZA", "Made-up Maker")
    other = make_list(db, "Others", stock)
    with db.begin() as session:
        watchlists.add_item(session, 1, stock.id, now=FRIDAY)

    r = await client.post("/watchlists/1", data={"name": "Bakers", "list": "1"}, headers=HX)
    assert r.status_code == 200 and lists(db) == ["Bakers", "Others"]
    assert '<a href="/watchlists?list=1" class="on" aria-current="true">Bakers (1)</a>' in r.text
    r = await client.post("/watchlists/1", data={"name": "others", "list": "1"}, headers=HX)
    assert r.status_code == 422 and "There is already a watchlist called Others." in r.text
    assert 'value="others"' in r.text and lists(db) == ["Bakers", "Others"]
    # A list deleted in another tab: said with 422, the one refusal HTMX puts on the page.
    r = await client.post("/watchlists/99", data={"name": "Nobody"}, headers=HX)
    assert r.status_code == 422 and "That watchlist is no longer there." in r.text

    # Deleting is asked about first, by the browser, in a sentence a translator sees.
    page = (await client.get("/watchlists?list=1")).text
    assert 'hx-delete="/watchlists/1?list=1"' in page
    assert (
        'hx-confirm="Delete Bakers? The stocks on it stay stored, and stay on your other lists."'
        in page
    )
    r = await client.delete("/watchlists/1?list=1", headers=HX)
    assert r.status_code == 200 and lists(db) == ["Others"]
    # The list that was shown is gone: the page is of all of them, and so is the address.
    assert r.headers["HX-Push-Url"] == "/watchlists"
    assert "Bakers" not in r.text
    # The stock is stored still, and is where it was on the other list.
    with db() as session:
        assert session.get(Instrument, stock.id) is not None
    assert on(db, other) == ["ZZZA"] and rows_in(r.text) == [stock.id]
    assert (await client.delete("/watchlists/1", headers=HX)).status_code == 404


async def test_without_scripts_a_form_is_answered_with_the_page(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    r = await client.post("/watchlists", data={"name": "Makers"})
    assert (r.status_code, r.headers["location"]) == (303, "/watchlists?list=1")
    r = await client.post("/watchlists", data={"name": "Makers"})
    assert r.status_code == 422 and "<html" in r.text
    assert "There is already a watchlist called Makers." in r.text
    r = await client.post("/watchlists/1", data={"name": "Bakers", "list": "1", "sort": "name"})
    assert (r.status_code, r.headers["location"]) == (303, "/watchlists?list=1&sort=name")
    assert lists(db) == ["Bakers"]
    stock = add_stock("ZZZA")
    r = await client.post("/watchlists/1/items", data={"instrument_id": str(stock.id)})
    assert (r.status_code, r.headers["location"]) == (303, "/watchlists?list=1")
    assert on(db, 1) == ["ZZZA"]


async def test_a_list_that_is_not_there_is_not_found(client: AsyncClient) -> None:
    assert (await client.get("/watchlists?list=7")).status_code == 404


# --- what is on a list ---------------------------------------------------------------------


async def test_a_stock_can_be_on_two_lists_and_all_shows_it_once(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    a, b, c = (add_stock(f"ZZZ{letter}", f"Made-up {letter}") for letter in "ABC")
    first = make_list(db, "First", b, a)
    second = make_list(db, "Second", a, c)

    everything = (await client.get("/watchlists")).text
    # In the order of the lists, each where it first comes.
    assert rows_in(everything) == [b.id, a.id, c.id]
    assert '<a href="/watchlists" class="on" aria-current="true">All</a>' in everything
    assert f'<a href="/watchlists?list={first}">First (2)</a>' in everything
    assert f'<a href="/watchlists?list={second}">Second (2)</a>' in everything
    # Nothing is moved or removed from all of the lists at once.
    assert "Move earlier" not in everything and "Remove" not in text_of(everything)

    assert rows_in((await client.get(f"/watchlists?list={second}")).text) == [a.id, c.id]


async def test_adding_from_search_stores_the_stock_and_puts_it_on_the_list(
    client: AsyncClient, db: sessionmaker[Session], vow: FakeProvider, add_stock: AddStock
) -> None:
    stored = add_stock("ZZZA", "Made-up Maker")
    makers = make_list(db, "Makers")
    vow.set_search(
        "volks",
        [
            SearchHit(
                symbol="VOW3.DE",
                name="Volkswagen AG",
                kind="share",
                exchange_code=None,
                exchange_name="Made-up Exchange",
                source="fake",
            )
        ],
    )
    then = f"watchlist:{makers}"

    # The page of a list has the search in it, which carries where a pick is to go.
    page = (await client.get(f"/watchlists?list={makers}")).text
    assert f'<input type="hidden" name="then" value="{then}">' in page
    assert 'hx-get="/search"' in page and '<div id="results">' in page

    # A hit that is not stored is stored and put on the list in one go.
    r = await client.get("/search", params={"q": "volks", "then": then})
    assert f'<input type="hidden" name="then" value="{then}">' in r.text
    sent = {"provider": "fake", "symbol": "VOW3.DE", "then": then}
    r = await client.post("/stocks/open", data=sent)
    assert (r.status_code, r.headers["location"]) == (303, f"/watchlists?list={makers}")
    assert on(db, makers) == ["VOW3.DE"]

    # One that is stored is not a link, which could change nothing: it is a form.
    r = await client.get("/search", params={"q": "maker", "then": then, "local": "1"}, headers=HX)
    assert f'<form method="post" action="/watchlists/{makers}/items">' in r.text
    assert f'<input type="hidden" name="instrument_id" value="{stored.id}">' in r.text
    assert f'href="/stocks/{stored.id}"' not in r.text
    r = await client.post(f"/watchlists/{makers}/items", data={"instrument_id": str(stored.id)})
    assert (r.status_code, r.headers["location"]) == (303, f"/watchlists?list={makers}")
    assert on(db, makers) == ["VOW3.DE", "ZZZA"]

    # A stock already on the list changes nothing, by either way.
    r = await client.post("/stocks/open", data=sent)
    assert (r.status_code, r.headers["location"]) == (303, f"/watchlists?list={makers}")
    r = await client.post(
        f"/watchlists/{makers}/items", data={"instrument_id": str(stored.id)}, headers=HX
    )
    assert r.status_code == 200 and on(db, makers) == ["VOW3.DE", "ZZZA"]
    # Without the list, a match is a link to its own page, as before.
    r = await client.get("/search", params={"q": "maker"})
    assert f'href="/stocks/{stored.id}"' in r.text and "/items" not in r.text


async def test_nothing_is_stored_for_a_list_that_is_not_there(
    client: AsyncClient, db: sessionmaker[Session], vow: FakeProvider, add_stock: AddStock
) -> None:
    sent = {"provider": "fake", "symbol": "VOW3.DE", "then": "watchlist:5"}
    r = await client.post("/stocks/open", data=sent)
    assert r.status_code == 404 and "That watchlist is no longer there." in r.text
    with db() as session:
        assert session.scalars(select(Instrument)).all() == []

    stock = add_stock("ZZZA")
    makers = make_list(db, "Makers")
    r = await client.post("/watchlists/5/items", data={"instrument_id": str(stock.id)}, headers=HX)
    assert r.status_code == 422 and "That watchlist is no longer there." in r.text
    r = await client.post(f"/watchlists/{makers}/items", data={"instrument_id": "99"}, headers=HX)
    assert r.status_code == 422 and "That instrument is not stored." in r.text
    long = {"instrument_id": str(stock.id), "note": "x" * 201}
    r = await client.post(f"/watchlists/{makers}/items", data=long, headers=HX)
    assert r.status_code == 422 and "Keep the note to 200 characters or fewer." in r.text
    assert on(db, makers) == []


async def test_a_note_is_kept_with_the_stock_and_shown_in_its_row(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    stock = add_stock("ZZZA")
    makers = make_list(db, "Makers")
    sent = {"instrument_id": str(stock.id), "note": " wait for <90> "}
    r = await client.post(f"/watchlists/{makers}/items", data=sent, headers=HX)
    assert r.status_code == 200
    assert "wait for &lt;90&gt;" in row_of(r.text, stock.id)


def note_on(db: sessionmaker[Session], watchlist_id: int, instrument_id: int) -> str:
    with db() as session:
        return session.get_one(WatchlistItem, (watchlist_id, instrument_id)).note


async def test_a_note_typed_in_the_row_is_shown_in_it(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    a, b = add_stock("ZZZA", "Made-up Maker"), add_stock("ZZZB", "Made-up Baker")
    makers = make_list(db, "Makers", a, b)
    one = f"/watchlists/{makers}/items/{a.id}/note"

    # With no note, the row offers one; nothing is open before it is asked for.
    page = (await client.get(f"/watchlists?list={makers}&sort=name")).text
    row = row_of(page, a.id)
    assert "Add a note" in text_of(row) and "<form" not in row.split('data-label="Note"')[1][:400]
    opens = f"/watchlists?list={makers}&amp;sort=name&amp;note={a.id}"
    assert f'href="{opens}#watch-{a.id}"' in row
    assert f'hx-get="{opens}" hx-target="#watchlist-table" hx-swap="outerHTML"' in row

    # Asked for, one field opens in that row and in no other.
    asked = {**HX, "HX-Target": "watchlist-table"}
    r = await client.get(f"/watchlists?list={makers}&sort=name&note={a.id}", headers=asked)
    assert r.text.lstrip().startswith('<section id="watchlist-table"')
    row = row_of(r.text, a.id)
    assert f'<form class="form" method="post" action="{one}" hx-post="{one}"' in row
    assert '<input type="hidden" name="sort" value="name">' in row
    assert 'name="note" type="text" value="" maxlength="200"' in row
    assert "Save the note" in row and "Cancel" in row and "Add a note" not in text_of(row)
    assert 'name="note"' not in row_of(r.text, b.id)
    # Without scripts the same address is the whole page, the field open in it.
    whole = (await client.get(f"/watchlists?list={makers}&note={a.id}")).text
    assert "<!doctype html>" in whole.lower() and f'action="{one}"' in row_of(whole, a.id)

    # Saved, it is in the row, without the spaces around it; the page is where it was.
    r = await client.post(one, data={"note": "  wait for 90  ", "sort": "name"}, headers=HX)
    assert (
        r.status_code == 200 and r.headers["HX-Push-Url"] == f"/watchlists?list={makers}&sort=name"
    )
    row = row_of(r.text, a.id)
    assert '<span class="note">wait for 90</span>' in row and 'name="note"' not in row
    assert "Change" in text_of(row) and "Add a note" not in text_of(row)
    assert note_on(db, makers, a.id) == "wait for 90" and note_on(db, makers, b.id) == ""

    # Changed: the field opens with what is stored.
    r = await client.get(f"/watchlists?list={makers}&note={a.id}", headers=asked)
    assert 'name="note" type="text" value="wait for 90"' in row_of(r.text, a.id)
    r = await client.post(one, data={"note": "sell above 120"})
    assert (r.status_code, r.headers["location"]) == (303, f"/watchlists?list={makers}")
    assert note_on(db, makers, a.id) == "sell above 120"

    # An empty note takes it away.
    r = await client.post(one, data={"note": "   "}, headers=HX)
    assert r.status_code == 200 and "Add a note" in text_of(row_of(r.text, a.id))
    assert note_on(db, makers, a.id) == ""


async def test_a_note_of_201_characters_is_refused_and_200_is_kept(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    a, b = add_stock("ZZZA", "Made-up Maker"), add_stock("ZZZB", "Made-up Baker")
    makers = make_list(db, "Makers", a)
    one = f"/watchlists/{makers}/items/{a.id}/note"
    await client.post(one, data={"note": "as it was"})

    for headers in (HX, {}):
        r = await client.post(one, data={"note": "y" * 201}, headers=headers)
        assert r.status_code == 422
        row = row_of(r.text, a.id)
        # The sentence is beside the field, which still has what was typed.
        assert f'value="{"y" * 201}"' in row and 'aria-invalid="true"' in row
        assert f'<p class="error" id="note-{a.id}-error">' in row
        assert "Keep the note to 200 characters or fewer." in text_of(row)
        assert note_on(db, makers, a.id) == "as it was"

    # The spaces around it are not counted: they are not kept.
    r = await client.post(one, data={"note": "  " + "y" * 200 + "  "}, headers=HX)
    assert r.status_code == 200 and note_on(db, makers, a.id) == "y" * 200
    assert f'<span class="note">{"y" * 200}</span>' in row_of(r.text, a.id)

    # A stock that is not on the list has no note to change, and no list is made up.
    r = await client.post(f"/watchlists/{makers}/items/{b.id}/note", data={"note": "x"}, headers=HX)
    assert r.status_code == 422 and "ZZZB is not on Makers." in text_of(r.text)
    r = await client.post(f"/watchlists/9/items/{a.id}/note", data={"note": "x"}, headers=HX)
    assert r.status_code == 422 and "That watchlist is no longer there." in text_of(r.text)
    assert on(db, makers) == ["ZZZA"] and lists(db) == ["Makers"]


async def test_a_note_with_markup_in_it_is_shown_as_text(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    stock = add_stock("ZZZA", "Made-up Maker")
    makers = make_list(db, "Makers", stock)
    typed = '<b>x</b> "quoted" <script>alert(1)</script>'
    one = f"/watchlists/{makers}/items/{stock.id}/note"

    r = await client.post(one, data={"note": typed}, headers=HX)
    assert r.status_code == 200 and note_on(db, makers, stock.id) == typed
    for page in (r.text, (await client.get("/watchlists")).text):
        row = row_of(page, stock.id)
        assert "&lt;b&gt;x&lt;/b&gt;" in row and "&lt;script&gt;" in row
        assert "<b>" not in row and "<script" not in row
    # In the field it is changed in, too, and in one that was refused.
    opened = (await client.get(f"/watchlists?list={makers}&note={stock.id}")).text
    refused = (await client.post(one, data={"note": typed + "y" * 200}, headers=HX)).text
    for page in (opened, refused):
        row = row_of(page, stock.id)
        assert 'value="&lt;b&gt;x&lt;/b&gt; &#34;quoted&#34; &lt;script&gt;' in row
        assert "<b>" not in row and "<script" not in row


async def test_under_all_a_note_links_to_its_list(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    a, b, c = add_stock("ZZZA", "Maker"), add_stock("ZZZB", "Baker"), add_stock("ZZZC", "Carter")
    first = make_list(db, "First", a, b, c)
    second = make_list(db, "Second <2>", a, b)
    with db.begin() as session:
        # On both lists with a note on each; with one on the second only; with none.
        watchlists.set_note(session, first, a.id, "from the first")
        watchlists.set_note(session, second, a.id, "from the second")
        watchlists.set_note(session, second, b.id, "only on the second")

    page = (await client.get("/watchlists?sort=name")).text
    row = row_of(page, a.id)
    # The first note there is, in the lists' order, and the way to the list it is from.
    assert '<span class="note">from the first</span>' in row and "from the second" not in row
    assert f'<a class="act" href="/watchlists?list={first}#watch-{a.id}"' in row
    assert "from the first On First" in text_of(row)
    row = row_of(page, b.id)
    assert '<span class="note">only on the second</span>' in row
    assert f'<a class="act" href="/watchlists?list={second}#watch-{b.id}"' in row
    assert "On Second &lt;2&gt;" in row
    assert f"list={first}" not in row
    # It is not changed here: a stock can carry another note on each list.
    assert "Add a note" not in text_of(page) and "Change" not in text_of(row_of(page, a.id))
    assert "/note" not in page and "note=" not in page
    assert "/watchlists?list=" not in row_of(page, c.id)
    # Asking for a field under "All" opens none.
    page = (await client.get(f"/watchlists?note={a.id}")).text
    assert 'name="note"' not in page

    # On its own list each note is its own.
    assert "from the second" in row_of((await client.get(f"/watchlists?list={second}")).text, a.id)


async def test_a_refresh_leaves_an_open_note_field_alone(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    stock = add_stock("ZZZO", "Made-up Open", currency="USD", mic="XNYS")
    makers = make_list(db, "Makers", stock)
    fake_provider.set_quote("ZZZO", D("99"), "USD", as_of=FRIDAY)
    asked = {**HX, "HX-Target": "watchlist-table"}
    one = f"/watchlists/{makers}/items/{stock.id}/note"
    with time_machine.travel(FRIDAY, tick=False):
        # New York is open: the table asks for itself again.
        table = (await client.get(f"/watchlists?list={makers}", headers=asked)).text
        assert 'hx-trigger="every 120s"' in table
        # Opening the field takes the place of a refresh that is on its way.
        assert 'hx-sync="#watchlist-table:replace"' in row_of(table, stock.id)

        # With a field open it does not: nothing comes to put itself in the field's place.
        for page in (
            (await client.get(f"/watchlists?list={makers}&note={stock.id}", headers=asked)).text,
            (await client.get(f"/watchlists?list={makers}&note={stock.id}")).text,
            (await client.post(one, data={"note": "y" * 201}, headers=HX)).text,
        ):
            assert 'name="note"' in row_of(page, stock.id)
            assert "hx-trigger" not in page.split('<section id="watchlist-table"')[1].split(">")[0]

        # A field asked for on a stock that is not on the list opens nothing and stops nothing.
        table = (await client.get(f"/watchlists?list={makers}&note=99", headers=asked)).text
        assert 'hx-trigger="every 120s"' in table and 'name="note"' not in table
        r = await client.get(f"/watchlists?list={makers}&note=x")
        assert r.status_code == 200 and 'name="note"' not in r.text

        # Saved or given up, it asks for itself again.
        r = await client.post(one, data={"note": "wait for 90"}, headers=HX)
        assert 'hx-trigger="every 120s"' in r.text and 'name="note"' not in r.text
        cancel = f'href="/watchlists?list={makers}" hx-get="/watchlists?list={makers}"'
        opened = (
            await client.get(f"/watchlists?list={makers}&note={stock.id}", headers=asked)
        ).text
        assert cancel in row_of(opened, stock.id)


async def test_a_stock_can_be_put_on_a_list_with_a_note_from_the_search(
    client: AsyncClient, db: sessionmaker[Session], vow: FakeProvider, add_stock: AddStock
) -> None:
    stored = add_stock("ZZZA", "Made-up Maker")
    makers = make_list(db, "Makers")
    hit = SearchHit(
        symbol="VOW3.DE",
        name="Volkswagen AG",
        kind="share",
        exchange_code=None,
        exchange_name="Made-up Exchange",
        source="fake",
    )
    vow.set_search("volks", [hit])
    then = f"watchlist:{makers}"

    # A stored match has a field for the note in the form that puts it on the list.
    r = await client.get("/search", params={"q": "maker", "then": then, "local": "1"}, headers=HX)
    form = r.text.split(f'action="/watchlists/{makers}/items"')[1].split("</form>")[0]
    assert f'id="note-for-{stored.id}" name="note" type="text" maxlength="200"' in form
    assert f'<label for="note-for-{stored.id}">' in form
    sent = {"instrument_id": str(stored.id), "note": "  cheap under 12  "}
    r = await client.post(f"/watchlists/{makers}/items", data=sent)
    assert (r.status_code, r.headers["location"]) == (303, f"/watchlists?list={makers}")
    assert note_on(db, makers, stored.id) == "cheap under 12"

    # A hit that is not stored yet has one too, and is stored with its note.
    r = await client.get("/search", params={"q": "volks", "then": then})
    form = r.text.split('action="/stocks/open"')[1].split("</form>")[0]
    assert 'id="note-for-hit-1" name="note" type="text" maxlength="200"' in form
    opened = {"provider": "fake", "symbol": "VOW3.DE", "then": then}
    r = await client.post("/stocks/open", data={**opened, "note": "y" * 201})
    assert r.status_code == 422 and "Keep the note to 200 characters or fewer." in text_of(r.text)
    assert on(db, makers) == ["ZZZA"]
    r = await client.post("/stocks/open", data={**opened, "note": " wait for <70> "})
    assert (r.status_code, r.headers["location"]) == (303, f"/watchlists?list={makers}")
    with db() as session:
        volkswagen = session.scalars(select(Instrument).where(Instrument.ticker != "ZZZA")).one()
    assert note_on(db, makers, volkswagen.id) == "wait for <70>"
    page = (await client.get(f"/watchlists?list={makers}")).text
    assert "wait for &lt;70&gt;" in row_of(page, volkswagen.id)

    # One stored already, opened from a source's hits for another list, takes its note there.
    others = make_list(db, "Others")
    again = {**opened, "then": f"watchlist:{others}", "note": "on the other"}
    r = await client.post("/stocks/open", data=again)
    assert r.status_code == 303 and note_on(db, others, volkswagen.id) == "on the other"
    # Already on a list, it stays as it is there, its note as well.
    r = await client.post("/stocks/open", data={**opened, "note": "another"})
    assert r.status_code == 303 and note_on(db, makers, volkswagen.id) == "wait for <70>"

    # Nothing else that is searched for has a note: not a pin, and not a stock's own page.
    for params in ({"q": "maker", "then": "pin"}, {"q": "maker"}, {"q": "volks", "then": "pin"}):
        assert 'name="note"' not in (await client.get("/search", params=params)).text
    r = await client.post("/stocks/open", data={**opened, "then": "", "note": "y" * 201})
    assert r.status_code == 303


async def test_removing_a_stock_removes_it_from_this_list_only_and_stays_removed(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    a, b = add_stock("ZZZA", "Made-up Maker"), add_stock("ZZZB", "Made-up Baker")
    first = make_list(db, "First", a, b)
    second = make_list(db, "Second", a)

    page = (await client.get(f"/watchlists?list={first}")).text
    assert f'hx-delete="/watchlists/{first}/items/{a.id}"' in row_of(page, a.id)
    assert 'aria-label="Remove Made-up Maker from First"' in row_of(page, a.id)

    r = await client.delete(f"/watchlists/{first}/items/{a.id}", headers=HX)
    assert r.status_code == 200 and rows_in(r.text) == [b.id]
    assert r.text.lstrip().startswith('<div id="watchlists-page"')
    # Read again, it is still gone: from this list, and from no other.
    assert rows_in((await client.get(f"/watchlists?list={first}")).text) == [b.id]
    assert on(db, first) == ["ZZZB"] and on(db, second) == ["ZZZA"]
    with db() as session:
        assert session.get(Instrument, a.id) is not None

    # Asked for twice: it says so, and nothing else changes.
    r = await client.delete(f"/watchlists/{first}/items/{a.id}", headers=HX)
    assert r.status_code == 422 and "ZZZA is not on First." in r.text
    assert on(db, first) == ["ZZZB"]


async def test_a_stock_moves_earlier_and_later_on_its_list(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    a, b, c = (add_stock(f"ZZZ{letter}", f"Made-up {letter}") for letter in "ABC")
    first = make_list(db, "First", a, b, c)

    page = (await client.get(f"/watchlists?list={first}")).text
    move = f"/watchlists/{first}/items/{b.id}/move"
    middle = row_of(page, b.id)
    assert f'hx-post="{move}"' in middle and f'action="{move}"' in middle
    assert "Move earlier" in middle and "Move later" in middle
    # The first cannot go earlier, nor the last later.
    assert "Move earlier" not in row_of(page, a.id) and "Move later" in row_of(page, a.id)
    assert "Move later" not in row_of(page, c.id) and "Move earlier" in row_of(page, c.id)

    r = await client.post(move, data={"by": "-1"}, headers=HX)
    assert r.status_code == 200 and rows_in(r.text) == [b.id, a.id, c.id]
    r = await client.post(move, data={"by": "1"})
    assert (r.status_code, r.headers["location"]) == (303, f"/watchlists?list={first}")
    r = await client.post(f"/watchlists/{first}/items/{c.id}/move", data={"by": "-1"}, headers=HX)
    assert on(db, first) == ["ZZZA", "ZZZC", "ZZZB"]

    for wrong in ("0", "2", "", "earlier"):
        r = await client.post(move, data={"by": wrong}, headers=HX)
        assert r.status_code == 422, wrong
    assert on(db, first) == ["ZZZA", "ZZZC", "ZZZB"]

    # Sorted another way, the places of the list are not what is shown: no moving.
    by_name = (await client.get(f"/watchlists?list={first}&sort=name")).text
    assert "Move earlier" not in by_name and "Remove" in text_of(by_name)


# --- a row ---------------------------------------------------------------------------------


async def test_a_row_shows_both_currencies_the_change_and_the_source(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    with db.begin() as session:
        user_settings.set_display_currency(session, "GBP")
    stock = add_stock("ZZZV.DE", "Made-up Wagen", mic="XETR")
    makers = make_list(db, "Makers", stock)
    with time_machine.travel(FRIDAY, tick=False):
        fake_provider.set_quote("ZZZV.DE", D("69.36"), "EUR", prev_close=D("68.00"))
        fake_provider.set_rate("EUR", "GBP", D("0.84"))
        await store_closes(data, db, fake_provider, stock, "60", "70", "65")
        alert(db, stock.id, "rises_to", "76")
        asked_before = len(fake_provider.calls)
        r = await client.get(f"/watchlists?list={makers}")
        row = row_of(r.text, stock.id)
    said = text_of(row)
    assert f'<a href="/stocks/{stock.id}">Made-up Wagen</a>' in row and "ZZZV.DE" in said
    # Frankfurt has just closed: its dot is not filled in, and the words say so too.
    assert '<i class="dot"></i>' in row and "Frankfurt (Xetra) closed" in said
    # Its own currency first, the display currency beside it, then whose price it is.
    assert "€69.36" in said and "≈ £58.26" in said
    assert "at 17:30 CET, from Fake" in said
    # The day's change: as a chip, its percentage alone.
    assert re.search(r'<span class="chip up">.*?2%</span>', row, re.DOTALL)
    assert "€1.36 (2%)" in said
    # The last closes, drawn in the colour of a rise: the last is above the first.
    assert '<svg class="spark up"' in row
    assert '<polyline points="0.0,34.0 55.0,2.0 110.0,18.0"' in row
    # Nothing held, and the target is above the price: a level to watch for.
    assert "Watch €76.00" in said and "€6.64 away (9.57%)" in said
    # The small chart cost no request: only the quote and the rate were asked for.
    asked = [name for name, _args in fake_provider.calls[asked_before:]]
    assert "get_history" not in asked


async def test_an_alert_on_a_stock_that_is_held_says_what_it_is_for(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    held, sold = add_stock("ZZZA", currency="USD"), add_stock("ZZZB", currency="USD")
    makers = make_list(db, "Makers", held, sold)
    with db.begin() as session:
        account = money_data.portfolio(session)
        for stock in (held, sold):
            money_data.trade(
                session,
                account,
                session.get_one(Instrument, stock.id),
                "buy",
                date(2025, 1, 10),
                "10",
                "100",
            )
        money_data.trade(
            session,
            session.get_one(Portfolio, account.id),
            session.get_one(Instrument, sold.id),
            "sell",
            date(2025, 2, 10),
            "10",
            "110",
        )
    for stock in (held, sold):
        fake_provider.set_quote(stock.ticker, D("120"), "USD")
        alert(db, stock.id, "rises_to", "150")
        alert(db, stock.id, "falls_to", "60")
    page = (await client.get(f"/watchlists?list={makers}")).text
    assert "Sell US$150.00" in text_of(row_of(page, held.id))
    # All of it was sold: it is watched again, not held.
    assert "Watch US$150.00" in text_of(row_of(page, sold.id))


async def test_a_stock_with_no_price_and_no_history_still_has_its_row(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    stock = add_stock("ZZZA", "Made-up Maker")
    makers = make_list(db, "Makers", stock)
    fake_provider.fail("ZZZA", ProviderUnavailable("down"))
    alert(db, stock.id, "rises_to", "76")
    r = await client.get(f"/watchlists?list={makers}")
    assert r.status_code == 200
    row = row_of(r.text, stock.id)
    assert "Made-up Maker" in row and "No price could be had for it just now." in row
    # No chart, no chip and no distance: nothing stands in for what is not known.
    assert "<svg" not in row and "chip" not in row and "away" not in row
    assert not re.search(r"[€£$]\s?0", text_of(row))


async def test_one_close_is_not_a_chart_and_a_fall_is_in_the_colour_of_a_fall(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    one, falling, level = add_stock("ZZZA"), add_stock("ZZZB"), add_stock("ZZZC")
    makers = make_list(db, "Makers", one, falling, level)
    await store_closes(data, db, fake_provider, one, "10")
    # More closes than are drawn: the last thirty are, and the first of those is 39.
    await store_closes(data, db, fake_provider, falling, "5", *(str(40 - n) for n in range(1, 31)))
    await store_closes(data, db, fake_provider, level, "7", "7")
    page = (await client.get(f"/watchlists?list={makers}")).text
    assert "<svg" not in row_of(page, one.id)
    fall = row_of(page, falling.id)
    assert '<svg class="spark down"' in fall
    (points,) = re.findall(r'<polyline points="([^"]*)"', fall)
    assert points.startswith("0.0,2.0 ") and len(points.split()) == 30
    assert '<svg class="spark flat"' in row_of(page, level.id)
    assert '<polyline points="0.0,18.0 110.0,18.0"' in row_of(page, level.id)


async def test_an_index_can_be_watched_and_a_coin_has_no_exchange_dot(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    index = add_stock("^ZZZX", "Made-up 100", currency="USD", mic="XNYS", kind="index")
    coin = add_stock("ZZZ-USD", "Made-up coin", currency="USD", mic="XNYS", kind="crypto")
    makers = make_list(db, "Makers", index, coin)
    fake_provider.set_quote("^ZZZX", D("5120.25"), "USD")
    fake_provider.set_quote("ZZZ-USD", D("64000.5"), "USD")
    with time_machine.travel(FRIDAY, tick=False):
        page = (await client.get(f"/watchlists?list={makers}")).text
    first = row_of(page, index.id)
    assert '<i class="dot open"></i>' in first and "New York open" in text_of(first)
    assert "US$5,120.25" in text_of(first)
    # A coin trades on no exchange, whatever it was stored with.
    second = row_of(page, coin.id)
    assert "dot" not in second and "New York" not in second
    assert "US$64,000.50" in text_of(second)


# --- the order -----------------------------------------------------------------------------


async def test_the_rows_can_be_sorted_by_name_change_and_distance(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    c, a, b, d = (
        add_stock(f"ZZZ{letter}", f"Made-up {letter}", currency="USD") for letter in "CABD"
    )
    makers = make_list(db, "Makers", c, a, b, d)
    fake_provider.set_quote("ZZZC", D("100"), "USD", prev_close=D("101"))
    fake_provider.set_quote("ZZZA", D("100"), "USD", prev_close=D("90"))
    fake_provider.set_quote("ZZZB", D("100"), "USD", prev_close=D("99"))
    # No price for the fourth: it has no change and no distance, and comes last.
    fake_provider.fail("ZZZD", ProviderUnavailable("down"))
    alert(db, c.id, "rises_to", "101")
    alert(db, a.id, "falls_to", "70")
    alert(db, d.id, "falls_to", "70")

    async def order(sort: str) -> list[int]:
        return rows_in((await client.get(f"/watchlists?list={makers}{sort}")).text)

    assert await order("") == [c.id, a.id, b.id, d.id]
    assert await order("&sort=name") == [a.id, b.id, c.id, d.id]
    # The biggest rise first, the biggest fall last of those that moved.
    assert await order("&sort=change") == [a.id, b.id, c.id, d.id]
    # The nearest to its alert first; those with none after, as the list has them.
    assert await order("&sort=away") == [c.id, a.id, b.id, d.id]
    # What is not a way of sorting is the list's own order.
    assert await order("&sort=price") == [c.id, a.id, b.id, d.id]

    # A target the price has passed is nearer than any it has still to reach.
    alert(db, b.id, "falls_to", "102")
    assert await order("&sort=away") == [b.id, c.id, a.id, d.id]
    row = text_of(row_of((await client.get(f"/watchlists?list={makers}")).text, b.id))
    assert "Buy US$102.00 Target reached" in row and "away" not in row

    page = unescape((await client.get(f"/watchlists?list={makers}&sort=change")).text)
    assert f'<a href="/watchlists?list={makers}&sort=name">By name</a>' in page
    assert (
        f'<a href="/watchlists?list={makers}&sort=change" class="on" aria-current="true">'
        "By the day's change</a>"
    ) in page
    assert f'<a href="/watchlists?list={makers}">In the list\'s order</a>' in page


# --- asking again --------------------------------------------------------------------------


async def test_the_table_refreshes_only_while_something_can_move(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    new_york = add_stock("ZZZN", currency="USD", mic="XNYS")
    frankfurt = add_stock("ZZZF.DE", mic="XETR")
    coin = add_stock("ZZZ-USD", currency="USD", kind="crypto")
    open_ = make_list(db, "Open", new_york, frankfurt)
    quiet = make_list(db, "Quiet", frankfurt)
    coins = make_list(db, "Coins", coin)
    make_list(db, "Empty")
    with time_machine.travel(FRIDAY, tick=False):
        page = (await client.get(f"/watchlists?list={open_}&sort=name")).text
        # New York is open: the page's default, 120 seconds.
        assert (
            f'<section id="watchlist-table" class="sheet holdings watching" '
            f'hx-get="/watchlists?list={open_}&amp;sort=name" hx-trigger="every 120s" '
            'hx-swap="outerHTML">'
        ) in page
        # Frankfurt has closed: its price will not change.
        assert 'hx-trigger="every' not in (await client.get(f"/watchlists?list={quiet}")).text
        assert 'hx-trigger="every 120s"' in (await client.get("/watchlists")).text

        # What the table asks for is the table alone.
        asked = {**HX, "HX-Target": "watchlist-table"}
        r = await client.get(f"/watchlists?list={open_}&sort=name", headers=asked)
        assert r.text.lstrip().startswith('<section id="watchlist-table"')
        assert 'id="watchlists-page"' not in r.text and rows_in(r.text) == [
            frankfurt.id,
            new_york.id,
        ]
    with time_machine.travel(SATURDAY, tick=False):
        assert 'hx-trigger="every' not in (await client.get(f"/watchlists?list={open_}")).text
        # A coin trades at every hour.
        assert 'hx-trigger="every 120s"' in (await client.get(f"/watchlists?list={coins}")).text
        assert 'hx-trigger="every' not in (await client.get("/watchlists?list=4")).text


# --- the nearest alert, of any kind --------------------------------------------------------


async def test_a_watchlist_row_and_a_pin_card_name_the_nearest_alert_of_any_kind(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    moves, follows, waits, splits, plain = (
        add_stock(f"ZZZ{letter}", f"Made-up {letter}", currency="USD", mic="XNYS")
        for letter in "MFWSP"
    )
    makers = make_list(db, "Makers", waits, plain, moves, splits, follows)
    with db.begin() as session:
        for stock in (moves, follows, waits, splits):
            add_pin(session, stock.id)
        # G11: a 3-for-1 that begins today, and a previous close from before it.
        session.add(
            CorporateAction(
                instrument_id=splits.id,
                type="split",
                ex_date=FRIDAY.date(),
                ratio_from=1,
                ratio_to=3,
                source="fake",
                status="applied",
                detected_at=FRIDAY,
            )
        )
    with time_machine.travel(FRIDAY, tick=False):
        # G3: 4.5% of the 5% made. A price target further off is not the nearest.
        fake_provider.set_quote("ZZZM", D("47.75"), "USD", prev_close=D("50.00"))
        alert(db, moves.id, "rises_to", "76")
        alert(db, moves.id, "moves", "5")
        # G16: 20% above a cost of 60, against 69.36.
        fake_provider.set_quote("ZZZF", D("69.36"), "USD")
        alert(db, follows.id, "rises_to", "72", follow="20")
        # Nothing held any more: the target stored is from before.
        fake_provider.set_quote("ZZZW", D("75"), "USD")
        alert(db, waits.id, "rises_to", "72", follow="20", known=False)
        fake_provider.set_quote("ZZZS", D("104"), "USD", prev_close=D("300"))
        alert(db, splits.id, "moves", "5")
        fake_provider.set_quote("ZZZP", D("10"), "USD")
        page = (await client.get(f"/watchlists?list={makers}")).text
        by_alert = rows_in((await client.get(f"/watchlists?list={makers}&sort=away")).text)
        cards = text_of((await client.get("/dashboard/pins", headers=HX)).text)

    row = text_of(row_of(page, moves.id))
    assert "Moves 5% in a day moved 4.5% of 5% today" in row and "away" not in row
    row = text_of(row_of(page, follows.id))
    assert "Watch US$72.00 US$2.64 away (3.81%)" in row
    row = text_of(row_of(page, waits.id))
    assert "Watch when it rises 20% above your cost No cost to follow just now" in row
    assert "US$72.00" not in row and "Target reached" not in row
    # Read as the alert reads it: 4% of 5%, and not reached on the split alone.
    row = text_of(row_of(page, splits.id))
    assert "Moves 5% in a day moved 4% of 5% today" in row and "moved 65" not in row
    # One order for every kind: 3.81% of the price, a tenth of the move, a fifth of the
    # move; then the one that cannot be measured and the one with no alert, as listed.
    assert by_alert == [follows.id, moves.id, splits.id, waits.id, plain.id]

    assert "Moves 5% in a day moved 4.5% of 5% today" in cards
    assert "Watch US$72.00 US$2.64 away (3.81%)" in cards
    assert "Watch when it rises 20% above your cost No cost to follow just now" in cards
    assert "Moves 5% in a day moved 4% of 5% today" in cards


async def test_a_days_move_from_another_days_price_names_that_day_on_a_row(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    stock = add_stock("ZZZV.DE", "Made-up Wagen", mic="XETR")
    makers = make_list(db, "Makers", stock)
    alert(db, stock.id, "moves", "5")
    with time_machine.travel(SATURDAY, tick=False):
        fake_provider.set_quote("ZZZV.DE", D("101.80"), "EUR", as_of=FRIDAY, prev_close=D("100.00"))
        page = (await client.get(f"/watchlists?list={makers}")).text
    row = text_of(row_of(page, stock.id))
    assert "moved 1.8% of 5% on 6 Mar 2026" in row and "today" not in row


@pytest.mark.parametrize("status", ["paused", "fired"])
async def test_a_card_says_no_alert_only_of_a_stock_that_has_none(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
    status: str,
) -> None:
    off, none = (
        add_stock(f"ZZZ{letter}", f"Made-up {letter}", currency="USD", mic="XNYS")
        for letter in "ON"
    )
    with db.begin() as session:
        add_pin(session, off.id)
        add_pin(session, none.id)
    for symbol in ("ZZZO", "ZZZN"):
        fake_provider.set_quote(symbol, D("102"), "USD")
    alert(db, off.id, "rises_to", "110", status=status)
    with time_machine.travel(FRIDAY, tick=False):
        cards = (await client.get("/dashboard/pins", headers=HX)).text
    card = text_of(cards.split(f'id="pin-{off.id}"', 1)[1].split("</article>", 1)[0])
    assert "No alert" not in card and "US$110.00" not in card
    card = text_of(cards.split(f'id="pin-{none.id}"', 1)[1].split("</article>", 1)[0])
    assert "No alert" in card


async def test_an_alert_that_has_fired_and_waits_is_not_the_nearest_on_a_row_or_a_card(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    waits, both, plain = (
        add_stock(f"ZZZ{letter}", f"Made-up {letter}", currency="USD", mic="XNYS")
        for letter in "WBP"
    )
    makers = make_list(db, "Makers", waits, plain, both)
    with db.begin() as session:
        add_pin(session, waits.id)
        add_pin(session, both.id)
    for symbol in ("ZZZW", "ZZZB", "ZZZP"):
        fake_provider.set_quote(symbol, D("102"), "USD")
    # Past its target, fired, and waiting for the price to move back: not near firing.
    alert(db, waits.id, "rises_to", "100", armed=False)
    alert(db, both.id, "rises_to", "100", armed=False)
    # One that can fire, further off: the nearest of its stock.
    alert(db, both.id, "rises_to", "110")
    alert(db, plain.id, "rises_to", "120")
    with time_machine.travel(FRIDAY, tick=False):
        page = (await client.get(f"/watchlists?list={makers}")).text
        by_alert = rows_in((await client.get(f"/watchlists?list={makers}&sort=away")).text)
        cards = (await client.get("/dashboard/pins", headers=HX)).text
    row = text_of(row_of(page, waits.id))
    assert "Target reached" not in row and "US$100.00" not in row and "Watch" not in row
    row = text_of(row_of(page, both.id))
    assert "Watch US$110.00 US$8.00 away (7.84%)" in row and "Target reached" not in row
    # A stock whose only alert waits is sorted as one with none: last, as listed.
    assert by_alert == [both.id, plain.id, waits.id]
    card = text_of(cards.split(f'id="pin-{waits.id}"', 1)[1].split("</article>", 1)[0])
    # It has an alert, which waits: the card says nothing of it, as the row does,
    # and never "No alert".
    assert "No alert" not in card and "Target reached" not in card
    card = text_of(cards.split(f'id="pin-{both.id}"', 1)[1].split("</article>", 1)[0])
    assert "Watch US$110.00 US$8.00 away (7.84%)" in card and "Target reached" not in card


async def test_a_distance_from_an_old_price_stands_beside_when_that_price_is_from(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    """W-M6: on a row and on a card the price says when it is from, old or not, and the
    distance stands beside it."""
    stock = add_stock("ZZZO", "Made-up Old", currency="USD", mic="XNYS")
    makers = make_list(db, "Makers", stock)
    with db.begin() as session:
        add_pin(session, stock.id)
    alert(db, stock.id, "rises_to", "100")
    with time_machine.travel(FRIDAY, tick=False):
        # Sixty-one minutes old: an alert would not fire on it.
        fake_provider.set_quote("ZZZO", D("99"), "USD", as_of=FRIDAY - timedelta(minutes=61))
        row = text_of(row_of((await client.get(f"/watchlists?list={makers}")).text, stock.id))
        card = text_of((await client.get("/dashboard/pins", headers=HX)).text)
    for said in (row, card):
        assert "at 10:29 New York time, from Fake" in said
        assert "Watch US$100.00 US$1.00 away (1.01%)" in said


async def test_a_distance_from_a_price_of_another_day_stands_beside_that_day(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    stock = add_stock("ZZZO", "Made-up Old", currency="USD", mic="XNYS")
    makers = make_list(db, "Makers", stock)
    with db.begin() as session:
        add_pin(session, stock.id)
    alert(db, stock.id, "rises_to", "100")
    with time_machine.travel(SATURDAY, tick=False):
        fake_provider.set_quote("ZZZO", D("99"), "USD", as_of=FRIDAY)
        row = text_of(row_of((await client.get(f"/watchlists?list={makers}")).text, stock.id))
        card = text_of((await client.get("/dashboard/pins", headers=HX)).text)
    for said in (row, card):
        assert "6 Mar 2026, 11:30 New York time, from Fake" in said
        assert "US$1.00 away (1.01%)" in said
