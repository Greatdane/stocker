"""Trades, kept from the pages: added, edited and deleted, with the day's close as the
price to start from and a question for a price that looks typed in the wrong unit.

Every symbol, name, price, split, dividend and rate is made up. The clock stands at a
Monday afternoon.
"""

import re
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D
from html import unescape
from pathlib import Path
from typing import Any

import pytest
import time_machine
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.models import Alert, CorporateAction, DividendEntry, Instrument, Transaction
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.types import Bar, BarSeries, Dividend, Split
from stocker.main import create_app
from stocker.providers.fake import FakeProvider
from stocker.services import alerts, portfolios, user_settings
from stocker.services.history import DAILY_START
from stocker.services.instruments import instrument_refs
from stocker.web.routes_trades import close_on

NOW = datetime(2026, 6, 15, 15, 0, tzinfo=UTC)
HX = {"HX-Request": "true"}
# The page a form was opened on: the stock's own, whose trades are in the part "trades".
ON_STOCK = {"origin": "stock", "slot": "trades"}
FRIDAY = date(2026, 6, 12)
SATURDAY = date(2026, 6, 13)

AddStock = Callable[..., Instrument]


@pytest.fixture(autouse=True)
def monday() -> Iterator[None]:
    # Before the application starts: its calendars are read from the clock's day.
    with time_machine.travel(NOW, tick=False):
        yield


def words(html: str) -> str:
    """What a page says, with its tags taken out and its spaces made single."""
    return " ".join(re.sub(r"<[^>]+>", " ", unescape(html)).split())


def part(html: str, name: str) -> str:
    """The section of a page with that id, tags and all."""
    start = html.index(f'<section id="{name}"')
    return html[start : html.index("</section>", start)]


def account(db: sessionmaker[Session], name: str = "Broker A", display: str = "GBP") -> int:
    with db.begin() as session:
        user_settings.set_display_currency(session, display)
        found = portfolios.find_portfolio(session, name)
        return (found or portfolios.create_portfolio(session, name, now=NOW)).id


def trades(db: sessionmaker[Session]) -> list[Transaction]:
    with db() as session:
        return list(session.scalars(select(Transaction).order_by(Transaction.id)))


def estimates(db: sessionmaker[Session]) -> list[DividendEntry]:
    with db() as session:
        return list(session.scalars(select(DividendEntry).order_by(DividendEntry.id)))


def stored(db: sessionmaker[Session], portfolio_id: int, instrument_id: int, **more: Any) -> int:
    """A trade put straight into the table: a buy of 10 at 100 unless told otherwise."""
    with db.begin() as session:
        quote = session.get_one(Instrument, instrument_id).quote_currency
        values: dict[str, Any] = {
            "side": "buy",
            "trade_date": date(2025, 1, 10),
            "quantity": D("10"),
            "price": D("100"),
            "fee_currency": quote,
            "paid_currency": quote,
        } | more
        row = Transaction(
            user_id=1,
            portfolio_id=portfolio_id,
            instrument_id=instrument_id,
            created_at=NOW,
            **values,
        )
        session.add(row)
        session.flush()
        return row.id


def split(db: sessionmaker[Session], instrument_id: int, on: date, status: str = "applied") -> None:
    """A stored 2-for-1."""
    with db.begin() as session:
        session.add(
            CorporateAction(
                instrument_id=instrument_id,
                type="split",
                ex_date=on,
                ratio_from=1,
                ratio_to=2,
                source="fake" if status == "applied" else "manual",
                status=status,
                detected_at=NOW,
            )
        )


async def bars(
    data: DataLayer,
    db: sessionmaker[Session],
    fake: FakeProvider,
    stock: Instrument,
    closes: dict[date, str],
    through: date | None = None,
) -> None:
    """Daily closes of the stock, as the application has them stored."""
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
                for day, close in closes.items()
            ),
            adjusted_through=through or NOW.date(),
            source="fake",
        ),
    )
    with db() as session:
        ref = instrument_refs(session, [stock.id])[stock.id]
    await data.history.get(ref, "1d", DAILY_START, NOW)


def typed(portfolio_id: int, instrument_id: int, **more: str) -> dict[str, str]:
    """What the form sends for a buy of 10 at 100 on a day long past, from the stock's page."""
    return {
        "portfolio_id": str(portfolio_id),
        "instrument_id": str(instrument_id),
        "side": "buy",
        "trade_date": "2025-01-10",
        "quantity": "10",
        "price": "100",
        **ON_STOCK,
        **more,
    }


@pytest.fixture
def euro(add_stock: AddStock, fake_provider: FakeProvider) -> Instrument:
    """A share in euros at 60, one euro buying 0.90 pounds."""
    fake_provider.set_quote("ZZZE", D("60"), "EUR", prev_close=D("59.40"))
    fake_provider.set_rate("EUR", "GBP", D("0.90"))
    stock: Instrument = add_stock("ZZZE", "Made-up Euro Co", mic="XETR")
    return stock


@pytest.fixture
def pence(add_stock: AddStock, fake_provider: FakeProvider) -> Instrument:
    """A share quoted in pence, at 74.2p."""
    fake_provider.set_quote("ZZZP", D("74.2"), "GBp")
    stock: Instrument = add_stock("ZZZP", "Made-up Pence plc", currency="GBP", scale=100)
    return stock


# --- the form ------------------------------------------------------------------------------


