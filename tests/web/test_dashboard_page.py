"""The dashboard, at ``/``: what the holdings come to, the alerts closest to firing and
those fired lately, the day's biggest movers on the watchlists, and each portfolio.

The holdings are the golden dashboard's (``tests/services/golden_dashboard.py``). Every
symbol, name, price and rate is made up. Times are in UTC.
"""

import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D
from html import unescape

import money_data
import pytest
import time_machine
from fastapi import FastAPI
from golden_dashboard import GoldenIds, store_golden_dashboard
from httpx import AsyncClient
from sqlalchemy.orm import Session, sessionmaker

from stocker.datalayer import DataLayer
from stocker.db.models import Alert, Instrument, NotificationLog, Portfolio
from stocker.domain.errors import ProviderUnavailable
from stocker.providers.fake import FakeProvider
from stocker.providers.registry import Credit
from stocker.services import user_settings
from stocker.services.watchlists import add_item, create_watchlist

# A Friday afternoon: New York is open, Frankfurt and Tokyo have closed.
NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
SATURDAY = datetime(2026, 1, 3, 12, 0, tzinfo=UTC)
HX = {"HX-Request": "true"}
# An amount of nothing, as money is written: "£0.00", and not the end of "£1,300.00".
ZERO = re.compile(r"(?<![\d,.])0\.00")

pytestmark = pytest.mark.usefixtures("frozen")


@pytest.fixture
def frozen(app: FastAPI) -> Iterator[None]:
    """The clock stands still, once the application is up."""
    with time_machine.travel(NOW, tick=False):
        yield


def golden(db: sessionmaker[Session], fake: FakeProvider, *, display: str = "GBP") -> GoldenIds:
    with db.begin() as session:
        user_settings.set_display_currency(session, display)
        return store_golden_dashboard(session, fake, provider="fake", usd=display == "USD")


def text_of(html: str) -> str:
    """What a page says, with its tags taken out and its spaces brought together."""
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def section(html: str, element_id: str) -> str:
    """The element with ``element_id``, to the end of the first section that closes in it."""
    assert f'id="{element_id}"' in html, element_id
    return html.split(f'id="{element_id}"', 1)[1].split("</section>", 1)[0]


def stock(
    db: sessionmaker[Session],
    fake: FakeProvider,
    ticker: str,
    price: str,
    prev_close: str | None = None,
    *,
    currency: str = "USD",
    mic: str | None = None,
) -> int:
    with db.begin() as session:
        stored = money_data.instrument(
            session, currency=currency, ticker=ticker, mic=mic, provider="fake"
        )
        stored.name = f"Made-up {ticker}"
        instrument_id = stored.id
    fake.set_quote(
        ticker, D(price), currency, prev_close=None if prev_close is None else D(prev_close)
    )
    return instrument_id


def alert_on(
    db: sessionmaker[Session], instrument_id: int, threshold: str, status: str = "active"
) -> int:
    with db.begin() as session:
        row = Alert(
            user_id=1,
            instrument_id=instrument_id,
            direction="rises_to",
            threshold=D(threshold),
            original_threshold=D(threshold),
            status=status,
            created_at=NOW,
        )
        session.add(row)
        session.flush()
        return row.id


def watch(db: sessionmaker[Session], name: str, *instrument_ids: int) -> int:
    with db.begin() as session:
        list_id = create_watchlist(session, name, now=NOW).id
        for instrument_id in instrument_ids:
            add_item(session, list_id, instrument_id, now=NOW)
        return list_id


def hide(db: sessionmaker[Session], *sections: user_settings.DashboardSection) -> None:
    with db.begin() as session:
        for name in sections:
            user_settings.set_section_shown(session, name, False)


async def test_the_home_page_is_the_dashboard(client: AsyncClient) -> None:
    r = await client.get("/")
    assert r.status_code == 200
    assert '<a href="/" class="here" aria-current="page">Dashboard</a>' in r.text
    assert "<title>Dashboard · stocker</title>" in r.text


