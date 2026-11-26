"""The pinned stocks on the dashboard, and "Edit dashboard": pinning, moving, removing,
and showing or hiding each section.

Every symbol, name, price and rate is made up. Times are in UTC.
"""

import re
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal as D
from html import unescape

import money_data
import pytest
import time_machine
from fastapi import FastAPI
from golden_dashboard import store_golden_dashboard
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Alert, Instrument, Transaction
from stocker.domain.types import SearchHit
from stocker.providers.fake import FakeProvider
from stocker.services import user_settings
from stocker.services.pins import MAX_PINS, add_pin, pinned
from stocker.services.watchlists import add_item, create_watchlist, items_of

# A Friday afternoon: New York is open.
NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
SATURDAY = datetime(2026, 1, 3, 12, 0, tzinfo=UTC)
HX = {"HX-Request": "true"}
CARDS = {**HX, "HX-Target": "pin-cards"}

pytestmark = pytest.mark.usefixtures("frozen")


@pytest.fixture
def frozen(app: FastAPI) -> Iterator[None]:
    with time_machine.travel(NOW, tick=False):
        yield


def text_of(html: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def stock(
    db: sessionmaker[Session],
    fake: FakeProvider,
    ticker: str,
    price: str = "10",
    *,
    currency: str = "USD",
    kind: str = "share",
    mic: str | None = None,
) -> int:
    with db.begin() as session:
        stored = money_data.instrument(
            session,
            kind,  # type: ignore[arg-type]
            currency=currency,
            ticker=ticker,
            mic=mic,
            provider="fake",
        )
        stored.name = f"Made-up {ticker}"
        instrument_id = stored.id
    fake.set_quote(ticker, D(price), currency)
    return instrument_id


def pin(db: sessionmaker[Session], *instrument_ids: int) -> None:
    with db.begin() as session:
        for instrument_id in instrument_ids:
            add_pin(session, instrument_id)


def pinned_ids(db: sessionmaker[Session]) -> list[int]:
    """Read in a session of its own, as a later request would."""
    with db() as session:
        return [instrument.id for instrument in pinned(session)]


def cards_in(html: str) -> list[int]:
    return [int(n) for n in re.findall(r'id="pin-(\d+)"', html)]


async def test_the_dashboard_keeps_a_place_that_loads_the_pins(client: AsyncClient) -> None:
    page = (await client.get("/")).text
    assert '<div id="pins" hx-preserve="true">' in page
    # Their own part is inside it: the place kept is never changed, what is in it is.
    inner = page.split('<div id="pins" hx-preserve="true">', 1)[1].split("</div>", 1)[0]
    assert 'hx-get="/dashboard/pins"' in inner and 'hx-trigger="load"' in inner
    assert 'id="pin-cards"' in inner


async def test_cards_for_a_held_stock_and_one_only_watched(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    with db.begin() as session:
        ids = store_golden_dashboard(session, fake_provider, provider="fake")
        user_settings.set_display_currency(session, "GBP")
    watched = stock(db, fake_provider, "ZZZW", "10")
    pin(db, ids.zzze, watched)
    r = await client.get("/dashboard/pins", headers=HX)
    assert r.status_code == 200 and "<html" not in r.text
    assert cards_in(r.text) == [ids.zzze, watched]
    said = text_of(r.text)
    assert "Made-up Euro Co ZZZE" in said and "€60.00" in said and "£54.00" in said
    assert "You hold 20, up £220.00" in said
    assert "Watching" in said and "No alert" in said
    # Where each price came from and when is there to be read.
    assert said.count("from Fake") == 2
    assert "Pin another stock" in said and 'href="/search?then=pin"' in r.text


async def test_a_card_says_a_target_the_price_has_passed_is_reached(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    risen = stock(db, fake_provider, "ZZZR", "102")
    with db.begin() as session:
        session.add(
            Alert(
                user_id=1,
                instrument_id=risen,
                direction="rises_to",
                threshold=D("100"),
                original_threshold=D("100"),
                status="active",
                created_at=NOW,
            )
        )
    pin(db, risen)
    said = text_of((await client.get("/dashboard/pins", headers=HX)).text)
    assert "Watch US$100.00 Target reached" in said and "away" not in said


async def test_a_card_names_a_days_move_by_how_much_of_it_is_made(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    # G2: 1.8% of the 5% made.
    moved = stock(db, fake_provider, "ZZZM")
    fake_provider.set_quote("ZZZM", D("101.80"), "USD", prev_close=D("100.00"))
    with db.begin() as session:
        session.add(
            Alert(
                user_id=1,
                instrument_id=moved,
                kind="pct_day",
                direction="moves",
                threshold=D("5"),
                original_threshold=D("5"),
                status="active",
                created_at=NOW,
            )
        )
    pin(db, moved)
    card = (await client.get("/dashboard/pins", headers=HX)).text
    assert "<b>Moves 5% in a day</b> moved 1.8% of 5% today" in unescape(card)


async def test_a_card_with_no_price_still_shows_and_says_so(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    from stocker.domain.errors import ProviderUnavailable

    gone = stock(db, fake_provider, "ZZZG")
    fake_provider.fail("ZZZG", ProviderUnavailable("down"))
    pin(db, gone)
    r = await client.get("/dashboard/pins", headers=HX)
    assert r.status_code == 200 and cards_in(r.text) == [gone]
    said = text_of(r.text)
    assert "Made-up ZZZG" in said and "No price could be had" in said
    assert "US$0.00" not in said


async def test_a_coin_card_has_no_exchange_dot(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    coin = stock(db, fake_provider, "ZZC-USD", "0.5", kind="crypto")
    share = stock(db, fake_provider, "ZZZN", "10", mic="XNYS")
    pin(db, coin, share)
    r = await client.get("/dashboard/pins", headers=HX)
    coin_card = r.text.split(f'id="pin-{coin}"', 1)[1].split(f'id="pin-{share}"', 1)[0]
    share_card = r.text.split(f'id="pin-{share}"', 1)[1]
    assert 'class="dot' not in coin_card
    assert '<i class="dot open"></i>' in share_card


async def test_the_pins_ask_for_themselves_again_while_one_can_move(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    coin = stock(db, fake_provider, "ZZC-USD", "0.5", kind="crypto")
    pin(db, coin)
    part = (await client.get("/dashboard/pins", headers=HX)).text
    assert re.search(r'id="pin-cards"[^>]* hx-get="/dashboard/pins" hx-trigger="every 120s"', part)
    # And the page as a whole, though only a pinned stock can move.
    page = (await client.get("/")).text
    assert 'id="dashboard" class="parts" hx-get="/" hx-trigger="every 120s"' in page


async def test_closed_pins_do_not_ask_again(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    share = stock(db, fake_provider, "ZZZN", "10", mic="XNYS")
    pin(db, share)
    with time_machine.travel(SATURDAY, tick=False):
        part = (await client.get("/dashboard/pins", headers=HX)).text
        page = (await client.get("/")).text
    assert "every" not in part and 'hx-trigger="every' not in page


async def test_pinning_from_search_and_from_the_stock_page(
    client: AsyncClient, db: sessionmaker[Session], vow: FakeProvider
) -> None:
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
    # The search, told to pin, carries it to what it opens.
    r = await client.get("/search", params={"q": "volks", "then": "pin"})
    assert '<input type="hidden" name="then" value="pin">' in r.text
    r = await client.post(
        "/stocks/open", data={"provider": "fake", "symbol": "VOW3.DE", "then": "pin"}
    )
    assert (r.status_code, r.headers["location"]) == (303, "/")
    (vw,) = pinned_ids(db)

    # A stored match is a form that pins it, never a link that would.
    other = stock(db, vow, "ZZZA")
    r = await client.get("/search", params={"q": "ZZZA", "then": "pin", "local": "1"}, headers=HX)
    assert '<form method="post" action="/dashboard/pins">' in r.text
    assert f'<input type="hidden" name="instrument_id" value="{other}">' in r.text
    r = await client.post("/dashboard/pins", data={"instrument_id": str(other)})
    assert (r.status_code, r.headers["location"]) == (303, "/")
    assert pinned_ids(db) == [vw, other]
    # Pinned twice is pinned once.
    r = await client.post(
        "/stocks/open", data={"provider": "fake", "symbol": "VOW3.DE", "then": "pin"}
    )
    assert r.status_code == 303 and pinned_ids(db) == [vw, other]

    # The stock's own page says it is pinned, and unpins it.
    third = stock(db, vow, "ZZZB")
    page = (await client.get(f"/stocks/{vw}")).text
    assert 'id="pin-button"' in page and "Unpin" in page and "Pin to dashboard" not in page
    r = await client.delete(f"/dashboard/pins/{vw}", headers={**HX, "HX-Target": "pin-button"})
    assert r.status_code == 200 and "Pin to dashboard" in r.text and "<html" not in r.text
    assert pinned_ids(db) == [other]
    page = (await client.get(f"/stocks/{third}")).text
    assert "Pin to dashboard" in page and "Unpin" not in text_of(page)
    sent = {"instrument_id": str(third), "back": "stock"}
    r = await client.post("/dashboard/pins", data=sent, headers={**HX, "HX-Target": "pin-button"})
    assert r.status_code == 200 and "Unpin" in r.text and "<html" not in r.text
    assert pinned_ids(db) == [other, third]
    # Without scripts, back to the stock's page.
    await client.delete(f"/dashboard/pins/{third}", headers={**HX, "HX-Target": "pin-button"})
    r = await client.post("/dashboard/pins", data=sent)
    assert (r.status_code, r.headers["location"]) == (303, f"/stocks/{third}")


async def test_a_twenty_first_pin_is_refused_and_the_add_card_is_gone_at_twenty(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = [stock(db, fake_provider, f"ZZ{n:02d}") for n in range(MAX_PINS + 1)]
    pin(db, *ids[: MAX_PINS - 1])
    assert "Pin another stock" in (await client.get("/dashboard/pins", headers=HX)).text
    r = await client.post("/dashboard/pins", data={"instrument_id": str(ids[MAX_PINS - 1])})
    assert r.status_code == 303
    part = (await client.get("/dashboard/pins", headers=HX)).text
    assert len(cards_in(part)) == MAX_PINS and "Pin another stock" not in part
    sentence = "You can pin up to 20 stocks. Remove one first."
    r = await client.post("/dashboard/pins", data={"instrument_id": str(ids[-1])})
    assert r.status_code == 422 and sentence in text_of(r.text)
    r = await client.post("/dashboard/pins", data={"instrument_id": str(ids[-1])}, headers=CARDS)
    assert r.status_code == 422 and sentence in text_of(r.text)
    r = await client.post(
        "/stocks/open", data={"provider": "fake", "symbol": "ZZ20", "then": "pin"}
    )
    assert r.status_code == 422 and sentence in text_of(r.text)
    assert len(pinned_ids(db)) == MAX_PINS and ids[-1] not in pinned_ids(db)


async def test_a_pin_of_nothing_stored_is_refused(client: AsyncClient) -> None:
    assert (await client.post("/dashboard/pins", data={"instrument_id": "99"})).status_code == 404
    assert (await client.post("/dashboard/pins", data={"instrument_id": "x"})).status_code == 422


async def test_moving_and_removing_stick(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    a, b, c = (stock(db, fake_provider, ticker) for ticker in ("ZZZA", "ZZZB", "ZZZC"))
    pin(db, a, b, c)
    with db.begin() as session:
        listed = create_watchlist(session, "Tech", now=NOW).id
        add_item(session, listed, b, now=NOW)
    part = (await client.get("/dashboard/pins", headers=HX)).text
    # Each card can be moved and removed; the first not earlier, the last not later.
    assert part.count(">Move earlier<") == 2 and part.count(">Move later<") == 2
    assert part.count(">Remove<") == 3

    r = await client.post(f"/dashboard/pins/{c}/move", data={"by": "-1"}, headers=CARDS)
    assert r.status_code == 200 and cards_in(r.text) == [a, c, b]
    assert pinned_ids(db) == [a, c, b]
    r = await client.post(f"/dashboard/pins/{a}/move", data={"by": "1"})
    assert (r.status_code, r.headers["location"]) == (303, "/")
    assert pinned_ids(db) == [c, a, b]
    # At an end already: nothing moves, and that is no error.
    r = await client.post(f"/dashboard/pins/{c}/move", data={"by": "-1"}, headers=CARDS)
    assert r.status_code == 200 and pinned_ids(db) == [c, a, b]
    assert (
        await client.post(f"/dashboard/pins/{c}/move", data={"by": "2"}, headers=CARDS)
    ).status_code == 422

    r = await client.delete(f"/dashboard/pins/{b}", headers=CARDS)
    assert r.status_code == 200 and cards_in(r.text) == [c, a]
    assert cards_in((await client.get("/dashboard/pins", headers=HX)).text) == [c, a]
    # The pin alone is gone: the stock stays stored, and on its list.
    with db() as session:
        assert session.get(Instrument, b) is not None
        assert [item.instrument_id for item in items_of(session, listed)] == [b]


async def test_removing_a_pin_takes_no_trade(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    with db.begin() as session:
        ids = store_golden_dashboard(session, fake_provider, provider="fake")
    pin(db, ids.zzze)
    assert (await client.delete(f"/dashboard/pins/{ids.zzze}", headers=CARDS)).status_code == 200
    with db() as session:
        assert session.scalars(
            select(Transaction).where(Transaction.instrument_id == ids.zzze)
        ).first()


async def test_removing_a_pin_twice_is_a_404(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    a = stock(db, fake_provider, "ZZZA")
    pin(db, a)
    assert (await client.delete(f"/dashboard/pins/{a}", headers=CARDS)).status_code == 200
    assert (await client.delete(f"/dashboard/pins/{a}", headers=CARDS)).status_code == 404
    assert (await client.post(f"/dashboard/pins/{a}/move", data={"by": "1"})).status_code == 404
    assert (await client.delete("/dashboard/pins/99", headers=CARDS)).status_code == 404


async def test_hiding_a_section_sticks_and_showing_it_brings_it_back(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    page = (await client.get("/")).text
    # One form for each of the five sections, in the dashboard's order, each shown.
    edit = page.split('id="dashboard-edit"', 1)[1].split("</section>", 1)[0]
    assert re.findall(r'name="section" value="(\w+)"', edit) == [
        "totals",
        "pins",
        "alerts",
        "watchlists",
        "portfolios",
    ]
    assert edit.count(" checked") == 5
    assert "Edit dashboard" in page

    r = await client.post(
        "/dashboard/sections", data={"section": "pins"}, headers={**HX, "HX-Target": "dashboard"}
    )
    assert r.status_code == 200 and r.text.lstrip().startswith('<div id="dashboard"')
    assert 'id="pins"' not in r.text
    with db() as session:
        assert user_settings.hidden_sections(session) == {"pins"}
    page = (await client.get("/")).text
    assert 'id="pins"' not in page
    edit = page.split('id="dashboard-edit"', 1)[1].split("</section>", 1)[0]
    assert edit.count(" checked") == 4

    r = await client.post("/dashboard/sections", data={"section": "pins", "shown": "1"})
    assert (r.status_code, r.headers["location"]) == (303, "/")
    assert 'id="pins"' in (await client.get("/")).text
    with db() as session:
        assert user_settings.hidden_sections(session) == frozenset()


async def test_a_section_nobody_knows_is_refused(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    for section in ("sidebar", ""):
        r = await client.post("/dashboard/sections", data={"section": section, "shown": "1"})
        assert r.status_code == 422
    with db() as session:
        assert user_settings.hidden_sections(session) == frozenset()


async def test_a_name_a_source_gave_is_escaped_on_a_card(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    a = stock(db, fake_provider, "ZZZA")
    with db.begin() as session:
        session.get_one(Instrument, a).name = "<script>alert(1)</script>"
    pin(db, a)
    r = await client.get("/dashboard/pins", headers=HX)
    assert "<script>alert(1)</script>" not in r.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r.text