async def test_the_stock_page_opens_the_form_in_place(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    t = stored(db, a, euro.id)
    page = (await client.get(f"/stocks/{euro.id}?portfolio={a}")).text
    section = part(page, "trades")
    context = f"origin=stock&amp;slot=trades&amp;shown={a}"
    # Each works as a link, and with scripts on asks for the form alone, for its place.
    assert f'href="/trades/new?instrument={euro.id}&amp;portfolio={a}"' in section
    assert f'hx-get="/trades/new?instrument={euro.id}&amp;portfolio={a}&amp;{context}"' in section
    assert f'href="/trades/{t}/edit"' in section
    assert f'hx-get="/trades/{t}/edit?{context}"' in section
    assert f'hx-delete="/trades/{t}?{context}"' in section
    assert section.count('hx-target="#trades-form"') == 2 and 'id="trades-form"' in section

    asked = context.replace("&amp;", "&")
    r = await client.get(f"/trades/new?instrument={euro.id}&portfolio={a}&{asked}", headers=HX)
    assert r.status_code == 200 and "<html" not in r.text
    said = words(r.text)
    for label in (
        "Portfolio",
        "Bought",
        "Sold",
        "Received",
        "Date",
        "Quantity",
        "Price per share, in EUR",
        "Fees",
        "Currency of the fees",
        "Currency paid in",
        "Total paid",
        "Total received",
        "Exchange rate",
        "Note to self",
    ):
        assert label in said
    assert "Made-up Euro Co" in said
    assert f'<option value="{a}" selected>Broker A</option>' in r.text
    assert f'name="instrument_id" value="{euro.id}"' in r.text
    assert 'hx-post="/trades"' in r.text and 'action="/trades"' in r.text
    # A share quoted in euros says nothing of a smaller unit.
    assert "smaller unit" not in said

    # Without scripts, the same form on a page of its own.
    plain = await client.get(f"/trades/new?instrument={euro.id}&portfolio={a}")
    assert plain.status_code == 200 and "<html" in plain.text
    assert 'action="/trades"' in plain.text and "Price per share, in EUR" in plain.text


async def test_a_trade_needs_a_portfolio_and_something_that_can_be_held(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument, add_stock: AddStock
) -> None:
    r = await client.get(f"/trades/new?instrument={euro.id}", headers=HX)
    assert r.status_code == 200 and "Add a portfolio to begin." in r.text
    assert 'name="price"' not in r.text

    account(db)
    index = add_stock("ZZZI", "Made-up Index", kind="index")
    r = await client.get(f"/trades/new?instrument={index.id}", headers=HX)
    assert "ZZZI cannot be traded here" in r.text and 'name="price"' not in r.text
    assert (await client.get("/trades/new?instrument=999", headers=HX)).status_code == 404


async def test_with_no_stock_named_one_is_searched_for(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    r = await client.get(f"/trades/new?portfolio={a}")
    assert r.status_code == 200 and 'name="price"' not in r.text
    assert f'name="then" value="trade:{a}"' in r.text and 'action="/search"' in r.text
    found = await client.get(f"/search?q=euro&local=1&then=trade:{a}", headers=HX)
    assert f'href="/trades/new?instrument={euro.id}&amp;portfolio={a}"' in found.text
    found = await client.get("/search?q=euro&local=1&then=trade", headers=HX)
    assert f'href="/trades/new?instrument={euro.id}"' in found.text


# --- adding --------------------------------------------------------------------------------


async def test_adding_a_buy_paid_in_pounds_gives_the_golden_figures(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    b1 = typed(
        a,
        euro.id,
        trade_date="2024-01-10",
        quantity="20",
        price="50",
        paid_currency="gbp",
        paid_total="860.00",
        note="The first one",
    )
    r = await client.post("/trades", data=b1, headers=HX)
    assert r.status_code == 200
    [row] = trades(db)
    assert (row.side, row.trade_date, row.quantity, row.price) == (
        "buy",
        date(2024, 1, 10),
        D("20"),
        D("50"),
    )
    assert (row.paid_currency, row.paid_total, row.fx_rate) == ("GBP", D("860.00"), None)
    assert (row.fees, row.fee_currency, row.note) == (D("0"), "EUR", "The first one")

    # What comes back was read from the database: the trades, for the place of the old
    # ones, and with them every part that counts the same shares.
    assert r.headers["HX-Retarget"] == "#trades" and r.headers["HX-Reswap"] == "outerHTML"
    assert "<html" not in r.text and 'name="price"' not in r.text
    assert r.text.lstrip().startswith('<section id="trades">')
    assert '<section id="position" class="position" hx-swap-oob="true">' in r.text
    assert 'id="dividends"' in r.text and 'id="splits"' in r.text
    said = words(r.text)
    assert "20 shares, €1,200.00 ≈ £1,080.00" in said
    assert "▲ up £220.00 (25.58%)" in said
    assert "10 Jan 2024 Broker A Bought 20 €50.00 £860.00 your real rate: 1 EUR = 0.86 GBP" in said
    # The chart is not sent again: it is told that what it draws has changed, and asks.
    assert r.headers["HX-Trigger"] == "alerts-changed"
    assert "once the page is loaded again" not in said

    again = words((await client.get(f"/stocks/{euro.id}")).text)
    assert "20 shares, €1,200.00 ≈ £1,080.00" in again and "£220.00" in again
    assert "your real rate: 1 EUR = 0.86 GBP" in again


async def test_the_splits_are_fetched_before_a_trade_is_checked(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument, fake_provider: FakeProvider
) -> None:
    a = account(db)
    stored(db, a, euro.id)
    # A split the application has not heard of yet makes the ten shares twenty.
    fake_provider.set_splits(
        "ZZZE", [Split(ex_date=date(2025, 6, 2), ratio_from=1, ratio_to=2, source="fake")]
    )
    sell = typed(a, euro.id, side="sell", trade_date="2025-07-01", quantity="20", price="55")
    r = await client.post("/trades", data=sell, headers=HX)
    assert r.status_code == 200 and len(trades(db)) == 2
    assert "You hold none of this." in words(r.text)


async def test_without_scripts_a_saved_trade_goes_back_to_the_stocks_page(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    plain = {k: v for k, v in typed(a, euro.id).items() if k not in ON_STOCK}
    r = await client.post("/trades", data=plain)
    assert r.status_code == 303 and r.headers["location"] == f"/stocks/{euro.id}#trades"
    assert len(trades(db)) == 1

    r = await client.post("/trades", data=plain | {"quantity": "none"})
    assert r.status_code == 422 and "<html" in r.text
    assert "Enter an amount above zero, like 21.93." in r.text and 'value="none"' in r.text
    assert len(trades(db)) == 1


async def test_one_web_form_refuses_them_with_its_fields_sentence(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    # Ten, typed with full-width digits, and a thousand with an underscore in it.
    for quantity in ("\uff11\uff10", "1_000"):
        r = await client.post("/trades", data=typed(a, euro.id, quantity=quantity), headers=HX)
        assert r.status_code == 422
        assert '-quantity-error">Enter an amount above zero, like 21.93.</p>' in r.text
        assert f'value="{quantity}"' in r.text
        assert trades(db) == []
    r = await client.post("/trades", data=typed(a, euro.id, price="\uff11\uff10\uff10"), headers=HX)
    assert r.status_code == 422
    # A price may be nothing, for shares that were received: its sentence says so.
    assert '-price-error">Enter an amount, like 21.93.</p>' in r.text
    assert trades(db) == []


async def test_a_trade_added_from_a_holdings_row_is_answered_with_the_holdings(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    t = stored(db, a, euro.id, quantity=D("20"), price=D("50"))
    opened = await client.get(f"/holdings/{a}/{euro.id}/trades?shown={a}&by=currency", headers=HX)
    slot = f"trades-{a}-{euro.id}"
    context = f"origin=holdings&amp;slot={slot}&amp;shown={a}&amp;by=currency"
    assert f'hx-get="/trades/new?instrument={euro.id}&amp;portfolio={a}&amp;{context}"' in (
        opened.text
    )
    assert f'hx-get="/trades/{t}/edit?{context}"' in opened.text
    assert f'hx-target="#{slot}-form"' in opened.text and f'id="{slot}-form"' in opened.text

    more = typed(a, euro.id, quantity="5", price="40") | {
        "origin": "holdings",
        "slot": slot,
        "shown": str(a),
        "by": "currency",
    }
    r = await client.post("/trades", data=more, headers=HX)
    assert r.status_code == 200 and len(trades(db)) == 2
    assert r.headers["HX-Retarget"] == "#holdings-page"
    assert r.headers["HX-Push-Url"] == f"/holdings?portfolio={a}&by=currency"
    said = words(r.text)
    # 25 shares at 60 euros, at 0.90 pounds to the euro.
    assert "£1,350.00" in said and "<html" not in r.text
    # A trade is not a change to the portfolios: they stay folded.
    assert '<section id="portfolios" class="portfolios">\n    <details>' in r.text


async def test_coins_that_were_received_cost_nothing_and_no_splits_are_asked_for(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    a = account(db)
    fake_provider.set_quote("ZZZC-USD", D("2000"), "USD")
    coin = add_stock("ZZZC-USD", "Made-up Coin", currency="USD", kind="crypto")
    reward = typed(a, coin.id, side="received", quantity="0.000000000000000001", price="0")
    r = await client.post("/trades", data=reward, headers=HX)
    assert r.status_code == 200
    [row] = trades(db)
    assert (row.side, row.quantity, row.price) == ("received", D("0.000000000000000001"), D("0"))
    assert "Received" in words(part(r.text, "trades"))
    assert not [call for call in fake_provider.calls if call[0] == "get_splits"]

    # What was received was not paid for: a total is refused beside its field.
    paid = reward | {"paid_currency": "GBP", "paid_total": "5"}
    r = await client.post("/trades", data=paid, headers=HX)
    assert r.status_code == 422 and "Shares that were received were not paid for" in r.text
    assert len(trades(db)) == 1


# --- the price to start from ---------------------------------------------------------------


async def test_the_price_defaults_to_the_days_close_as_it_traded(
    data: DataLayer, db: sessionmaker[Session], euro: Instrument, fake_provider: FakeProvider
) -> None:
    # Stored on today's basis: the 2-for-1 of 2 June is worked into the close of 30 May.
    await bars(data, db, fake_provider, euro, {date(2025, 5, 30): "50", date(2025, 6, 2): "51"})
    split(db, euro.id, date(2025, 6, 2))
    assert await close_on(data, euro, date(2025, 5, 30)) == D("100")
    assert await close_on(data, euro, date(2025, 6, 2)) == D("51")
    # A Saturday: no bar, and no guess from the day before.
    assert await close_on(data, euro, date(2025, 5, 31)) is None


async def test_a_close_the_split_is_not_worked_into_yet_is_as_it_traded_already(
    data: DataLayer, db: sessionmaker[Session], euro: Instrument, fake_provider: FakeProvider
) -> None:
    await bars(data, db, fake_provider, euro, {date(2025, 5, 30): "100"}, date(2025, 5, 30))
    split(db, euro.id, date(2025, 6, 2))
    assert await close_on(data, euro, date(2025, 5, 30)) == D("100")


async def test_no_close_is_offered_across_a_split_the_prices_may_not_have(
    data: DataLayer, db: sessionmaker[Session], euro: Instrument, fake_provider: FakeProvider
) -> None:
    await bars(data, db, fake_provider, euro, {date(2025, 5, 30): "50", date(2025, 6, 3): "51"})
    # Typed by hand: nothing says whether the source's prices have it worked in.
    split(db, euro.id, date(2025, 6, 2), status="manual")
    assert await close_on(data, euro, date(2025, 5, 30)) is None
    assert await close_on(data, euro, date(2025, 6, 3)) == D("51")


async def test_asking_for_a_close_asks_no_source(
    data: DataLayer, euro: Instrument, fake_provider: FakeProvider
) -> None:
    assert await close_on(data, euro, FRIDAY) is None
    assert not [call for call in fake_provider.calls if call[0] == "get_history"]


async def test_the_close_of_a_pence_share_is_given_in_pounds_and_as_quoted(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    pence: Instrument,
    fake_provider: FakeProvider,
) -> None:
    await bars(data, db, fake_provider, pence, {FRIDAY: "0.742"})
    r = await client.get(f"/trades/close?instrument={pence.id}&trade_date=2026-06-12", headers=HX)
    assert r.status_code == 200
    source = data.quotes.source_name("fake")
    assert f"The close on 12 Jun 2026 was £0.742 (74.2p), from {source}." in words(r.text)
    # The field gets it as it is typed: in pounds.
    assert 'data-close="0.742"' in r.text
    # The address the brief names works too.
    r = await client.get(f"/trades/close?instrument={pence.id}&date=2026-06-12", headers=HX)
    assert 'data-close="0.742"' in r.text


async def test_a_day_with_no_close_fills_nothing_and_says_nothing(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    euro: Instrument,
    fake_provider: FakeProvider,
) -> None:
    await bars(data, db, fake_provider, euro, {FRIDAY: "59.40"})
    said = await client.get(f"/trades/close?instrument={euro.id}&date=2026-06-12", headers=HX)
    assert f"The close on 12 Jun 2026 was €59.40, from {data.quotes.source_name('fake')}." in (
        words(said.text)
    )
    for day in ("2026-06-13", "2026-06-15", "", "yesterday"):
        r = await client.get(f"/trades/close?instrument={euro.id}&date={day}", headers=HX)
        assert r.status_code == 200 and "data-close" not in r.text and words(r.text) == ""
        # Its place is kept, for the next day that is chosen.
        assert 'class="hint close"' in r.text
    assert (await client.get("/trades/close?instrument=999&date=2026-06-12")).status_code == 404


async def test_a_typed_price_is_not_overwritten(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    euro: Instrument,
    fake_provider: FakeProvider,
) -> None:
    a = account(db)
    await bars(data, db, fake_provider, euro, {FRIDAY: "59.40"})
    form = (await client.get(f"/trades/new?instrument={euro.id}", headers=HX)).text
    # Nothing typed yet. Typing in the field is remembered, and choosing a day asks
    # for that day's close, for the place under the price.
    assert 'x-data="{ touched: false }"' in form
    assert re.search(r'name="price"[^>]*@input="touched = true"', form)
    assert re.search(
        rf'name="trade_date"[^>]*hx-get="/trades/close\?instrument={euro.id}"[^>]*'
        r'hx-trigger="change"[^>]*hx-target="next .close"',
        form,
    )
    # The answer carries the close, and puts it in the field only if nothing was typed.
    close = (await client.get(f"/trades/close?instrument={euro.id}&date=2026-06-12")).text
    assert 'data-close="59.4"' in close
    assert 'x-init="if (!touched) $refs.price.value = $el.dataset.close"' in close

    # A form that comes back with a price in it has been typed in.
    refused = await client.post(
        "/trades", data=typed(a, euro.id, price="61", quantity=""), headers=HX
    )
    assert refused.status_code == 422 and 'x-data="{ touched: true }"' in refused.text
    assert re.search(r'name="price"[^>]*value="61"', refused.text)


# --- a price in the wrong unit -------------------------------------------------------------


async def test_a_pence_share_says_how_it_is_quoted_under_the_price(
    client: AsyncClient, db: sessionmaker[Session], pence: Instrument
) -> None:
    account(db)
    # The page asks for the price, which is then the latest one known.
    await client.get(f"/stocks/{pence.id}")
    form = words((await client.get(f"/trades/new?instrument={pence.id}", headers=HX)).text)
    assert "Price per share, in GBP" in form
    assert "This share is quoted in a smaller unit: 74.2p is £0.742." in form


async def test_a_pence_price_typed_as_pounds_is_asked_about_and_nothing_is_stored(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    pence: Instrument,
    fake_provider: FakeProvider,
) -> None:
    a = account(db)
    await bars(data, db, fake_provider, pence, {FRIDAY: "0.742"})
    wrong = typed(a, pence.id, trade_date="2026-06-12", price="74.2")
    r = await client.post("/trades", data=wrong, headers=HX)
    assert r.status_code == 200 and "Did you mean £0.742?" in r.text and not trades(db)
    said = words(r.text)
    assert (
        "£74.20 a share is far above the £0.742 it closed at that day. Did you mean £0.742?" in said
    )
    assert "Use £0.742" in said and "Keep £74.20" in said
    # The form is still there, with everything typed, and each button says which.
    assert re.search(r'name="price"[^>]*value="74.2"', r.text) and 'value="2026-06-12"' in r.text
    assert '<button class="btn" name="price_meant" value="0.742">' in r.text
    assert '<button class="act" name="confirmed" value="1">' in r.text
    assert 'name="asked" value="74.2"' in r.text
    assert "HX-Retarget" not in r.headers

    r = await client.post("/trades", data=wrong | {"confirmed": "1"}, headers=HX)
    assert r.status_code == 200
    # The user said so.
    assert trades(db)[0].price == D("74.2")


async def test_the_smaller_price_is_stored_when_that_is_what_was_meant(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    pence: Instrument,
    fake_provider: FakeProvider,
) -> None:
    a = account(db)
    await bars(data, db, fake_provider, pence, {FRIDAY: "0.742"})
    wrong = typed(a, pence.id, trade_date="2026-06-12", price="74.2")
    r = await client.post(
        "/trades", data=wrong | {"asked": "74.2", "price_meant": "0.742"}, headers=HX
    )
    assert r.status_code == 200 and trades(db)[0].price == D("0.742")

    # An answer to a question about another price than is in the field now answers
    # nothing: the price in the field is asked about itself.
    changed = wrong | {"price": "80", "asked": "74.2"}
    for answer in ({"price_meant": "0.742"}, {"confirmed": "1"}):
        r = await client.post("/trades", data=changed | answer, headers=HX)
        assert r.status_code == 200 and "Did you mean £0.80?" in r.text
    assert len(trades(db)) == 1


async def test_an_ordinary_price_of_a_pence_share_is_saved_without_a_question(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    pence: Instrument,
    fake_provider: FakeProvider,
) -> None:
    a = account(db)
    await bars(data, db, fake_provider, pence, {FRIDAY: "0.742"})
    r = await client.post(
        "/trades", data=typed(a, pence.id, trade_date="2026-06-12", price="0.75"), headers=HX
    )
    assert r.status_code == 200 and "Did you mean" not in r.text
    assert trades(db)[0].price == D("0.75")
    # Just under fifty times the close is still let through, and fifty times is asked about.
    under = typed(a, pence.id, trade_date="2026-06-12", price="37.09")
    r = await client.post("/trades", data=under, headers=HX)
    assert "Did you mean" not in r.text and len(trades(db)) == 2
    r = await client.post("/trades", data=under | {"price": "37.1"}, headers=HX)
    assert "Did you mean £0.371?" in r.text and len(trades(db)) == 2


async def test_with_no_close_that_day_the_latest_price_is_what_it_is_set_beside(
    client: AsyncClient, db: sessionmaker[Session], pence: Instrument
) -> None:
    a = account(db)
    wrong = typed(a, pence.id, trade_date="2026-06-13", price="74.2")
    # Neither a close nor a price: nothing to set it beside, and it is saved.
    r = await client.post("/trades", data=wrong, headers=HX)
    assert r.status_code == 200 and "Did you mean" not in r.text and len(trades(db)) == 1

    # The page asks for the price, which is then the latest one known.
    await client.get(f"/stocks/{pence.id}")
    r = await client.post("/trades", data=wrong, headers=HX)
    assert r.status_code == 200 and len(trades(db)) == 1
    assert "£74.20 a share is far above its latest price of £0.742. Did you mean £0.742?" in words(
        r.text
    )


async def test_the_latest_price_is_set_beside_a_trade_as_shares_were_counted_on_its_day(
    client: AsyncClient, db: sessionmaker[Session], pence: Instrument
) -> None:
    a = account(db)
    await client.get(f"/stocks/{pence.id}")
    # A 2-for-1 since: a share of that day is two of today's, at 74.2p each.
    split(db, pence.id, date(2026, 6, 1))
    before = typed(a, pence.id, trade_date="2026-05-30", price="74.2")
    r = await client.post("/trades", data=before, headers=HX)
    # The latest price is said as it is, and beside it what it comes to for that day.
    assert (
        "£74.20 a share is far above its latest price, £0.742, which is £1.484 a share "
        "as shares were counted on 30 May 2026. Did you mean £0.742?"
    ) in words(r.text)
    assert "Add a trade in Made-up Pence plc ZZZP" in words(r.text)
    r = await client.post("/trades", data=before | {"price": "74.1"}, headers=HX)
    assert "Did you mean" not in r.text and len(trades(db)) == 1


async def test_a_share_quoted_in_pounds_is_never_asked_about(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    euro: Instrument,
    fake_provider: FakeProvider,
) -> None:
    a = account(db)
    await bars(data, db, fake_provider, euro, {FRIDAY: "0.742"})
    r = await client.post(
        "/trades", data=typed(a, euro.id, trade_date="2026-06-12", price="74.2"), headers=HX
    )
    assert "Did you mean" not in r.text and trades(db)[0].price == D("74.2")


# --- what is refused -----------------------------------------------------------------------


async def test_a_sell_for_more_than_is_held_is_refused_and_everything_typed_is_kept(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    stored(db, a, euro.id)
    sell = typed(
        a,
        euro.id,
        side="sell",
        trade_date="2025-03-03",
        quantity="11",
        price="120.5",
        fees="4.95",
        fee_currency="GBP",
        paid_currency="GBP",
        fx_rate="0.85",
        note="Too many",
    )
    r = await client.post("/trades", data=sell, headers=HX)
    assert r.status_code == 422 and len(trades(db)) == 1
    assert "That sells more than there is: this portfolio holds 10 of them on that date" in r.text
    assert "HX-Retarget" not in r.headers and "<html" not in r.text
    assert re.search(r'name="quantity"[^>]*value="11"[^>]*aria-invalid="true"', r.text)
    assert r.text.count('aria-invalid="true"') == 1
    for name, value in sell.items():
        if name in ("portfolio_id", "side"):
            continue
        assert re.search(rf'name="{name}"[^>]*value="{re.escape(value)}"', r.text), name
    assert re.search(r'name="side" value="sell"[^>]*checked', r.text)
    assert f'<option value="{a}" selected>' in r.text


async def test_a_total_and_a_rate_together_are_refused(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    both = typed(a, euro.id, paid_currency="GBP", paid_total="860", fx_rate="0.86")
    r = await client.post("/trades", data=both, headers=HX)
    assert r.status_code == 422 and not trades(db)
    assert "Give the total that was paid or the exchange rate, not both" in r.text
    assert re.search(r'name="fx_rate"[^>]*aria-invalid="true"', r.text)


async def test_a_trade_dated_tomorrow_is_refused(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    # Tuesday has begun in Auckland; Wednesday has begun nowhere.
    r = await client.post("/trades", data=typed(a, euro.id, trade_date="2026-06-17"), headers=HX)
    assert r.status_code == 422 and not trades(db)
    assert "The date of a trade cannot be in the future: it has not been made." in r.text
    assert re.search(r'name="trade_date"[^>]*aria-invalid="true"', r.text)


async def test_what_cannot_be_read_is_said_beside_each_field(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    wrong = typed(a, euro.id, trade_date="10/01/2025", quantity="0", price="x", fees="-1")
    r = await client.post("/trades", data=wrong | {"side": "swap", "portfolio_id": ""}, headers=HX)
    assert r.status_code == 422 and not trades(db)
    said = words(r.text)
    assert "Choose a portfolio." in said and "Choose bought, sold or received." in said
    assert "Enter a date as year-month-day, like 2026-06-10." in said
    assert "Enter an amount above zero, like 21.93." in said
    assert said.count("Enter an amount, like 21.93.") == 2

    r = await client.post("/trades", data=typed(a, euro.id, note="x" * 201), headers=HX)
    assert r.status_code == 422 and "Keep the note to 200 characters or fewer." in r.text
    r = await client.post("/trades", data=typed(999, euro.id), headers=HX)
    assert r.status_code == 422 and "That portfolio is no longer there." in r.text
    assert not trades(db)
    assert (await client.post("/trades", data=typed(a, 999), headers=HX)).status_code == 404


async def test_a_trade_from_another_site_is_refused(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    t = stored(db, a, euro.id)
    elsewhere = {"Origin": "http://evil.example"}
    assert (
        await client.post("/trades", data=typed(a, euro.id), headers=elsewhere)
    ).status_code == 403
    assert (
        await client.post(f"/trades/{t}", data=typed(a, euro.id), headers=elsewhere)
    ).status_code == 403
    assert (await client.delete(f"/trades/{t}", headers=elsewhere)).status_code == 403
    assert len(trades(db)) == 1


async def test_a_trade_when_the_splits_cannot_be_fetched_is_saved_and_says_so(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument, fake_provider: FakeProvider
) -> None:
    a = account(db)
    fake_provider.fail_all(ProviderUnavailable("down"))
    sentence = (
        "The splits and dividends of ZZZE could not be fetched just now. "
        "They will be at the next sync."
    )
    r = await client.post("/trades", data=typed(a, euro.id), headers=HX)
    assert r.status_code == 200 and len(trades(db)) == 1
    assert sentence in words(part(r.text, "trades"))

    # A refusal carries it too: the sell may be short only for want of a split.
    sell = typed(a, euro.id, side="sell", trade_date="2025-07-01", quantity="20")
    r = await client.post("/trades", data=sell, headers=HX)
    assert r.status_code == 422 and len(trades(db)) == 1
    assert "That sells more than there is" in r.text and sentence in words(r.text)


async def test_amounts_are_read_in_the_pages_locale(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data", provider="fake", scheduler_enabled=False, locale="de_DE"
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        db: sessionmaker[Session] = app.state.session_factory
        a = account(db)
        with db.begin() as session:
            stock = Instrument(
                kind="crypto",
                ticker="ZZZC",
                name="Made-up Coin",
                quote_currency="EUR",
                quote_unit_scale=1,
                created_at=NOW,
            )
            session.add(stock)
            session.flush()
            i = stock.id
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://localhost",
            headers={"Origin": "http://localhost"},
        ) as client:
            english = typed(a, i, price="1,234.56")
            r = await client.post("/trades", data=english, headers=HX)
            assert r.status_code == 422 and not trades(db)
            german = typed(a, i, quantity="0,5", price="1.234,56", fees="2,5")
            r = await client.post("/trades", data=german, headers=HX)
            assert r.status_code == 200
            [row] = trades(db)
            assert (row.quantity, row.price, row.fees) == (D("0.5"), D("1234.56"), D("2.5"))
            # And written back the same way, for the form that edits it.
            form = (await client.get(f"/trades/{row.id}/edit", headers=HX)).text
            assert re.search(r'name="price"[^>]*value="1234,56"', form)
            assert re.search(r'name="quantity"[^>]*value="0,5"', form)


# --- editing -------------------------------------------------------------------------------


async def test_editing_a_trade_changes_it_and_the_figures(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    t = stored(
        db,
        a,
        euro.id,
        trade_date=date(2024, 1, 10),
        quantity=D("20"),
        price=D("50"),
        paid_currency="GBP",
        paid_total=D("860.00"),
        note="As typed",
    )
    form = await client.get(f"/trades/{t}/edit?origin=stock&slot=trades", headers=HX)
    assert form.status_code == 200 and f'hx-post="/trades/{t}"' in form.text
    for name, value in (
        ("trade_date", "2024-01-10"),
        ("quantity", "20"),
        ("price", "50"),
        ("fees", "0"),
        ("paid_currency", "GBP"),
        ("paid_total", "860"),
        ("fx_rate", ""),
        ("note", "As typed"),
        # The fees are in the stock's own currency: nothing need be said.
        ("fee_currency", ""),
    ):
        assert re.search(rf'name="{name}"[^>]*value="{value}"', form.text), name
    assert re.search(r'name="side" value="buy"[^>]*checked', form.text)
    # A trade stays in its portfolio and its stock: neither can be chosen.
    assert "<select" not in form.text and "Broker A" in words(form.text)
    assert "Edit the trade in Made-up Euro Co ZZZE" in words(form.text)
    assert 'x-data="{ touched: true }"' in form.text

    changed = typed(a, euro.id, trade_date="2024-01-10", quantity="10", price="50")
    r = await client.post(
        f"/trades/{t}", data=changed | {"paid_currency": "GBP", "paid_total": "430"}, headers=HX
    )
    assert r.status_code == 200
    [row] = trades(db)
    assert (row.id, row.quantity, row.paid_total, row.note) == (t, D("10"), D("430"), "")
    assert r.headers["HX-Retarget"] == "#trades"
    said = words(r.text)
    assert "10 shares, €600.00 ≈ £540.00" in said and "▲ up £110.00 (25.58%)" in said

    # What an edit would leave wrong is refused, and nothing is changed.
    r = await client.post(f"/trades/{t}", data=changed | {"quantity": "0"}, headers=HX)
    assert r.status_code == 422 and trades(db)[0].quantity == D("10")
    assert f'hx-post="/trades/{t}"' in r.text


async def test_an_edit_cannot_leave_a_sell_short(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    buy = stored(db, a, euro.id)
    sell = stored(db, a, euro.id, side="sell", trade_date=date(2025, 2, 3), quantity=D("8"))
    r = await client.post(f"/trades/{buy}", data=typed(a, euro.id, quantity="7"), headers=HX)
    assert r.status_code == 422
    assert f"That would leave trade {sell}, a sell, with more to sell than there is" in r.text
    assert trades(db)[0].quantity == D("10")


async def test_an_edit_to_a_pence_price_is_asked_about_too(
    client: AsyncClient,
    data: DataLayer,
    db: sessionmaker[Session],
    pence: Instrument,
    fake_provider: FakeProvider,
) -> None:
    a = account(db)
    await bars(data, db, fake_provider, pence, {FRIDAY: "0.742"})
    t = stored(db, a, pence.id, trade_date=FRIDAY, price=D("0.74"))
    wrong = typed(a, pence.id, trade_date="2026-06-12", price="74.2")
    r = await client.post(f"/trades/{t}", data=wrong, headers=HX)
    assert r.status_code == 200 and "Did you mean £0.742?" in r.text
    assert f'hx-post="/trades/{t}"' in r.text and trades(db)[0].price == D("0.74")
    r = await client.post(f"/trades/{t}", data=wrong | {"confirmed": "1"}, headers=HX)
    assert r.status_code == 200 and trades(db)[0].price == D("74.2")


async def test_editing_a_trade_that_was_deleted_says_so(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    t = stored(db, a, euro.id)
    assert (
        await client.delete(f"/trades/{t}?origin=stock&slot=trades", headers=HX)
    ).status_code == 200

    # Another tab still shows it: the form is asked for, and then sent.
    form = await client.get(f"/trades/{t}/edit?origin=stock&slot=trades", headers=HX)
    assert form.status_code == 200 and 'name="price"' not in form.text
    assert words(form.text) == "That trade is no longer there."
    r = await client.post(f"/trades/{t}", data=typed(a, euro.id), headers=HX)
    assert r.status_code == 422 and 'name="price"' not in r.text
    assert words(r.text) == "That trade is no longer there."
    assert not trades(db)
    # Without scripts, a page that says so.
    plain = await client.get(f"/trades/{t}/edit")
    assert plain.status_code == 404 and "That trade is no longer there." in plain.text


# --- deleting ------------------------------------------------------------------------------


async def test_deleting_a_trade_deletes_it_and_the_dividend_estimates_follow(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument, fake_provider: FakeProvider
) -> None:
    a = account(db)
    fake_provider.set_dividends(
        "ZZZE",
        [Dividend(ex_date=date(2025, 5, 2), amount=D("1.50"), currency="EUR", source="fake")],
    )
    # Added from the page: the dividend is fetched, and the ten shares are estimated one.
    r = await client.post("/trades", data=typed(a, euro.id), headers=HX)
    assert r.status_code == 200
    [t] = trades(db)
    [estimate] = estimates(db)
    assert (estimate.portfolio_id, estimate.shares_held, estimate.status) == (
        a,
        D("10"),
        "estimated",
    )
    assert "10 at €1.50" in words(part(r.text, "dividends"))

    r = await client.delete(f"/trades/{t.id}?origin=stock&slot=trades", headers=HX)
    assert r.status_code == 200 and not trades(db)
    # No shares were held after all: the estimate goes with the trade.
    assert not estimates(db)
    assert r.text.lstrip().startswith('<section id="trades">')
    said = words(r.text)
    assert "You have no trades in this." in said and "10 at €1.50" not in said
    assert '<section id="position" class="position" hx-swap-oob="true">' in r.text
    assert "20 shares" not in said and "10 shares" not in said


async def test_deleting_a_trade_twice_is_a_404_and_nothing_returns(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    keep = stored(db, a, euro.id)
    t = stored(db, a, euro.id, trade_date=date(2025, 2, 3))
    first = await client.delete(f"/trades/{t}?origin=stock&slot=trades", headers=HX)
    assert first.status_code == 200
    again = await client.delete(f"/trades/{t}?origin=stock&slot=trades", headers=HX)
    assert again.status_code == 404
    assert [row.id for row in trades(db)] == [keep]
    assert (await client.delete("/trades/999", headers=HX)).status_code == 404


async def test_deleting_a_buy_that_a_sell_needs_is_refused(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    buy = stored(db, a, euro.id)
    sell = stored(db, a, euro.id, side="sell", trade_date=date(2025, 2, 3), quantity=D("8"))
    r = await client.delete(f"/trades/{buy}?origin=stock&slot=trades", headers=HX)
    assert r.status_code == 422 and len(trades(db)) == 2
    # The trades as they are, with the sentence saying why, for the place of the old ones.
    section = part(r.text, "trades")
    assert f"That would leave trade {sell}, a sell, with more to sell than there is" in section
    assert 'role="alert"' in section and section.count("<tr>") == 3
    assert "hx-swap-oob" not in r.text


async def test_a_trade_deleted_from_a_holdings_row_is_answered_with_the_holdings(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    buy = stored(db, a, euro.id)
    sell = stored(db, a, euro.id, side="sell", trade_date=date(2025, 2, 3), quantity=D("8"))
    slot = f"trades-{a}-{euro.id}"
    context = f"origin=holdings&slot={slot}&shown={a}"
    r = await client.delete(f"/trades/{buy}?{context}", headers=HX)
    # Refused: that row's trades, in their own place, with the sentence.
    assert r.status_code == 422 and r.text.lstrip().startswith(f'<section id="{slot}">')
    assert "with more to sell than there is" in r.text
    assert f'hx-delete="/trades/{buy}?origin=holdings&amp;slot={slot}&amp;shown={a}' in r.text

    r = await client.delete(f"/trades/{sell}?{context}", headers=HX)
    assert r.status_code == 200 and [row.id for row in trades(db)] == [buy]
    assert r.headers["HX-Retarget"] == "#holdings-page"
    # Ten shares again, at 60 euros and 0.90 pounds to the euro.
    assert "£540.00" in words(r.text)


# --- an alert that follows the cost --------------------------------------------------------


def following(db: sessionmaker[Session], instrument_id: int, target: str) -> int:
    """An alert for 20% above the cost of what is held, stored with ``target``."""
    with db.begin() as session:
        return alerts.create_alert(
            session,
            alerts.NewAlert(
                instrument_id=instrument_id,
                kind="pct_cost",
                direction="rises_to",
                threshold=D(target),
                follow_pct=D("20"),
            ),
            NOW,
        ).id


def followed(db: sessionmaker[Session], alert_id: int) -> tuple[D, bool]:
    with db() as session:
        alert = session.get_one(Alert, alert_id)
        return alert.threshold, alert.target_known


async def test_a_trade_typed_on_a_page_moves_the_target_at_once(
    client: AsyncClient, db: sessionmaker[Session], euro: Instrument
) -> None:
    a = account(db)
    first = stored(db, a, euro.id, quantity=D("20"), price=D("50"))
    # G15: 1000 / 20 = 50; x 1.20
    alert = following(db, euro.id, "60")
    more = typed(a, euro.id, quantity="20", price="70")
    assert (await client.post("/trades", data=more, headers=HX)).status_code == 200
    # G16: 2400 / 40 = 60; x 1.20
    assert followed(db, alert) == (D("72"), True)

    # Edited to 20 at 90: 2800 / 40 = 70; x 1.20
    second = trades(db)[1].id
    r = await client.post(f"/trades/{second}", data=more | {"price": "90"}, headers=HX)
    assert r.status_code == 200
    assert followed(db, alert) == (D("84"), True)

    # Deleted, one after the other: back to G15, and then nothing is held.
    r = await client.delete(f"/trades/{second}?origin=stock&slot=trades", headers=HX)
    assert r.status_code == 200
    assert followed(db, alert) == (D("60"), True)
    r = await client.delete(f"/trades/{first}?origin=stock&slot=trades", headers=HX)
    assert r.status_code == 200
    assert followed(db, alert) == (D("60"), False)


async def test_a_trade_is_saved_and_answered_as_saved_when_the_targets_cannot_follow(
    client: AsyncClient,
    db: sessionmaker[Session],
    euro: Instrument,
    data: DataLayer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    a = account(db)
    stored(db, a, euro.id, quantity=D("20"), price=D("50"))
    alert = following(db, euro.id, "60")

    async def failing(instrument_id: int | None = None) -> int:
        raise RuntimeError("a secret that must not be logged")

    monkeypatch.setattr(data.follow_targets, "refresh", failing)
    more = typed(a, euro.id, quantity="20", price="70")
    r = await client.post("/trades", data=more, headers=HX)
    # The trade is stored, and the answer says so: a 500 would have it typed again.
    assert r.status_code == 200 and len(trades(db)) == 2
    assert "RuntimeError" in caplog.text and "a secret" not in caplog.text
    # The target waits for the next refresh, which puts it right.
    assert followed(db, alert) == (D("60"), True)
    second = trades(db)[1].id
    r = await client.delete(f"/trades/{second}?origin=stock&slot=trades", headers=HX)
    assert r.status_code == 200 and len(trades(db)) == 1
    monkeypatch.undo()
    assert await data.follow_targets.refresh() == 0