async def test_the_golden_dashboard_prints_as_worked(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    r = await client.get("/")
    assert r.status_code == 200
    for text in (
        "£3,280.00",
        "£20.60",
        "0.63%",
        "£510.00",
        "18.41%",
        "£582.71 from share prices, -£72.71 from exchange rates",
    ):
        assert text in text_of(r.text)
    top = text_of(section(r.text, "totals"))
    assert "Your holdings are worth £3,280.00" in top
    assert "Today ▲ up £20.60 (0.63%)" in top
    assert "Since you bought ▲ up £510.00 (18.41%)" in top
    assert "Open holdings" in top and 'href="/holdings"' in section(r.text, "totals")
    # Each portfolio, and all of them: the last row is the figure at the top.
    ports = text_of(section(r.text, "portfolios"))
    assert (
        "Broker A 2 stocks, First in, first out £2,380.00 ▲ up £5.60 (0.24%) ▲ up £415.00 (21.12%)"
    ) in ports
    assert "Broker B 1 stock, Average cost £900.00 ▲ up £15.00 (1.69%) ▲ up £95.00 (11.8%)" in (
        ports
    )
    assert "All portfolios £3,280.00 ▲ up £20.60 (0.63%) ▲ up £510.00 (18.41%)" in ports
    assert f'href="/holdings?portfolio={ids.a}"' in section(r.text, "portfolios")
    assert not ZERO.search(text_of(r.text))


async def test_in_dollars_the_gain_is_marked_estimated(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider, display="USD")
    r = await client.get("/")
    top = text_of(section(r.text, "totals"))
    assert "US$815.25" in top and "(estimated)" in top
    ports = text_of(section(r.text, "portfolios"))
    assert re.search(r"All portfolios .*US\$815\.25 \(23\.23%\) \(estimated\)", ports)


async def test_a_holding_left_out_is_named_under_the_totals_and_in_its_portfolios_row(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    fake_provider.fail("ZZZU", ProviderUnavailable("down"))
    r = await client.get("/")
    sentence = (
        "Made-up Dollar Co in Broker B is left out of the gain since you bought. "
        "No price could be had for it just now. It is not in today's change either."
    )
    assert sentence in text_of(section(r.text, "totals"))
    assert sentence in text_of(section(r.text, "portfolios"))
    assert "Your holdings are worth £2,380.00" in text_of(section(r.text, "totals"))
    assert not ZERO.search(text_of(r.text))


async def test_an_empty_dashboard_shows_no_totals_and_says_how_to_start(
    client: AsyncClient,
) -> None:
    r = await client.get("/")
    assert r.status_code == 200 and "Add a portfolio and a trade" in r.text
    assert "£0.00" not in r.text and "US$0.00" not in r.text
    said = text_of(r.text)
    assert "Your holdings are worth" not in said
    assert "No alerts yet." in said and 'href="/alerts"' in r.text
    assert "Make a list to start watching stocks." in said
    assert "Add a portfolio to begin." in said
    assert "All portfolios" not in said


async def test_prices_are_asked_for_once_for_the_whole_page(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    other = stock(db, fake_provider, "ZZZW", "10", "9")
    alert_on(db, ids.zzzu, "125")
    alert_on(db, other, "11")
    watch(db, "Made-up list", ids.zzze, other)
    fake_provider.calls.clear()
    r = await client.get("/")
    assert r.status_code == 200
    asked = [symbols for name, symbols in fake_provider.calls if name == "get_quotes"]
    # Each price is asked for once: the holdings' together, then what else is shown.
    every = [symbol for symbols in asked for symbol in symbols]
    assert sorted(every) == ["ZZZE", "ZZZJ", "ZZZU", "ZZZW"]


async def test_alerts_are_sorted_by_how_close_they_are(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    far = stock(db, fake_provider, "ZZZF", "69.36", currency="EUR")
    near = stock(db, fake_provider, "ZZZN", "390.84")
    alert_on(db, far, "76")
    alert_on(db, near, "400")
    alerts = section((await client.get("/")).text, "alerts")
    said = text_of(alerts)
    assert said.index("Made-up ZZZN") < said.index("Made-up ZZZF")
    assert "Watch at US$400.00 US$9.16 away 2.34%" in said
    assert "Watch at €76.00 €6.64 away 9.57%" in said
    assert "All alerts (2)" in said and 'href="/alerts"' in alerts


async def test_each_near_alert_is_said_in_one_sentence_by_its_direction_and_whether_held(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    watched = stock(db, fake_provider, "ZZZW", "10")
    with db.begin() as session:
        for instrument_id, direction, threshold in (
            (ids.zzze, "rises_to", "70"),
            (ids.zzze, "falls_to", "55"),
            (watched, "rises_to", "11"),
            (watched, "falls_to", "9.5"),
        ):
            session.add(
                Alert(
                    user_id=1,
                    instrument_id=instrument_id,
                    direction=direction,
                    threshold=D(threshold),
                    original_threshold=D(threshold),
                    status="active",
                    created_at=NOW,
                )
            )
    alerts = section((await client.get("/")).text, "alerts")
    said = text_of(alerts)
    assert "Sell at €70.00" in said and "Warn me at €55.00" in said
    assert "Watch at US$11.00" in said and "Buy at US$9.50" in said
    assert "<b>Sell</b> at €70.00" in unescape(alerts)


async def test_a_fired_alert_is_listed_under_fired_recently_and_not_among_the_near(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    sap = stock(db, fake_provider, "ZZZS", "212.40", currency="EUR")
    fired = alert_on(db, sap, "215", "fired")
    with db.begin() as session:
        session.add(
            NotificationLog(
                alert_id=fired,
                sent_at=datetime(2026, 1, 1, 16, 42, tzinfo=UTC),
                cause="target_reached",
                price=D("214.90"),
                channel="in_app",
                title="Made-up ZZZS fell to €214.90",
                body="",
                delivered=True,
            )
        )
    said = text_of(section((await client.get("/")).text, "alerts"))
    assert "Fired recently" in said
    assert "Made-up ZZZS fell to €214.90 1 Jan 2026, 16:42 UTC" in said
    assert "€2.60 away" not in said
    # Nothing is waiting: none is near, and there is an alert all the same.
    assert "No alert is waiting for a price." in said and "No alerts yet." not in said


async def test_the_movers_are_the_biggest_moves_either_way_each_stock_once(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    up = stock(db, fake_provider, "ZZUP", "102", "100")
    down = stock(db, fake_provider, "ZZDN", "97", "100")
    still = stock(db, fake_provider, "ZZST", "100.5", "100")
    tech = watch(db, "Tech", up, down)
    other = watch(db, "Other", down, still)
    r = await client.get("/")
    movers = section(r.text, "movers")
    said = text_of(movers)
    assert said.index("Made-up ZZDN") < said.index("Made-up ZZUP") < said.index("Made-up ZZST")
    assert said.count("Made-up ZZDN") == 1
    assert "▼ down 3%" in said and "▲ up 2%" in said
    # Where each price came from and when is there to be read, not only to hover over.
    assert said.count("at 15:00 UTC, from Fake") == 3
    assert '<small class="age">' in movers and "title=" not in movers
    assert f'href="/watchlists?list={tech}"' in movers and "Tech (2)" in said
    assert f'href="/watchlists?list={other}"' in movers and "Other (2)" in said


async def test_a_hidden_section_is_not_rendered_or_worked_out(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    alert_on(db, ids.zzzu, "125")
    watch(db, "Tech", ids.zzze)
    hide(db, "totals", "portfolios", "watchlists")
    fake_provider.calls.clear()
    r = await client.get("/")
    assert 'id="totals"' not in r.text and 'id="portfolios"' not in r.text
    assert 'id="movers"' not in r.text and 'id="alerts"' in r.text
    # Only the price the alert is measured from was asked for.
    assert [call for call in fake_provider.calls if call[0] == "get_quotes"] == [
        ("get_quotes", ("ZZZU",))
    ]
    hide(db, "alerts", "pins")
    fake_provider.calls.clear()
    r = await client.get("/")
    assert r.status_code == 200 and 'id="alerts"' not in r.text and 'id="pins"' not in r.text
    assert fake_provider.calls == []


async def test_the_sold_line_is_shown_and_can_be_hidden(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    with db.begin() as session:
        money_data.trade(
            session,
            session.get_one(Portfolio, ids.b),
            session.get_one(Instrument, ids.zzzu),
            "sell",
            datetime(2025, 12, 1).date(),
            "10",
            "120",
            paid_currency="GBP",
            paid_total=D("900"),
        )
    said = text_of((await client.get("/")).text)
    assert "From shares you sold ▲ up £95.00" in said
    with db.begin() as session:
        user_settings.set_hide_sold_line(session, True)
    assert "From shares you sold" not in text_of((await client.get("/")).text)


async def test_each_section_carries_the_credit_of_its_prices_once(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = golden(db, fake_provider)
    alert_on(db, ids.zzzu, "125")
    watch(db, "Tech", ids.zzze, ids.zzzu)
    assert 'class="credit"' not in (await client.get("/")).text

    credit = Credit("Prices by <Made-up> Data", "https://made-up.example/?a=1&b=2", "beside_prices")
    spec = replace(data.registry.get("fake"), credit=credit)
    monkeypatch.setattr(data.registry, "get", lambda provider_id: spec)
    r = await client.get("/")
    link = (
        '<a class="credit" href="https://made-up.example/?a=1&amp;b=2" rel="noopener noreferrer">'
        "Prices by &lt;Made-up&gt; Data</a>"
    )
    for part in ("totals", "alerts", "movers", "portfolios"):
        assert section(r.text, part).count(link) == 1, part


async def test_the_page_asks_for_itself_again_while_a_market_is_open(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    golden(db, fake_provider)
    # New York is open: the page's default, 120 seconds.
    page = (await client.get("/")).text
    assert 'id="dashboard" class="parts" hx-get="/" hx-trigger="every 120s"' in page
    fake_provider.set_quote("ZZZE", D("61"), "EUR", prev_close=D("59.40"))
    with time_machine.travel(SATURDAY, tick=False):
        assert 'hx-trigger="every' not in (await client.get("/")).text
        fake_provider.set_quote("ZZZE", D("61"), "EUR", prev_close=D("59.40"))
        part = await client.get("/", headers={**HX, "HX-Target": "dashboard"})
    assert part.status_code == 200 and "<html" not in part.text and "<header" not in part.text
    assert part.text.lstrip().startswith('<div id="dashboard"')
    # The place of the pinned stocks is kept as it is: it loads itself.
    assert 'id="pins" hx-preserve="true"' in part.text


async def test_a_name_a_source_gave_is_escaped(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    alert_on(db, ids.zzze, "65")
    watch(db, "<i>list</i>", ids.zzze)
    with db.begin() as session:
        session.get_one(Instrument, ids.zzze).name = "<script>alert(1)</script>"
        session.get_one(Portfolio, ids.a).name = "<b>Broker</b>"
    r = await client.get("/")
    for raw in ("<script>alert(1)</script>", "<b>Broker</b>", "<i>list</i>"):
        assert raw not in r.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r.text


async def test_with_the_portfolios_hidden_no_portfolio_is_worked_out_on_its_own(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    golden(db, fake_provider)
    hide(db, "portfolios")
    asked: list[int | None] = []
    summary = data.holdings.summary

    async def counted(display: str, portfolio_id: int | None = None, **more: object) -> object:
        asked.append(portfolio_id)
        return await summary(display, portfolio_id, **more)  # type: ignore[arg-type]

    monkeypatch.setattr(data.holdings, "summary", counted)
    r = await client.get("/")
    assert "£3,280.00" in text_of(section(r.text, "totals")) and 'id="portfolios"' not in r.text
    assert asked == [None]


async def test_alerts_with_no_price_to_measure_from_say_so(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    gone = stock(db, fake_provider, "ZZZG", "10")
    alert_on(db, gone, "11")
    fake_provider.fail("ZZZG", ProviderUnavailable("down"))
    said = text_of(section((await client.get("/")).text, "alerts"))
    assert "No price could be had for your alerts just now." in said
    assert "No alert is waiting for a price." not in said and "No alerts yet." not in said
