"""The main screens end to end, over HTTP: design §13 step 5's "done when".

Two portfolios, three stocks on three markets in three currencies, and the golden trades
B1, B5 and B4 typed into the form, as a person would do it in a browser. The figures read
off the dashboard, the Holdings page and a stock page are those of "The golden dashboard"
in the plan, worked by hand. Every symbol, name, price and rate is made up.
"""

import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D
from html import unescape
from pathlib import Path

import pytest
import time_machine
from golden_dashboard import store_golden_dashboard
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.db.models import Instrument, Transaction
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.types import Dividend, SearchHit, SymbolInfo
from stocker.providers.fake import FakeProvider
from stocker.services import user_settings

# A Friday afternoon: New York is open, Frankfurt and Tokyo have closed.
NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
HX = {"HX-Request": "true"}
# An amount of nothing, as money is written: "£0.00", and not the end of "£1,300.00" or
# the start of a rate such as "0.0055".
ZERO = re.compile(r"(?<![\d,.])0\.00(?!\d)")

# The three markets, as the fake provider names them. The fake has no symbols in the
# bundled exchange table, so the data directory's own table gives it some, as a user's
# file would: the same exchanges, each with a code of the fake's.
FAKE_EXCHANGES = """
[XETR]
name = "Xetra"
short_name = "Frankfurt (Xetra)"
country = "DE"
timezone = "Europe/Berlin"
currency = "EUR"
calendar = "XETR"
[XETR.symbols.fake]
format = "{ticker}"
exchange_codes = ["FAKE-DE"]

[XTKS]
name = "Tokyo Stock Exchange"
short_name = "Tokyo"
country = "JP"
timezone = "Asia/Tokyo"
currency = "JPY"
calendar = "XTKS"
[XTKS.symbols.fake]
format = "{ticker}"
exchange_codes = ["FAKE-JP"]

[XNYS]
name = "New York Stock Exchange"
short_name = "New York"
country = "US"
timezone = "America/New_York"
currency = "USD"
calendar = "XNYS"
[XNYS.symbols.fake]
format = "{ticker}"
exchange_codes = ["FAKE-US"]
"""

# (symbol, name, currency, the fake's code for its exchange, the MIC that code means)
STOCKS = (
    ("ZZZE", "Made-up Euro Co", "EUR", "FAKE-DE", "XETR"),
    ("ZZZJ", "Made-up Yen Co", "JPY", "FAKE-JP", "XTKS"),
    ("ZZZU", "Made-up Dollar Co", "USD", "FAKE-US", "XNYS"),
)


@pytest.fixture(autouse=True)
def fixed_clock() -> Iterator[None]:
    """The clock stands still, from before the application starts: its calendars are
    read from the clock's day. (``fixed_clock`` of ``tests/test_acceptance_money.py`` is
    that file's own.)"""
    with time_machine.travel(NOW, tick=False):
        yield


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    (data_dir / "exchanges.toml").write_text(FAKE_EXCHANGES, encoding="utf-8")
    return Settings(data_dir=data_dir, provider="fake", scheduler_enabled=False)


def text_of(html: str) -> str:
    """What a page says: scripts and tags taken out, and spaces brought together."""
    html = re.sub(r"<script\b.*?</script>", " ", html, flags=re.DOTALL)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def section(html: str, element_id: str) -> str:
    """The element with ``element_id``, to the end of the first section that closes in it."""
    assert f'id="{element_id}"' in html, element_id
    return html.split(f'id="{element_id}"', 1)[1].split("</section>", 1)[0]


def market(fake: FakeProvider) -> None:
    """What the fake provider knows: the three stocks, found by "made-up", and their prices
    and rates now and on the days of the trades."""
    hits = []
    for symbol, name, currency, code, _mic in STOCKS:
        fake.set_info(
            symbol,
            SymbolInfo(
                symbol=symbol,
                name=name,
                kind="share",
                currency=currency,
                unit_scale=1,
                exchange_code=code,
                base_asset=None,
            ),
        )
        hits.append(
            SearchHit(
                symbol=symbol,
                name=name,
                kind="share",
                exchange_code=code,
                exchange_name=None,
                source="fake",
            )
        )
    fake.set_search("made-up", hits)
    fake.set_quote("ZZZE", D("60"), "EUR", prev_close=D("59.40"))
    fake.set_quote("ZZZJ", D("2500"), "JPY", prev_close=D("2510"))
    fake.set_quote("ZZZU", D("120"), "USD", prev_close=D("118"))
    for base, rate_to_gbp, rate_to_usd in (
        ("EUR", "0.90", "1.25"),
        ("JPY", "0.0052", "0.0065"),
        ("USD", "0.75", None),
    ):
        fake.set_rate(base, "GBP", D(rate_to_gbp))
        if rate_to_usd is not None:
            fake.set_rate(base, "USD", D(rate_to_usd))
    fake.set_historical_rate("EUR", "USD", date(2024, 1, 10), D("1.10"))
    fake.set_historical_rate("JPY", "USD", date(2024, 3, 1), D("0.0070"))
    # One dividend of the euro share, a year and more after the buy: 20 shares at €1.00.
    fake.set_dividends(
        "ZZZE",
        [Dividend(ex_date=date(2025, 6, 2), amount=D("1.00"), currency="EUR", source="fake")],
    )


