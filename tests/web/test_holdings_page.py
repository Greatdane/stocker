"""The Holdings page: which portfolio, what it all comes to, each holding, and the allocation.

The holdings are the golden dashboard's (``tests/services/golden_dashboard.py``). Every
symbol, name, price and rate is made up. Times are in UTC.
"""

import re
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from html import unescape

import money_data
import pytest
import time_machine
from golden_dashboard import GoldenIds, store_golden_dashboard
from httpx import AsyncClient
from sqlalchemy.orm import Session, sessionmaker

from stocker.datalayer import DataLayer
from stocker.db.models import Instrument, Portfolio
from stocker.domain.errors import ProviderUnavailable
from stocker.providers.fake import FakeProvider
from stocker.providers.registry import Credit
from stocker.services import user_settings
from stocker.services.dividends import add_manual
from stocker.services.trades import add_trades

# A Friday afternoon: New York is open, Frankfurt and Tokyo have closed.
FRIDAY = datetime(2026, 3, 6, 16, 30, tzinfo=UTC)
SATURDAY = datetime(2026, 3, 7, 12, 0, tzinfo=UTC)
HX = {"HX-Request": "true"}

AddStock = Callable[..., Instrument]


def golden(db: sessionmaker[Session], fake: FakeProvider, *, display: str = "GBP") -> GoldenIds:
    with db.begin() as session:
        user_settings.set_display_currency(session, display)
        return store_golden_dashboard(session, fake, provider="fake", usd=display == "USD")


def buy(
    db: sessionmaker[Session], portfolio_id: int, instrument_id: int, day: date, *typed: str
) -> None:
    with db.begin() as session:
        money_data.trade(
            session,
            session.get_one(Portfolio, portfolio_id),
            session.get_one(Instrument, instrument_id),
            "buy",
            day,
            *typed,
        )


def text_of(html: str) -> str:
    """What a page says, with its tags taken out and its spaces brought together."""
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def part(html: str, element_id: str) -> str:
    """The page from where the element with ``element_id`` opens."""
    assert f'id="{element_id}"' in html
    return html.split(f'id="{element_id}"', 1)[1]


