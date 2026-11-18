"""Finding a stock by its name or ticker, and opening one that is not stored yet.

Every company here is made up, but for the one the shared fixtures already use.
"""

from collections.abc import Callable
from html import unescape

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Instrument, InstrumentSymbol
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.types import SearchHit
from stocker.providers.fake import FakeProvider

HTMX = {"HX-Request": "true"}

AddStock = Callable[..., Instrument]


def hit(symbol: str, name: str, exchange: str | None = "Made-up Exchange") -> SearchHit:
    return SearchHit(
        symbol=symbol,
        name=name,
        kind="share",
        exchange_code=None,
        exchange_name=exchange,
        source="fake",
    )


def searches(fake: FakeProvider) -> list[tuple[str, tuple[object, ...]]]:
    return [call for call in fake.calls if call[0] == "search"]


def how_many(db: sessionmaker[Session]) -> int:
    with db() as session:
        return session.scalar(select(func.count()).select_from(Instrument)) or 0


# --- while typing --------------------------------------------------------------------------


async def test_typing_matches_stored_stocks_and_asks_no_provider(
    client: AsyncClient, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    stored = add_stock("VOW3.DE", "Volkswagen AG")
    add_stock("ZZZO", "Made-up Other")
    r = await client.get("/search", params={"q": "volks", "local": "1"}, headers=HTMX)
    assert r.status_code == 200 and "<html" not in r.text
    assert f'href="/stocks/{stored.id}"' in r.text
    assert "Volkswagen AG" in r.text and "VOW3.DE" in r.text
    assert "Made-up Other" not in r.text
    assert not searches(fake_provider)


async def test_a_ticker_matches_as_a_name_does_whatever_the_case(
    client: AsyncClient, add_stock: AddStock
) -> None:
    stored = add_stock("VOW3.DE", "Volkswagen AG")
    for typed in ("vow3", "OW3.d", "KSWAG"):
        r = await client.get("/search", params={"q": typed, "local": "1"}, headers=HTMX)
        assert f'href="/stocks/{stored.id}"' in r.text, typed


async def test_typing_shows_eight_stored_stocks_at_most(
    client: AsyncClient, add_stock: AddStock
) -> None:
    for number in range(10):
        add_stock(f"ZZZ{number}", f"Made-up Company {number}")
    r = await client.get("/search", params={"q": "made-up", "local": "1"}, headers=HTMX)
    assert r.text.count('href="/stocks/') == 8
    # In the order of their names.
    assert "Made-up Company 7" in r.text and "Made-up Company 8" not in r.text


async def test_a_percent_sign_and_an_underscore_are_only_themselves(
    client: AsyncClient, add_stock: AddStock
) -> None:
    add_stock("ZZZA", "Made-up Company")
    odd = add_stock("ZZZB", "Made-up 100% Juice_Co")
    for typed in ("%%", "__", "a%y", "d_-"):
        r = await client.get("/search", params={"q": typed, "local": "1"}, headers=HTMX)
        assert 'href="/stocks/' not in r.text, typed
    for typed in ("0% j", "e_c"):
        r = await client.get("/search", params={"q": typed, "local": "1"}, headers=HTMX)
        assert r.text.count('href="/stocks/') == 1, typed
        assert f'href="/stocks/{odd.id}"' in r.text, typed


async def test_a_search_of_one_letter_asks_nobody(
    client: AsyncClient, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    add_stock("VOW3.DE", "Volkswagen AG")
    fake_provider.set_search("v", [hit("ZZZV", "Made-up V")])
    for params in ({"q": "v"}, {"q": " v "}, {"q": "v", "local": "1"}, {"q": ""}, {}):
        r = await client.get("/search", params=params)
        assert r.status_code == 200
        assert 'href="/stocks/' not in r.text and "Made-up V" not in r.text
        assert "Nothing found" not in r.text
    assert not searches(fake_provider)


# --- when the form is sent -----------------------------------------------------------------


async def test_sending_the_form_asks_the_provider_once(
    client: AsyncClient, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    stored = add_stock("VOW3.DE", "Volkswagen AG")
    fake_provider.set_search(
        "volks", [hit("VOW3.DE", "Volkswagen AG"), hit("ZZZV.F", "Volksmade-up SE")]
    )
    r = await client.get("/search", params={"q": "Volks"})
    assert r.status_code == 200 and "<html" in r.text
    assert searches(fake_provider) == [("search", ("Volks", 10))]
    # What is stored is a link to its page, once, though the provider found it too.
    assert r.text.count(f'href="/stocks/{stored.id}"') == 1
    # What is not is a small form that stores it and opens it.
    assert r.text.count('action="/stocks/open"') == 1
    assert '<input type="hidden" name="provider" value="fake">' in r.text
    assert '<input type="hidden" name="symbol" value="ZZZV.F">' in r.text
    assert "Volksmade-up SE" in r.text and "Made-up Exchange" in r.text
    # The box keeps what was typed.
    assert 'value="Volks"' in r.text


async def test_the_page_alone_is_a_box_and_nothing_else(client: AsyncClient) -> None:
    r = await client.get("/search")
    assert r.status_code == 200
    assert "<title>Find a stock · stocker</title>" in r.text
    assert 'hx-get="/search"' in r.text
    assert 'hx-trigger="keyup changed delay:400ms"' in r.text
    assert "local" in r.text


async def test_for_htmx_a_sent_search_is_the_results_alone(
    client: AsyncClient, fake_provider: FakeProvider
) -> None:
    fake_provider.set_search("made", [hit("ZZZM", "Made-up Maker")])
    r = await client.get("/search", params={"q": "made"}, headers=HTMX)
    assert "<html" not in r.text and "Made-up Maker" in r.text
    assert len(searches(fake_provider)) == 1


async def test_a_search_that_cannot_be_made_says_so_and_still_lists_stored_matches(
    client: AsyncClient, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    stored = add_stock("VOW3.DE", "Volkswagen AG")
    fake_provider.fail_all(ProviderUnavailable("made-up"))
    r = await client.get("/search", params={"q": "volks"})
    assert r.status_code == 200
    assert "The search could not be made just now. Try again in a minute." in r.text
    assert f'href="/stocks/{stored.id}"' in r.text
    assert "Nothing found" not in r.text


async def test_a_search_that_finds_nothing_says_so(
    client: AsyncClient, fake_provider: FakeProvider
) -> None:
    r = await client.get("/search", params={"q": "zzzz"})
    assert 'Nothing found for "zzzz". Try the ticker, or part of the name.' in unescape(r.text)
    # While typing too, when nothing stored matches.
    typed = await client.get("/search", params={"q": "zzzz", "local": "1"}, headers=HTMX)
    assert "Nothing found" not in typed.text
    # Nobody but the database was asked, and the page says how to ask further.
    assert "Press Enter to look further than the stocks already here." in typed.text
    assert "Press Enter" not in r.text.split('id="results"')[1]


async def test_what_was_typed_is_escaped_where_it_is_shown_again(client: AsyncClient) -> None:
    r = await client.get("/search", params={"q": '<script>alert(1)</script>"'})
    assert "<script>alert(1)" not in r.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r.text


async def test_a_name_with_markup_is_escaped_everywhere_it_is_shown(
    client: AsyncClient, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    name = "<script>alert(1)</script> & Sons"
    stored = add_stock("ZZZS", name)
    fake_provider.set_search("sons", [hit("ZZZT", name, exchange="<b>Made-up</b>")])
    found = await client.get("/search", params={"q": "sons"})
    page = await client.get(f"/stocks/{stored.id}")
    escaped = "&lt;script&gt;alert(1)&lt;/script&gt; &amp; Sons"
    assert found.text.count(escaped) == 2 and "&lt;b&gt;Made-up&lt;/b&gt;" in found.text
    assert f"<title>{escaped} · stocker</title>" in page.text
    assert f"<h1>{escaped}" in page.text
    for text in (found.text, page.text):
        assert "<script>alert" not in text and "<b>Made-up" not in text


# --- opening a hit -------------------------------------------------------------------------


async def test_opening_a_hit_stores_it_once_and_goes_to_its_page(
    client: AsyncClient, db: sessionmaker[Session], vow: FakeProvider
) -> None:
    sent = {"provider": "fake", "symbol": "VOW3.DE"}
    first = await client.post("/stocks/open", data=sent)
    assert first.status_code == 303
    with db() as session:
        stored = session.scalars(select(Instrument)).one()
        assert (stored.name, stored.quote_currency) == ("Volkswagen AG", "EUR")
        symbol = session.scalars(select(InstrumentSymbol)).one()
        assert (symbol.provider, symbol.symbol) == ("fake", "VOW3.DE")
    assert first.headers["location"] == f"/stocks/{stored.id}"

    second = await client.post("/stocks/open", data=sent)
    assert (second.status_code, second.headers["location"]) == (303, f"/stocks/{stored.id}")
    assert how_many(db) == 1
    # The second time it was stored already, and nobody was asked what it is.
    assert [call for call in vow.calls if call[0] == "describe"] == [("describe", ("VOW3.DE",))]
    assert (await client.get(first.headers["location"])).status_code == 200


async def test_a_symbol_the_source_does_not_know_is_not_stored(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    r = await client.post("/stocks/open", data={"provider": "fake", "symbol": "ZZZNOPE"})
    assert r.status_code == 404
    assert "Fake does not know the symbol ZZZNOPE." in r.text
    assert how_many(db) == 0


async def test_a_stock_that_cannot_be_asked_about_just_now_is_not_stored(
    client: AsyncClient, db: sessionmaker[Session], vow: FakeProvider
) -> None:
    vow.fail_all(ProviderUnavailable("made-up"))
    r = await client.post("/stocks/open", data={"provider": "fake", "symbol": "VOW3.DE"})
    assert r.status_code == 503
    assert "It could not be opened just now. Try again in a minute." in r.text
    assert how_many(db) == 0


async def test_a_hit_from_nowhere_is_refused(
    client: AsyncClient, db: sessionmaker[Session], vow: FakeProvider
) -> None:
    for sent in (
        {"provider": "nobody", "symbol": "VOW3.DE"},
        {"provider": "fake", "symbol": ""},
        {"provider": "fake", "symbol": "Z" * 65},
        {"symbol": "VOW3.DE"},
        {},
    ):
        assert (await client.post("/stocks/open", data=sent)).status_code == 422, sent
    assert how_many(db) == 0
    assert vow.calls == []


async def test_where_to_go_next_is_carried_from_the_search_to_the_hit(
    client: AsyncClient, fake_provider: FakeProvider
) -> None:
    fake_provider.set_search("made", [hit("ZZZM", "Made-up Maker")])
    for then in ("pin", "watchlist:3", "compare:12"):
        r = await client.get("/search", params={"q": "made", "then": then})
        # In the hit's form, and in the search form for the next search.
        assert r.text.count(f'<input type="hidden" name="then" value="{then}">') == 2, then
    for then in ("elsewhere", "watchlist:", "pin:1", "https://example.com", "watchlist:3 "):
        r = await client.get("/search", params={"q": "made", "then": then})
        assert 'name="then"' not in r.text, then


async def test_opening_a_hit_goes_to_its_page_whatever_else_was_asked(
    client: AsyncClient, vow: FakeProvider
) -> None:
    sent = {"provider": "fake", "symbol": "VOW3.DE", "then": "https://example.com/"}
    r = await client.post("/stocks/open", data=sent)
    assert (r.status_code, r.headers["location"]) == (303, "/stocks/1")


async def test_what_is_picked_to_compare_with_goes_back_to_the_chart_it_was_picked_for(
    client: AsyncClient, add_stock: AddStock, fake_provider: FakeProvider, vow: FakeProvider
) -> None:
    first = add_stock("ZZZA", "Made-up Maker")
    second = add_stock("ZZZB", "Made-up Baker")
    # One that is stored is a link straight back to the chart, with it laid over.
    r = await client.get("/search", params={"q": "baker", "then": f"compare:{first.id}"})
    assert f'href="/stocks/{first.id}?compare={second.id}"' in r.text
    assert f'href="/stocks/{second.id}"' not in r.text
    # One that is not stored is stored first, and then the same.
    sent = {"provider": "fake", "symbol": "VOW3.DE", "then": f"compare:{first.id}"}
    r = await client.post("/stocks/open", data=sent)
    assert r.status_code == 303
    assert r.headers["location"] == f"/stocks/{first.id}?compare={second.id + 1}"
    # Without it, a match is a link to its own page, as before.
    r = await client.get("/search", params={"q": "baker"})
    assert f'href="/stocks/{second.id}"' in r.text