def named(text: str, pattern: str) -> int:
    """The id that ``text``, a page or an address, names by ``pattern``: one group of digits."""
    found = re.search(pattern, text)
    assert found, pattern
    return int(found[1])


async def typed_trade(client: AsyncClient, portfolio_id: int, stock: int, **more: str) -> None:
    """A buy typed into the trade form and sent, as a browser with no scripts sends it."""
    form = {
        "portfolio_id": str(portfolio_id),
        "instrument_id": str(stock),
        "side": "buy",
        **more,
    }
    r = await client.post("/trades", data=form)
    assert r.status_code == 303, text_of(r.text)
    assert r.headers["location"].startswith(f"/stocks/{stock}")


async def test_a_multi_currency_multi_portfolio_setup_end_to_end(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    market(fake_provider)

    # Two portfolios, each with its way of working out cost.
    for name, method in (("Broker A", "fifo"), ("Broker B", "average")):
        r = await client.post("/portfolios", data={"name": name, "cost_method": method})
        assert r.status_code in (200, 303), text_of(r.text)
    holdings = (await client.get("/holdings")).text
    a = named(holdings, r'href="/holdings\?portfolio=(\d+)"[^>]*>Broker A')
    b = named(holdings, r'href="/holdings\?portfolio=(\d+)"[^>]*>Broker B')

    # Three stocks found by name, each opened from the search and so stored on its market.
    found = await client.get("/search", params={"q": "made-up"})
    assert found.status_code == 200
    assert found.text.count('action="/stocks/open"') == 3
    ids: dict[str, int] = {}
    for symbol, name, _currency, _code, mic in STOCKS:
        assert name in found.text
        r = await client.post("/stocks/open", data={"provider": "fake", "symbol": symbol})
        assert r.status_code == 303
        ids[symbol] = named(r.headers["location"], r"/stocks/(\d+)")
        page = await client.get(r.headers["location"])
        assert page.status_code == 200 and name in page.text
        with db() as session:
            assert session.get_one(Instrument, ids[symbol]).mic == mic
    zzze, zzzj, zzzu = ids["ZZZE"], ids["ZZZJ"], ids["ZZZU"]
    # Found again, they are links to their pages and nothing is stored twice.
    again = await client.get("/search", params={"q": "made-up"})
    assert 'action="/stocks/open"' not in again.text
    for stock in ids.values():
        assert f'href="/stocks/{stock}"' in again.text

    # The golden trades B1, B5 and B4, typed into the form.
    await typed_trade(
        client,
        a,
        zzze,
        trade_date="2024-01-10",
        quantity="20",
        price="50",
        paid_currency="GBP",
        paid_total="860.00",
    )
    await typed_trade(
        client,
        a,
        zzzj,
        trade_date="2024-03-01",
        quantity="100",
        price="2000",
        fees="500",
        fee_currency="JPY",
        paid_currency="GBP",
        paid_total="1105.00",
    )
    await typed_trade(
        client,
        b,
        zzzu,
        trade_date="2024-02-01",
        quantity="10",
        price="100",
        fees="5",
        fee_currency="GBP",
        paid_currency="GBP",
        paid_total="805.00",
    )

    # The display currency, set with the switch.
    r = await client.post("/display-currency", data={"currency": "GBP", "next": "/"})
    assert (r.status_code, r.headers["location"]) == (303, "/")

    # The dashboard.
    home = (await client.get("/")).text
    top = text_of(section(home, "totals"))
    assert "Your holdings are worth £3,280.00" in top
    assert "Today ▲ up £20.60 (0.63%)" in top
    assert "Since you bought ▲ up £510.00 (18.41%)" in top
    assert "£582.71 from share prices, -£72.71 from exchange rates" in top
    ports = text_of(section(home, "portfolios"))
    assert (
        "Broker A 2 stocks, First in, first out £2,380.00 ▲ up £5.60 (0.24%) ▲ up £415.00 (21.12%)"
    ) in ports
    assert "Broker B 1 stock, Average cost £900.00 ▲ up £15.00 (1.69%) ▲ up £95.00 (11.8%)" in (
        ports
    )
    assert "All portfolios £3,280.00 ▲ up £20.60 (0.63%) ▲ up £510.00 (18.41%)" in ports
    assert not ZERO.search(text_of(home))

    # The Holdings page.
    holdings = (await client.get("/holdings")).text
    said = text_of(holdings)
    assert "Since you bought ▲ up £510.00 (18.41%)" in said
    assert "£582.71 from share prices, -£72.71 from exchange rates" in said
    assert "Today ▲ up £20.60 (0.63%)" in said
    assert "£2,770.00" in said
    assert "€1,000.00, €50.00 each, First in, first out" in said
    assert "€60.00 ≈ £54.00" in said
    assert "£180.00 from the share price, £40.00 from the exchange rate" in said
    assert "Tokyo Stock Exchange £1,300.00 39.6%" in said
    assert "Xetra £1,080.00 32.9%" in said
    assert "New York Stock Exchange £900.00 27.5%" in said
    assert not ZERO.search(said)

    # A stock page.
    euro = text_of((await client.get(f"/stocks/{zzze}")).text)
    assert "20 shares, €1,200.00 ≈ £1,080.00" in euro
    assert "▲ up £220.00 (25.58%)" in euro
    assert "£180.00 from the share price, £40.00 from the exchange rate" in euro
    assert "your real rate: 1 EUR = 0.86 GBP" in euro

    # The same, in dollars: estimated, since nothing was paid in dollars but B4.
    r = await client.post("/display-currency", data={"currency": "USD", "next": "/"})
    assert r.status_code == 303
    top = text_of(section((await client.get("/")).text, "totals"))
    assert "Your holdings are worth US$4,325.00" in top
    assert "US$815.25 (23.23%)" in top and "(estimated)" in top
    assert "US$765.50 from share prices, US$49.75 from exchange rates" in top
    euro = text_of((await client.get(f"/stocks/{zzze}")).text)
    assert "≈ US$1,500.00" in euro and "US$400.00 (36.36%) (estimated)" in euro
    assert "US$250.00 from the share price, US$150.00 from the exchange rate" in euro
    await client.post("/display-currency", data={"currency": "GBP", "next": "/"})

    # A watchlist, with a stock on it.
    r = await client.post("/watchlists", data={"name": "Ideas"})
    assert r.status_code in (200, 303), text_of(r.text)
    listed = (await client.get("/watchlists")).text
    watchlist = named(listed, r'id="watchlist-(\d+)"')
    r = await client.post(f"/watchlists/{watchlist}/items", data={"instrument_id": str(zzzj)})
    assert r.status_code in (200, 303), text_of(r.text)
    listed = text_of((await client.get(f"/watchlists?list={watchlist}")).text)
    assert "Ideas" in listed and "Made-up Yen Co" in listed

    # One pinned.
    r = await client.post("/dashboard/pins", data={"instrument_id": str(zzze)})
    assert r.status_code in (200, 303), text_of(r.text)
    pins = text_of((await client.get("/dashboard/pins", headers=HX)).text)
    assert "Made-up Euro Co ZZZE" in pins and "You hold 20, up £220.00" in pins

    # Broker B to first in, first out, and back: one share bought, nothing changes.
    for method in ("fifo", "average"):
        r = await client.post(
            f"/portfolios/{b}/method", data={"cost_method": method, "confirmed": "1"}
        )
        assert r.status_code in (200, 303), text_of(r.text)
    ports = text_of(section((await client.get("/")).text, "portfolios"))
    assert "Broker B 1 stock, Average cost £900.00" in ports

    # A split typed and then ignored: twice the shares while it applies, and back after.
    r = await client.post(
        f"/stocks/{zzzu}/splits", data={"ex_date": "2025-06-02", "new": "2", "old": "1"}
    )
    assert r.status_code in (200, 303), text_of(r.text)
    assert "20 shares" in text_of((await client.get(f"/stocks/{zzzu}")).text)
    assert "£4,180.00" in text_of(section((await client.get("/")).text, "totals"))
    r = await client.post(f"/stocks/{zzzu}/splits/2025-06-02/ignore")
    assert r.status_code in (200, 303), text_of(r.text)
    assert "10 shares" in text_of((await client.get(f"/stocks/{zzzu}")).text)
    assert "£3,280.00" in text_of(section((await client.get("/")).text, "totals"))

    # The dividend, confirmed with what arrived: income beside the gain, not in it.
    page = (await client.get(f"/stocks/{zzze}")).text
    entry = named(page, r'action="/dividends/(\d+)/confirm"')
    r = await client.post(
        f"/dividends/{entry}/confirm",
        data={"received_total": "16.20", "received_currency": "GBP", "pay_date": "2025-06-20"},
    )
    assert r.status_code == 303, text_of(r.text)
    dividends = text_of(section((await client.get(f"/stocks/{zzze}")).text, "dividends"))
    assert "£16.20" in dividends and "Confirmed" in dividends
    said = text_of((await client.get("/holdings")).text)
    assert "Dividends received £16.20" in said
    assert "Since you bought ▲ up £510.00 (18.41%)" in said

    # B4 deleted, from its stock page: gone from every page.
    with db() as session:
        b4 = session.scalars(select(Transaction.id).where(Transaction.instrument_id == zzzu)).one()
    r = await client.delete(f"/trades/{b4}", params={"origin": "stock"})
    assert r.status_code in (200, 303), text_of(r.text)
    await gone_everywhere(client, zzzu)


async def gone_everywhere(client: AsyncClient, zzzu: int) -> None:
    """Every page agrees that B4, the dollar share in Broker B, is no longer held."""
    home = (await client.get("/")).text
    top = text_of(section(home, "totals"))
    assert "Your holdings are worth £2,380.00" in top
    assert "Since you bought ▲ up £415.00 (21.12%)" in top
    ports = text_of(section(home, "portfolios"))
    assert "All portfolios £2,380.00" in ports and "Broker B" in ports
    assert "Broker B 1 stock" not in ports
    said = text_of((await client.get("/holdings")).text)
    assert "Made-up Dollar Co" not in said and "£2,380.00" in said
    stock = text_of((await client.get(f"/stocks/{zzzu}")).text)
    assert "10 shares" not in stock and "Bought 10" not in stock
    assert not ZERO.search(text_of(home))


# --- every page, and the figures that cannot be worked out ---------------------------------

PAGES = ("/", "/holdings", "/watchlists", "/alerts", "/settings/notifications", "/search?q=made")


def golden(db: sessionmaker[Session], fake: FakeProvider) -> tuple[int, int, int]:
    with db.begin() as session:
        user_settings.set_display_currency(session, "GBP")
        ids = store_golden_dashboard(session, fake, provider="fake")
    return ids.zzze, ids.zzzj, ids.zzzu


async def test_every_page_renders_for_a_new_install_and_for_the_golden_one(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    for path in PAGES:
        assert (await client.get(path)).status_code == 200, path
    stocks = golden(db, fake_provider)
    for path in (*PAGES, *(f"/stocks/{stock}" for stock in stocks)):
        r = await client.get(path)
        assert r.status_code == 200, path
        assert not ZERO.search(text_of(r.text)), path


async def test_no_page_shows_a_zero_for_a_figure_it_could_not_work_out(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    stocks = golden(db, fake_provider)
    # Every quote and every rate fails.
    fake_provider.fail_all(ProviderUnavailable("down"))
    for path in ("/", "/holdings", *(f"/stocks/{stock}" for stock in stocks)):
        r = await client.get(path)
        assert r.status_code == 200, path
        said = text_of(r.text)
        assert not ZERO.search(said), (path, ZERO.search(said))
    said = text_of((await client.get("/holdings")).text)
    assert "No price could be had for it just now." in said


async def test_a_delete_in_one_place_is_gone_everywhere(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    _zzze, _zzzj, zzzu = golden(db, fake_provider)
    with db() as session:
        b4 = session.scalars(select(Transaction.id).where(Transaction.instrument_id == zzzu)).one()
    # From the Holdings page this time.
    r = await client.delete(f"/trades/{b4}", params={"origin": "holdings"}, headers=HX)
    assert r.status_code == 200, text_of(r.text)
    with db() as session:
        assert session.scalar(select(func.count()).select_from(Transaction)) == 2
    await gone_everywhere(client, zzzu)
    # Sent again, nothing comes back.
    again = await client.delete(f"/trades/{b4}", params={"origin": "holdings"}, headers=HX)
    assert again.status_code == 404
    await gone_everywhere(client, zzzu)