async def test_the_page_prints_the_golden_figures(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    r = await client.get("/holdings")
    assert r.status_code == 200
    for text in ("£3,280.00", "£2,770.00", "£510.00", "18.41%", "£582.71", "-£72.71", "£20.60"):
        assert text in r.text
    said = text_of(r.text)
    assert "Since you bought ▲ up £510.00 (18.41%)" in said
    assert "£582.71 from share prices, -£72.71 from exchange rates" in said
    assert "Today ▲ up £20.60 (0.63%)" in said
    # Each holding: a link to its own page, what it cost, its price both ways, and its share.
    assert f'<a href="/stocks/{ids.zzze}">Made-up Euro Co</a>' in r.text
    assert "€1,000.00, €50.00 each, First in, first out" in said
    assert "€60.00 ≈ £54.00" in said
    assert "£180.00 from the share price, £40.00 from the exchange rate" in said
    for weight in ("32.9%", "39.6%", "27.5%"):
        assert weight in said
    # All portfolios: each row says whose it is.
    assert '<th scope="col">Portfolio</th>' in r.text
    assert 'aria-current="true">All portfolios</a>' in r.text
    assert "No longer held" not in said
    assert '<th scope="col">In the currency paid</th>' not in r.text
    assert 'aria-current="page">Holdings</a>' in r.text


async def test_choosing_a_portfolio_shows_its_own_figures(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    r = await client.get(f"/holdings?portfolio={ids.a}")
    said = text_of(r.text)
    for text in ("£2,380.00", "£415.00", "21.12%", "£437.40", "-£22.40", "£5.60"):
        assert text in said
    assert "£3,280.00" not in said and "Made-up Dollar Co" not in said
    # One portfolio: no column names it, and the switch shows which.
    assert '<th scope="col">Portfolio</th>' not in r.text
    assert f'<a href="/holdings?portfolio={ids.a}" class="on" aria-current="true">Broker A</a>' in (
        r.text
    )
    assert f'<a href="/holdings?portfolio={ids.b}">Broker B</a>' in r.text
    assert '<a href="/holdings">All portfolios</a>' in r.text

    assert (await client.get(f"/holdings?portfolio={ids.b + 100}")).status_code == 404


async def test_holdings_with_no_portfolio_says_how_to_start(client: AsyncClient) -> None:
    r = await client.get("/holdings")
    assert r.status_code == 200
    assert "Add a portfolio to begin." in r.text
    assert "Value" not in r.text and "<table" not in r.text and "<svg" not in r.text


async def test_a_portfolio_with_no_trade_says_so(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    with db.begin() as session:
        money_data.portfolio(session, "Made-up account")
    r = await client.get("/holdings")
    assert "There are no trades yet." in r.text
    assert "Add a portfolio to begin." not in r.text
    assert "Value" not in r.text and "<table" not in r.text and "<svg" not in r.text


async def test_the_demo_stocks_in_a_currency_with_no_rate_are_named_not_zero(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    # The fake knows what a euro buys of pounds, and nothing of dollars.
    euro = add_stock("DEMO.A", "Made-up Company A", currency="EUR")
    coin = add_stock("DEMO-USD", "Made-up Coin", currency="USD", kind="crypto")
    with db.begin() as session:
        account = money_data.portfolio(session, "Made-up account").id
    buy(db, account, euro.id, date(2026, 3, 2), "10", "90")
    buy(db, account, coin.id, date(2026, 3, 2), "0.5", "20000")

    r = await client.get("/holdings")
    said = text_of(r.text)
    # Shown in dollars, which is what a new setup starts with.
    assert "Value US$12,500.00" in said and "US$2,500.00" in said
    assert (
        "Made-up Company A in Made-up account is left out of the gain since you bought. "
        "No source had a current rate from EUR to USD when asked."
    ) in said
    # What is known of it is there: how many, what they cost, and its price in euros.
    assert "€900.00" in said and "€100.00" in said
    assert "no exchange rate to USD just now" in said
    assert not re.search(r"(?<![\d,.])0\.00", said)
    # The allocation is of what is in the total.
    assert "Crypto" in part(r.text, "allocation") and "100%" in part(r.text, "allocation")


async def test_switching_the_paid_column_sticks(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider, display="USD")
    off = await client.get("/holdings")
    assert '<th scope="col">In the currency paid</th>' not in off.text
    assert '<input type="hidden" name="on" value="1">' in off.text
    assert "£220.00" not in off.text

    r = await client.post("/holdings/paid-gain", data={"on": "1"})
    assert (r.status_code, r.headers["location"]) == (303, "/holdings")
    with db() as session:
        assert user_settings.show_paid_gain(session)
    on = await client.get("/holdings")
    assert '<th scope="col">In the currency paid</th>' in on.text
    assert '<input type="hidden" name="on" value="0">' in on.text
    said = text_of(on.text)
    # In dollars as the page is, and beside it in the pounds that were paid.
    assert "US$400.00 (36.36%) (estimated)" in said
    assert "£220.00 (25.58%)" in said
    assert "£180.00 from the share price, £40.00 from the exchange rate" in said
    assert "£95.00 (11.8%)" in said

    # The switch comes back to the portfolio and the allocation the page showed.
    r = await client.post(
        "/holdings/paid-gain", data={"on": "0", "portfolio": str(ids.a), "by": "currency"}
    )
    assert r.headers["location"] == f"/holdings?portfolio={ids.a}&by=currency"
    with db() as session:
        assert not user_settings.show_paid_gain(session)
    # Nothing typed into the address it comes back to goes anywhere else.
    r = await client.post(
        "/holdings/paid-gain", data={"on": "1", "portfolio": "//made-up.example", "by": "x"}
    )
    assert r.headers["location"] == "/holdings"


async def test_a_row_opens_to_its_trades(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    # The same share at the other broker: not in the first one's row.
    buy(db, ids.b, ids.zzze, date(2024, 5, 1), "7", "55")
    page = (await client.get("/holdings")).text
    address = f"/holdings/{ids.a}/{ids.zzze}/trades"
    # It says what the page shows, for a trade changed from the row to be answered with.
    assert f'hx-get="{address}?by=market"' in page
    one = (await client.get(f"/holdings?portfolio={ids.a}&by=currency")).text
    assert f'hx-get="{address}?by=currency&amp;shown={ids.a}"' in one
    # With scripts off, the row opens to a link to the stock's own page.
    assert f'<a class="act" href="/stocks/{ids.zzze}?portfolio={ids.a}#trades">' in page

    r = await client.get(address, headers=HX)
    assert r.status_code == 200 and "<html" not in r.text
    said = text_of(r.text)
    assert "10 Jan 2024" in said and "Bought" in said and "£860.00" in said
    assert "1 May 2024" not in said
    # More than one row can be open: each has its own place.
    assert f'id="trades-{ids.a}-{ids.zzze}"' in r.text and 'id="trades"' not in r.text

    for missing in (f"/holdings/{ids.b + 100}/{ids.zzze}/trades", f"/holdings/{ids.a}/999/trades"):
        assert (await client.get(missing, headers=HX)).status_code == 404


async def test_the_table_asks_for_itself_again_while_a_market_is_open(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    with time_machine.travel(FRIDAY, tick=False):
        open_ = (await client.get(f"/holdings?portfolio={ids.b}&by=currency")).text
        # New York is open: the page's default, 120 seconds.
        table = open_.split('<section id="holdings-table"', 1)[1].split(">", 1)[0]
        assert f'hx-get="/holdings?portfolio={ids.b}&amp;by=currency&amp;rows=' in table
        assert 'hx-trigger="every 120s"' in table
        # Frankfurt and Tokyo have closed: their prices will not change.
        quiet = (await client.get(f"/holdings?portfolio={ids.a}")).text
        assert 'hx-trigger="every' not in quiet
    with time_machine.travel(SATURDAY, tick=False):
        closed = (await client.get("/holdings")).text
        assert 'hx-trigger="every' not in closed


REFRESH = {**HX, "HX-Target": "holdings-table"}
ROWS = re.compile(r'hx-get="/holdings[^"]*[?;]rows=([^"&]*)"')


async def test_what_the_table_asks_for_is_the_figures_alone_each_to_its_place(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    fake_provider.set_quote("ZZZE", D("61"), "EUR", prev_close=D("59.40"))
    with time_machine.travel(FRIDAY, tick=False):
        page = (await client.get("/holdings")).text
        table = page.split('<section id="holdings-table"', 1)[1].split(">", 1)[0]
        # Nothing it is answered with goes in its own place: each figure goes to its own.
        assert 'hx-swap="none"' in table
        (rows,) = ROWS.findall(table)
        r = await client.get(f"/holdings?rows={rows}", headers=REFRESH)
    assert r.status_code == 200 and "<html" not in r.text and "<header" not in r.text
    # Each row's figures, and not what is under it: a trade form open there, or the
    # question a price a hundred times out asks, is left as it is.
    assert 'id="holdings-table"' not in r.text
    assert 'class="under"' not in r.text and "<details" not in r.text
    assert "<form" not in r.text.split('<section id="totals"', 1)[0]
    assert f'<template><tr id="held-{ids.a}-{ids.zzze}" hx-swap-oob="true">' in r.text
    assert f'<div id="held-{ids.a}-{ids.zzze}-problem" hx-swap-oob="true">' in r.text
    # With them the totals and the allocation, which are of the same prices.
    assert '<section id="totals" class="sheet total" hx-swap-oob="true">' in r.text
    assert '<section id="allocation" class="sheet allocation" hx-swap-oob="true">' in r.text
    # 20 more pounds' worth of the euro share: 18 at the rate now.
    assert "£3,298.00" in r.text and "€61.00" in r.text


async def test_a_table_whose_rows_have_changed_is_sent_whole_and_one_that_cannot_move_stops(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    with time_machine.travel(FRIDAY, tick=False):
        page = (await client.get("/holdings")).text
        (rows,) = ROWS.findall(page)
        # Another stock bought since: there is a row the page has no place for.
        buy(db, ids.b, ids.zzze, date(2024, 5, 1), "1", "50")
        r = await client.get(f"/holdings?rows={rows}", headers=REFRESH)
    assert r.status_code == 200
    assert r.text.lstrip().startswith('<section id="holdings-table"')
    assert 'hx-swap-oob="true"' in r.text.split(">", 1)[0]
    assert '<section id="totals" class="sheet total" hx-swap-oob="true">' in r.text

    # A page left open from Friday into Saturday, when nothing can move: the answer
    # says to stop asking (286), and its figures are still put in their places.
    with time_machine.travel(FRIDAY, tick=False):
        (rows,) = ROWS.findall((await client.get("/holdings")).text)
    with time_machine.travel(SATURDAY, tick=False):
        r = await client.get(f"/holdings?rows={rows}", headers=REFRESH)
    assert r.status_code == 286 and "<template><tr id=" in r.text


async def test_the_allocation_is_a_picture_and_a_list_that_says_the_same(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    by_market = part((await client.get("/holdings")).text, "allocation")
    assert "<svg" in by_market and '<title id="allocation-title">' in by_market
    assert by_market.count("<circle") == 3
    said = text_of(by_market)
    assert "Tokyo Stock Exchange £1,300.00 39.6%" in said
    assert "Xetra £1,080.00 32.9%" in said
    assert "New York Stock Exchange £900.00 27.5%" in said
    assert '<a href="/holdings?by=currency">By currency</a>' in by_market
    assert 'class="on" aria-current="true">By market</a>' in by_market

    by_currency = part(
        (await client.get(f"/holdings?portfolio={ids.a}&by=currency")).text, "allocation"
    )
    said = text_of(by_currency)
    assert "JPY £1,300.00 54.6%" in said and "EUR £1,080.00 45.4%" in said
    assert f'<a href="/holdings?portfolio={ids.a}">By market</a>' in by_currency
    assert (await client.get("/holdings?by=made-up")).status_code == 422


async def test_what_is_left_out_is_said_under_the_totals_and_on_its_row(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    fake_provider.fail("ZZZU", ProviderUnavailable("down"))
    r = await client.get("/holdings")
    said = text_of(r.text)
    sentence = (
        "Made-up Dollar Co in Broker B is left out of the gain since you bought. "
        "No price could be had for it just now. It is not in today's change either."
    )
    # Under the totals, on its own row, and under the allocation.
    assert said.count(sentence) == 3
    assert "Value £2,380.00" in said
    assert not re.search(r"(?<![\d,.])0\.00", said)


async def test_with_no_price_at_all_no_total_stands(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    fake_provider.fail_all(ProviderUnavailable("down"))
    nothing = (await client.get("/holdings")).text
    # No total and no picture: only what is known, and why the rest is not.
    assert "Value" not in text_of(part(nothing, "totals").split("</section>")[0])
    assert "<svg" not in nothing and "Made-up Euro Co in Broker A is left out" in nothing
    said = text_of(nothing)
    assert "€1,000.00" in said and "No price could be had for it just now." in said
    assert not re.search(r"(?<![\d,.])0\.00", said)


async def test_what_was_sold_and_what_is_no_longer_held(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    with db.begin() as session:
        money_data.trade(
            session,
            session.get_one(Portfolio, ids.b),
            session.get_one(Instrument, ids.zzzu),
            "sell",
            date(2025, 12, 1),
            "10",
            "120",
            paid_currency="GBP",
            paid_total=D("900"),
        )
    r = await client.get("/holdings")
    said = text_of(r.text)
    # 900 pounds came in for what 805 were paid for.
    assert "From shares you sold ▲ up £95.00" in said
    assert said.index("No longer held") < said.rindex("Made-up Dollar Co")
    assert said.index("Made-up Yen Co") < said.index("No longer held")
    assert "Value £2,380.00" in said

    with db.begin() as session:
        user_settings.set_hide_sold_line(session, True)
    hidden = text_of((await client.get("/holdings")).text)
    assert "From shares you sold" not in hidden and "No longer held" in hidden


async def test_dividends_are_said_to_be_counted_only_as_far_as_they_are_in_a_line_shown(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    with db.begin() as session:
        for account, stock, held, pounds in ((ids.a, ids.zzze, 20, 20), (ids.b, ids.zzzu, 10, 12)):
            add_manual(
                session,
                portfolio_id=account,
                instrument_id=stock,
                ex_date=date(2025, 6, 2),
                currency="GBP",
                per_share=D(pounds) / held,
                shares_held=D(held),
                received_total=D(pounds),
                now=datetime(2026, 1, 2, tzinfo=UTC),
            )
        user_settings.set_count_dividends_in_gains(session, True)
        money_data.trade(
            session,
            session.get_one(Portfolio, ids.b),
            session.get_one(Instrument, ids.zzzu),
            "sell",
            date(2025, 12, 1),
            "10",
            "120",
            paid_currency="GBP",
            paid_total=D("900"),
        )
    whole = text_of(part((await client.get("/holdings")).text, "totals").split("</section>")[0])
    assert "Dividends received £32.00 counted in the gains above" in whole

    with db.begin() as session:
        user_settings.set_hide_sold_line(session, True)
    some = text_of(part((await client.get("/holdings")).text, "totals").split("</section>")[0])
    # The 12 of the share that was sold are in a line that is hidden.
    assert "Dividends received £32.00 £20.00 of it counted in the gains above" in some


async def test_the_totals_carry_the_credit_of_the_source_of_their_prices(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    golden(db, fake_provider)
    assert 'class="credit"' not in (await client.get("/holdings")).text

    credit = Credit("Prices by <Made-up> Data", "https://made-up.example/?a=1&b=2", "beside_prices")
    spec = replace(data.registry.get("fake"), credit=credit)
    monkeypatch.setattr(data.registry, "get", lambda provider_id: spec)
    totals = part((await client.get("/holdings")).text, "totals").split("</section>")[0]
    assert (
        '<a class="credit" href="https://made-up.example/?a=1&amp;b=2" rel="noopener noreferrer">'
        "Prices by &lt;Made-up&gt; Data</a>" in totals
    )
    assert totals.count('class="credit"') == 1


async def test_a_name_a_source_gave_is_escaped(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    with db.begin() as session:
        session.get_one(Instrument, ids.zzze).name = "<script>alert(1)</script>"
        session.get_one(Portfolio, ids.a).name = "<b>Broker</b>"
    r = await client.get("/holdings")
    assert "<script>alert(1)</script>" not in r.text and "<b>Broker</b>" not in r.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r.text


async def test_four_thousand_trades_by_average_cost_open_in_seconds_not_minutes(
    client: AsyncClient,
    db: sessionmaker[Session],
    fake_provider: FakeProvider,
    add_stock: AddStock,
) -> None:
    # Ruling 221's limit, gone: the page took about 50 seconds. One trade a day from
    # 1 January 2015, every fourth a sell of 0.7 and the rest buys of 1.5, each day at
    # another price: 3,000 x 1.5 - 1,000 x 0.7 = 3,800 held.
    share = add_stock("ZZZE", "Made-up SE")
    fake_provider.set_quote("ZZZE", D("61"), "EUR", prev_close=D("59.40"))
    with db.begin() as session:
        user_settings.set_display_currency(session, "EUR")
        long = money_data.portfolio(session, "Long held", "average")
        add_trades(
            session,
            [
                money_data.new_trade(
                    long,
                    share,
                    "sell" if at % 4 == 3 else "buy",
                    date(2015, 1, 1) + timedelta(days=at),
                    "0.7" if at % 4 == 3 else "1.5",
                    D("10.25") + D(at * 37 % 1000) / 100,
                    fees=D("1.05"),
                )
                for at in range(4000)
            ],
            now=money_data.NOW,
            locale=money_data.LOCALE,
        )
    began = time.monotonic()
    r = await client.get("/holdings")
    taken = time.monotonic() - began
    print(f"Holdings with 4,000 trades by average cost: {taken:.2f} s")
    assert r.status_code == 200
    said = text_of(r.text)
    # 3,800 x 61.00.
    assert "3,800" in said and "€231,800.00" in said
    # Wide of the 1.6 s it takes here: the machines a release is tested on are slower.
    assert taken < 20
