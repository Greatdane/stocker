"""The Alerts page: every alert by how near it is, and what is done to one from it.

Every symbol, name and price is made up. The clock stands at Wednesday 4 March 2026,
15:00 UTC: Frankfurt and New York are both trading.
"""

import re
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from html import unescape
from typing import Any

import pytest
import time_machine
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import (
    Alert,
    CorporateAction,
    Instrument,
    NotificationLog,
    Transaction,
)
from stocker.providers.fake import FakeProvider
from stocker.services import portfolios, user_settings

HTMX = {"HX-Request": "true"}
WEDNESDAY = datetime(2026, 3, 4, 15, 0, tzinfo=UTC)
SATURDAY = datetime(2026, 3, 7, 12, 0, tzinfo=UTC)
D = Decimal

AddStock = Callable[..., Instrument]


@pytest.fixture(autouse=True)
def wednesday() -> Iterator[None]:
    # Before the application starts: its calendars are read from the clock's day.
    with time_machine.travel(WEDNESDAY, tick=False):
        yield


def words(html: str) -> str:
    """What a page says, with its tags taken out and its spaces made single."""
    return " ".join(re.sub(r"<[^>]+>", " ", unescape(html)).split())


def notes(html: str) -> list[str]:
    """The note of each row, in the order of the rows."""
    return re.findall(r'<span class="note">([^<]*)</span>', html)


def row_of(html: str, alert_id: int) -> str:
    """What the row of one alert says."""
    found = re.search(rf'<tr id="alert-row-{alert_id}".*?</tr>', html, re.DOTALL)
    assert found is not None, alert_id
    return words(found[0])


def main_of(html: str) -> str:
    """An answer without what it sends to other places: what goes where it was asked for.

    Each such part stands at the end of the answer, by itself: from the first of them on.
    """
    found = re.search(r"<(?:div|p)\b[^>]*hx-swap-oob=|<template>", html)
    return (html if found is None else html[: found.start()]).strip()


def said_of(html: str) -> str:
    """What an answer puts in the place of the sentence saying what was just done."""
    found = re.search(
        r'<p id="alerts-said" class="said" role="status" hx-swap-oob="innerHTML">([^<]*)</p>',
        html,
    )
    assert found is not None, html
    return unescape(found[1])


def taken_out(html: str) -> list[int]:
    """The alerts whose rows an answer takes out of the page."""
    return [int(one) for one in re.findall(r'hx-swap-oob="delete:#alert-(\d+)"', html)]


def picker_of(html: str) -> str:
    """What an answer puts in the place of the choice of a stock to add an alert on."""
    found = re.search(r'<div id="alerts-picker" hx-swap-oob="true">.*?\n</div>', html, re.DOTALL)
    assert found is not None, html
    return unescape(found[0])


def stored_alerts(db: sessionmaker[Session]) -> list[Alert]:
    with db() as session:
        return list(session.scalars(select(Alert).order_by(Alert.id)))


def stored(db: sessionmaker[Session], stock: Instrument, **more: Any) -> int:
    """An alert put straight into the table: rises to 76 unless told otherwise."""
    values: dict[str, Any] = {
        "direction": "rises_to",
        "threshold": D("76"),
        "created_at": datetime(2026, 3, 3, 12, 0, tzinfo=UTC),
    } | more
    values.setdefault("original_threshold", values["threshold"])
    with db.begin() as session:
        row = Alert(user_id=1, instrument_id=stock.id, **values)
        session.add(row)
        session.flush()
        return row.id


def day_move(db: sessionmaker[Session], stock: Instrument, **more: Any) -> int:
    return stored(db, stock, kind="pct_day", direction="moves", threshold=D("5"), **more)


def bought(db: sessionmaker[Session], stock: Instrument, quantity: str, price: str) -> None:
    with db.begin() as session:
        found = portfolios.find_portfolio(session, "Broker A")
        portfolio = found or portfolios.create_portfolio(session, "Broker A", now=WEDNESDAY)
        session.add(
            Transaction(
                user_id=1,
                portfolio_id=portfolio.id,
                instrument_id=stock.id,
                side="buy",
                trade_date=date(2025, 1, 10),
                quantity=D(quantity),
                price=D(price),
                fee_currency=stock.quote_currency,
                paid_currency=stock.quote_currency,
                created_at=WEDNESDAY,
            )
        )


@pytest.fixture
def wagen(add_stock: AddStock, fake_provider: FakeProvider) -> Instrument:
    """A share in euros at 69.36, on Frankfurt."""
    fake_provider.set_quote("VOWX.DE", D("69.36"), "EUR")
    return add_stock("VOWX.DE", "Made-up Wagen", mic="XETR")


async def test_root_is_the_dashboard_and_no_longer_sends_to_alerts(client: AsyncClient) -> None:
    r = await client.get("/")
    assert r.status_code == 200 and "location" not in r.headers
    assert '<a href="/" class="here" aria-current="page">Dashboard</a>' in r.text


async def test_page_uses_the_agreed_wording(client: AsyncClient) -> None:
    r = await client.get("/alerts")
    assert r.status_code == 200
    page = unescape(r.text)
    assert '<html lang="en-GB" dir="ltr">' in page
    assert "<h1>Alerts</h1>" in page and "No alerts yet." in page
    # An alert is added from a stock's own page: no symbol is typed here any more.
    assert "Yahoo symbol" not in page and 'name="symbol"' not in page


async def test_a_falls_to_alert_is_labelled_buy(
    client: AsyncClient, add_alert: Callable[..., int]
) -> None:
    add_alert(threshold="62", direction="falls_to")
    page = (await client.get("/alerts")).text
    assert "<b>Buy</b>" in page and "€62.00" in page and "<b>Watch</b>" not in page


async def test_a_days_move_and_a_followed_cost_are_listed_for_what_they_are(
    client: AsyncClient, add_alert: Callable[..., int], db: sessionmaker[Session]
) -> None:
    moves, follows = add_alert(), add_alert()
    with db.begin() as session:
        day = session.get_one(Alert, moves)
        day.kind, day.direction, day.threshold = "pct_day", "moves", Decimal("5")
        cost = session.get_one(Alert, follows)
        cost.kind, cost.follow_pct, cost.threshold = "pct_cost", Decimal("20"), Decimal("60")
    page = unescape((await client.get("/alerts")).text)
    assert "<b>Moves</b> 5% in a day" in page
    assert "<b>Watch</b> €60.00, 20% above your cost" in page
    assert "€5.00" not in page and "falls to" not in page


async def test_delete_sticks(
    client: AsyncClient, add_alert: Callable[..., int], db: sessionmaker[Session]
) -> None:
    alert_id = add_alert(note="Sell half")
    assert "Sell half" in (await client.get("/alerts")).text

    r = await client.delete(f"/alerts/{alert_id}")
    assert r.status_code == 200
    assert r.text == ""
    assert "Sell half" not in (await client.get("/alerts")).text
    assert stored_alerts(db) == []


async def test_deleting_an_alert_that_is_gone_is_a_404(client: AsyncClient) -> None:
    assert (await client.delete("/alerts/999")).status_code == 404
    assert (await client.post("/alerts/999/pause")).status_code == 404


async def test_pause_and_resume(
    client: AsyncClient, add_alert: Callable[..., int], db: sessionmaker[Session]
) -> None:
    alert_id = add_alert()

    r = await client.post(f"/alerts/{alert_id}/pause")
    assert r.status_code == 303
    assert [a.status for a in stored_alerts(db)] == ["paused"]
    page = (await client.get("/alerts")).text
    assert "Paused" in page and f"/alerts/{alert_id}/resume" in page

    r = await client.post(f"/alerts/{alert_id}/resume", headers=HTMX)
    assert r.status_code == 200
    assert "<html" not in r.text and r.text.lstrip().startswith(f'<tr id="alert-row-{alert_id}"')
    assert f"/alerts/{alert_id}/pause" in r.text
    assert [a.status for a in stored_alerts(db)] == ["active"]


async def test_switching_a_fired_alert_back_on(
    client: AsyncClient, add_alert: Callable[..., int], db: sessionmaker[Session]
) -> None:
    alert_id = add_alert(status="fired")
    page = (await client.get("/alerts")).text
    assert "Fired" in page and f"/alerts/{alert_id}/switch_on" in page

    r = await client.post(f"/alerts/{alert_id}/switch_on")
    assert r.status_code == 303
    assert [a.status for a in stored_alerts(db)] == ["active"]


async def test_switching_back_on_arms_and_resuming_does_not(
    client: AsyncClient, add_alert: Callable[..., int], db: sessionmaker[Session]
) -> None:
    """The one writer's rules, through the pages: a pause is no way round the wait of
    an alert that has fired and waits for the price to move back."""
    fired, waiting = add_alert(status="fired"), add_alert(status="paused")
    with db.begin() as session:
        session.get_one(Alert, fired).armed = False
        session.get_one(Alert, waiting).armed = False
    await client.post(f"/alerts/{fired}/switch_on")
    await client.post(f"/alerts/{waiting}/resume")
    assert [(a.status, a.armed) for a in stored_alerts(db)] == [
        ("active", True),
        ("active", False),
    ]
    assert (await client.post("/alerts/999/pause")).status_code == 404


@pytest.mark.parametrize(
    ("status", "action"),
    [("fired", "pause"), ("fired", "resume"), ("paused", "switch_on"), ("active", "switch_on")],
)
async def test_an_action_that_does_not_fit_the_status_changes_nothing(
    client: AsyncClient,
    add_alert: Callable[..., int],
    db: sessionmaker[Session],
    status: str,
    action: str,
) -> None:
    alert_id = add_alert(status=status)
    r = await client.post(f"/alerts/{alert_id}/{action}")
    assert r.status_code == 303
    assert [a.status for a in stored_alerts(db)] == [status]


async def test_note_is_escaped(client: AsyncClient, add_alert: Callable[..., int]) -> None:
    add_alert(note="<script>x</script>")
    page = (await client.get("/alerts")).text
    assert "<script>x</script>" not in page
    assert "&lt;script&gt;x&lt;/script&gt;" in page


async def test_pages_work_without_the_built_stylesheet(client: AsyncClient) -> None:
    """The stylesheet is a build output; the vendored scripts and fonts are always there."""
    for path in (
        "/static/vendor/htmx.min.js",
        "/static/vendor/alpine.min.js",
        "/static/fonts/IBMPlexSans-Regular-Latin1.woff2",
    ):
        assert (await client.get(path)).status_code == 200


async def test_stored_target_too_long_to_be_a_price_still_shows_and_can_be_deleted(
    client: AsyncClient, add_alert: Callable[..., int], db: sessionmaker[Session]
) -> None:
    alert_id = add_alert(threshold="9" * 35, direction="falls_to")
    r = await client.get("/alerts")
    assert r.status_code == 200
    assert "€" + ",".join(["99"] + ["999"] * 11) + ".00" in r.text
    assert f'hx-delete="/alerts/{alert_id}"' in r.text
    # Nothing is measured from: no price is known for it here.
    assert "No price just now" in r.text

    assert (await client.delete(f"/alerts/{alert_id}")).status_code == 200
    assert stored_alerts(db) == []


async def test_fired_time_names_its_zone(
    client: AsyncClient, add_alert: Callable[..., int]
) -> None:
    add_alert(status="fired")
    page = unescape((await client.get("/alerts")).text)
    assert "Fired 2 Jan 2026, 15:00 UTC" in page


# --- how near each alert is ----------------------------------------------------------------


async def test_the_rows_are_in_order_of_how_near_they_are(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
    wagen: Instrument,
) -> None:
    """G4: a reached alert, G1, G3, G2 and one with no price; then a paused one, then
    the fired, the last fired first."""
    fake_provider.set_quote("ZZZB", D("47.75"), "EUR", prev_close=D("50.00"))
    fake_provider.set_quote("ZZZC", D("101.80"), "EUR", prev_close=D("100.00"))
    falling = add_stock("ZZZB", "Made-up B")
    rising = add_stock("ZZZC", "Made-up C")
    silent = add_stock("ZZZD", "Made-up D")
    # Made in another order than they are shown in.
    stored(db, silent, note="no price")
    stored(
        db,
        wagen,
        status="fired",
        note="fired first",
        last_fired_at=datetime(2026, 3, 3, 10, 0, tzinfo=UTC),
    )
    day_move(db, rising, note="G2")
    stored(db, wagen, status="paused", threshold=D("70"), direction="falls_to", note="paused")
    day_move(db, falling, note="G3")
    stored(
        db,
        wagen,
        status="fired",
        note="fired last",
        last_fired_at=datetime(2026, 3, 4, 9, 0, tzinfo=UTC),
    )
    stored(db, wagen, note="G1")
    stored(db, wagen, threshold=D("70"), direction="falls_to", note="reached")
    page = (await client.get("/alerts")).text
    assert notes(page) == [
        "reached",
        "G1",
        "G3",
        "G2",
        "no price",
        "paused",
        "fired last",
        "fired first",
    ]
    said = words(page)
    assert "Target reached" in said and "No price just now" in said
    assert "moved 4.5% of 5% today" in said and "moved 1.8% of 5% today" in said


async def test_a_row_says_everything_the_design_lists(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    bought(db, wagen, "20", "50")
    alert_id = stored(
        db,
        wagen,
        note="Sell half",
        after_fire="keep",
        last_fired_at=datetime(2026, 3, 2, 14, 40, tzinfo=UTC),
    )
    page = (await client.get("/alerts")).text
    row = row_of(page, alert_id)
    assert f'<a href="/stocks/{wagen.id}">Made-up Wagen</a>' in page
    # G1: 76 - 69.36 = 6.64, and 6.64 / 69.36 = 9.57%.
    for said in (
        "Made-up Wagen VOWX.DE",
        "Sell €76.00",
        "€69.36",
        "€6.64",
        "9.57%",
        "3 Mar 2026",
        "2 Mar 2026, 14:40 UTC",
        "Sell half",
        "Pause",
        "Edit",
        "Delete",
    ):
        assert said in row, said
    for column in ("Stock", "Alert", "Price now", "Gap", "Created", "Last fired", "Note"):
        assert f">{column}</th>" in page, column


async def test_a_price_says_when_it_is_from(
    client: AsyncClient,
    db: sessionmaker[Session],
    fake_provider: FakeProvider,
    wagen: Instrument,
) -> None:
    fake_provider.set_quote(
        "VOWX.DE", D("69.36"), "EUR", as_of=datetime(2026, 3, 4, 14, 5, tzinfo=UTC)
    )
    alert_id = stored(db, wagen)
    # Until a time zone is set the time is in UTC, and says so.
    row = row_of((await client.get("/alerts")).text, alert_id)
    assert "€69.36 Price from 4 Mar 2026, 14:05 UTC" in row
    with db.begin() as session:
        user_settings.set_time_zone(session, "Europe/Berlin")
    row = row_of((await client.get("/alerts")).text, alert_id)
    assert "€69.36 Price from 4 Mar 2026, 15:05 CET" in row


async def test_a_days_move_and_a_followed_cost_have_rows_too(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
    wagen: Instrument,
) -> None:
    fake_provider.set_quote("ZZZC", D("101.80"), "EUR", prev_close=D("100.00"))
    moves = day_move(db, add_stock("ZZZC", "Made-up C"))
    # G16: 40 shares that cost 60 each, and 20% above that.
    bought(db, wagen, "20", "50")
    bought(db, wagen, "20", "70")
    follows = stored(db, wagen, kind="pct_cost", follow_pct=D("20"), threshold=D("72"))
    page = (await client.get("/alerts")).text
    assert "Moves 5% in a day" in row_of(page, moves)
    assert "moved 1.8% of 5% today" in row_of(page, moves)
    row = row_of(page, follows)
    assert "Sell €72.00, 20% above your cost" in row
    # 72 - 69.36 = 2.64, and 2.64 / 69.36 = 3.81%.
    assert "€2.64" in row and "3.81%" in row


async def test_a_followed_cost_with_no_cost_says_so_and_names_no_price(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    alert_id = stored(
        db, wagen, kind="pct_cost", follow_pct=D("20"), threshold=D("60"), target_known=False
    )
    row = row_of((await client.get("/alerts")).text, alert_id)
    assert "Watch 20% above your cost" in row and "€60.00" not in row
    assert "No cost to follow just now" in row and "Target reached" not in row


async def test_a_days_move_on_a_splits_day_is_not_reached_on_the_split_alone(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    """G11: the source's previous close is from before a 3-for-1 that begins today."""
    fake_provider.set_quote("ZZZS", D("104"), "USD", prev_close=D("300"))
    stock = add_stock("ZZZS", "Made-up Split", currency="USD", mic="XNYS")
    with db.begin() as session:
        session.add(
            CorporateAction(
                instrument_id=stock.id,
                type="split",
                ex_date=date(2026, 3, 4),
                ratio_from=1,
                ratio_to=3,
                source="fake",
                status="applied",
                detected_at=WEDNESDAY,
            )
        )
    alert_id = day_move(db, stock)
    row = row_of((await client.get("/alerts")).text, alert_id)
    assert "moved 4% of 5% today" in row and "65" not in row


async def test_a_days_move_from_another_days_price_names_that_day(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    fake_provider.set_quote(
        "ZZZC",
        D("101.80"),
        "EUR",
        as_of=datetime(2026, 3, 3, 16, 30, tzinfo=UTC),
        prev_close=D("100.00"),
    )
    alert_id = day_move(db, add_stock("ZZZC", "Made-up C", mic="XETR"))
    row = row_of((await client.get("/alerts")).text, alert_id)
    assert "moved 1.8% of 5% on 3 Mar 2026" in row and "today" not in row


async def test_a_share_in_pence_has_its_target_and_its_gap_in_pence(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    """G20: £0.80 beside 74.2p is 5.8p away, 7.82% of the price."""
    fake_provider.set_quote("PNNY.L", D("74.2"), "GBp")
    penny = add_stock("PNNY.L", "Made-up Penny", currency="GBP", scale=100)
    alert_id = stored(db, penny, threshold=D("0.80"))
    row = row_of((await client.get("/alerts")).text, alert_id)
    assert "Watch 80p" in row and "74.2p" in row and "5.8p" in row and "7.82%" in row


async def test_a_target_a_split_made_is_not_rounded_to_cents(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
) -> None:
    """G29: US$40 after a 3-for-1 is 13.333333, and reads US$13.3333."""
    fake_provider.set_quote("ZZZU", D("12.50"), "USD")
    stock = add_stock("ZZZU", "Made-up Inc", currency="USD")
    alert_id = stored(db, stock, threshold=D("13.333333"), original_threshold=D("40"))
    row = row_of((await client.get("/alerts")).text, alert_id)
    assert "Watch US$13.3333" in row and "US$13.33 " not in row


async def test_an_alert_that_waits_says_what_for(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    waiting = stored(
        db,
        wagen,
        threshold=D("60"),
        after_fire="keep",
        armed=False,
        last_fired_at=datetime(2026, 3, 4, 14, 40, tzinfo=UTC),
    )
    paused = stored(db, wagen, status="paused")
    page = (await client.get("/alerts")).text
    assert "waits for the price to go back past €58.80" in row_of(page, waiting)
    assert "Paused" in row_of(page, paused)


# --- what is done to one -------------------------------------------------------------------


async def test_pausing_resuming_and_switching_back_on(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    alert_id = stored(db, wagen)
    r = await client.post(f"/alerts/{alert_id}/pause", headers=HTMX)
    # The row alone, with the price it is measured from, for the place of the old one.
    assert r.status_code == 200 and r.text.lstrip().startswith(f'<tr id="alert-row-{alert_id}"')
    assert "Paused" in r.text and "€6.64" in r.text and "Resume" in r.text
    assert [a.status for a in stored_alerts(db)] == ["paused"]

    r = await client.post(f"/alerts/{alert_id}/resume", headers=HTMX)
    assert "Pause" in r.text and "Paused" not in r.text
    assert [a.status for a in stored_alerts(db)] == ["active"]

    with db.begin() as session:
        fired = session.get_one(Alert, alert_id)
        fired.status, fired.armed = "fired", False
        fired.last_fired_at = WEDNESDAY
    page = (await client.get("/alerts")).text
    assert "Switch back on" in row_of(page, alert_id)
    r = await client.post(f"/alerts/{alert_id}/switch_on", headers=HTMX)
    assert r.status_code == 200 and "Pause" in r.text
    assert [(a.status, a.armed) for a in stored_alerts(db)] == [("active", True)]
    # The old word for it is no address any more.
    assert (await client.post(f"/alerts/{alert_id}/rearm")).status_code == 422


async def test_deleting_deletes_and_the_log_stays(
    client: AsyncClient,
    db: sessionmaker[Session],
    wagen: Instrument,
    add_entry: Callable[..., int],
) -> None:
    alert_id = stored(db, wagen)
    entry = add_entry(alert_id)
    page = (await client.get("/alerts")).text
    # The row and the place a form opens under it go together.
    assert f'<tbody id="alert-{alert_id}">' in page
    assert (
        f'hx-delete="/alerts/{alert_id}" hx-include="#alert-add-stock" hx-target="closest tbody"'
        in page
    )
    other = stored(db, wagen)
    r = await client.delete(f"/alerts/{other}", headers=HTMX)
    # Another alert is left: nothing takes the row's place.
    assert r.status_code == 200 and "HX-Retarget" not in r.headers
    assert main_of(r.text) == ""
    r = await client.delete(f"/alerts/{alert_id}", headers=HTMX)
    # The last one: the list is answered, which says there is none, in place of
    # a table with a heading, no rows and a button that deletes what is ticked.
    assert r.status_code == 200
    assert (r.headers["HX-Retarget"], r.headers["HX-Reswap"]) == ("#alerts-list", "outerHTML")
    assert 'id="alerts-list"' in r.text and "No alerts yet." in r.text
    assert "<table" not in r.text and "Delete the selected alerts" not in r.text
    assert stored_alerts(db) == []
    with db() as session:
        kept = session.get_one(NotificationLog, entry)
        assert kept.alert_id is None and kept.title == "Volkswagen AG reached €76.40"


async def test_deleting_the_last_alert_answers_without_the_add_form(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    # On the stock's own page: the list and the track, and nothing of what adds an alert.
    alert_id = stored(db, wagen)
    page = unescape((await client.get(f"/stocks/{wagen.id}")).text)
    assert f'hx-delete="/alerts/{alert_id}?where=stock" hx-target="#stock-alert-{alert_id}"' in page
    section = page[page.index('<section id="stock-alerts"') :]
    section = section[: section.index("</section>")]
    # The place the form opens in comes after the list, inside the section and outside the list.
    held = section[section.index('<div id="stock-alerts-list"') :]
    assert "<svg" in held and held.index("</ul>") < held.index("Add an alert")
    assert section.count('<div id="stock-alerts-list"') == 1
    r = await client.delete(f"/alerts/{alert_id}?where=stock", headers=HTMX)
    assert r.status_code == 200 and r.headers["HX-Trigger"] == "alerts-changed"
    assert (r.headers["HX-Retarget"], r.headers["HX-Reswap"]) == (
        "#stock-alerts-list",
        "outerHTML",
    )
    assert r.text.lstrip().startswith('<div id="stock-alerts-list"')
    assert "There are no alerts on this." in r.text and "<svg" not in r.text
    assert 'class="alert-form"' not in r.text and 'id="stock-alerts"' not in r.text
    assert "Add an alert" not in r.text and "<form" not in r.text
    assert stored_alerts(db) == []

    # On the Alerts page: the list, which says there is none, and nothing of what adds one.
    alert_id = stored(db, wagen)
    page = (await client.get("/alerts")).text
    assert page.index('<div class="adder">') < page.index('<div id="alerts-list"')
    r = await client.delete(f"/alerts/{alert_id}", headers=HTMX)
    assert r.status_code == 200
    assert (r.headers["HX-Retarget"], r.headers["HX-Reswap"]) == ("#alerts-list", "outerHTML")
    assert r.text.lstrip().startswith('<div id="alerts-list"') and "No alerts yet." in r.text
    assert 'class="alert-form"' not in r.text and 'id="alerts-panel"' not in r.text
    assert "Add an alert" not in main_of(r.text) and "<select" not in main_of(r.text)
    assert stored_alerts(db) == []


async def test_deleting_several_at_once(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    first, second, third = (stored(db, wagen, note=note) for note in ("a", "b", "c"))
    page = (await client.get("/alerts")).text
    assert f'name="alert" value="{first}" form="alerts-bulk"' in page
    assert "Delete the selected alerts" in page
    r = await client.post("/alerts/delete", data={"alert": [str(first), str(third)]}, headers=HTMX)
    # The button's form for its own place, and each row that went taken out of its own:
    # no row that is left is sent, so a form open under one stays open.
    assert r.status_code == 200 and "HX-Retarget" not in r.headers
    assert main_of(r.text).startswith('<form id="alerts-bulk"')
    assert said_of(r.text) == "2 alerts were deleted."
    assert taken_out(r.text) == [first, third]
    assert "<tr" not in r.text and "<tbody" not in r.text
    assert 'class="alert-form"' not in r.text and 'id="alerts-panel"' not in r.text
    assert [a.id for a in stored_alerts(db)] == [second]
    # The last one, with one that is no alert: the list, which says there is none.
    r = await client.post("/alerts/delete", data={"alert": [str(second), "999"]}, headers=HTMX)
    assert (r.headers["HX-Retarget"], r.headers["HX-Reswap"]) == ("#alerts-list", "outerHTML")
    assert main_of(r.text).startswith('<div id="alerts-list"') and "No alerts yet." in r.text
    assert said_of(r.text) == "1 alert was deleted."
    assert 'class="alert-form"' not in r.text and 'id="alerts-panel"' not in r.text
    assert stored_alerts(db) == []
    # Without scripts the browser goes back to the page.
    gone = stored(db, wagen)
    r = await client.post("/alerts/delete", data={"alert": str(gone)})
    assert r.status_code == 303 and r.headers["location"] == "/alerts"
    assert stored_alerts(db) == []


async def test_deleting_what_is_gone_already_takes_its_row_out(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    kept = stored(db, wagen)
    r = await client.post("/alerts/delete", data={"alert": ["999"]}, headers=HTMX)
    assert r.status_code == 200 and "HX-Retarget" not in r.headers
    assert said_of(r.text) == "Those alerts were deleted already."
    assert taken_out(r.text) == [999] and [a.id for a in stored_alerts(db)] == [kept]


async def test_deleting_none_is_refused(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    stored(db, wagen)
    r = await client.post("/alerts/delete", headers=HTMX)
    # The sentence beside the button, and nothing else of the page: no row is lost.
    assert r.status_code == 422 and "Select at least one alert." in unescape(r.text)
    assert r.text.lstrip().startswith('<form id="alerts-bulk"') and "<tr" not in r.text
    r = await client.post("/alerts/delete", data={"alert": "not a number"})
    assert r.status_code == 422 and "Select at least one alert." in unescape(r.text)
    assert "<html" in r.text and "Made-up Wagen" in r.text
    assert len(stored_alerts(db)) == 1


# --- asking again --------------------------------------------------------------------------


async def test_the_page_asks_again_while_a_price_can_move(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    alert_id = stored(db, wagen)
    page = (await client.get("/alerts")).text
    assert 'hx-get="/alerts/rows" hx-trigger="every 120s" hx-swap="none"' in page
    r = await client.get("/alerts/rows", headers=HTMX)
    assert r.status_code == 200
    assert f'<template><tr id="alert-row-{alert_id}" hx-swap-oob="true"' in r.text
    assert "€6.64" in r.text


async def test_the_page_stops_asking_when_nothing_can_move(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    fake_provider: FakeProvider,
    wagen: Instrument,
) -> None:
    alert_id = stored(db, wagen)
    # A coin trades at every hour, but an alert that is paused waits for nothing.
    fake_provider.set_quote("ZZZ-COIN", D("10"), "EUR")
    stored(db, add_stock("ZZZ-COIN", "Made-up Coin", kind="crypto"), status="paused")
    with time_machine.travel(SATURDAY, tick=False):
        page = (await client.get("/alerts")).text
        assert "hx-trigger" not in page.split('id="alerts-panel"')[1].split(">")[0]
        r = await client.get("/alerts/rows", headers=HTMX)
    # Its figures are still put in their places, a last time.
    assert r.status_code == 286 and f'<tr id="alert-row-{alert_id}"' in r.text


async def test_a_refresh_leaves_an_open_form_alone(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    alert_id = stored(db, wagen)
    page = unescape((await client.get("/alerts")).text)
    # The form opens in a row under the alert's own.
    address = f"/alerts/form?alert_id={alert_id}&where=alerts"
    assert f'href="{address}" hx-get="{address}" hx-target="#alert-{alert_id} .alert-form"' in page
    assert '<tr class="under">' in page and '<div class="alert-form"></div>' in page
    r = await client.get("/alerts/rows", headers=HTMX)
    # Each row of figures by its id, and nothing of what is under one or around them.
    assert r.text.count("<tr") == 1 and 'class="alert-form"' not in r.text
    assert 'class="under"' not in r.text and 'id="alerts-panel"' not in r.text
    assert "<select" not in r.text
    # What is ticked for deleting is kept when its row is sent again.
    assert f'id="alert-pick-{alert_id}" hx-preserve="true"' in r.text


# --- adding one ----------------------------------------------------------------------------


async def test_adding_from_this_page_offers_what_is_followed(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    wagen: Instrument,
) -> None:
    held = add_stock("ZZZH", "Made-up Held")
    bought(db, held, "1", "10")
    stranger = add_stock("ZZZN", "Made-up Nobody")
    stored(db, wagen)
    page = unescape((await client.get("/alerts")).text)
    assert '<form class="pick" method="get" action="/alerts/form" hx-get="/alerts/form"' in page
    assert '<input type="hidden" name="where" value="alerts">' in page
    # By name, each with what it trades as.
    assert re.findall(r'<option value="(\d+)">([^<]*)</option>', page) == [
        (str(held.id), "Made-up Held (ZZZH)"),
        (str(wagen.id), "Made-up Wagen (VOWX.DE)"),
    ]
    assert f'value="{stranger.id}"' not in page
    assert ">Add an alert</button>" in page
    assert '<a class="act" href="/search">Find another stock first</a>' in page
    # What the button asks for is the form of that stock, to be saved back to this page.
    r = await client.get(f"/alerts/form?instrument_id={held.id}&where=alerts", headers=HTMX)
    assert r.status_code == 200 and "Add an alert on Made-up Held" in r.text
    assert '<input type="hidden" name="where" value="alerts">' in r.text


async def test_with_nothing_followed_the_page_sends_to_the_search(client: AsyncClient) -> None:
    page = unescape((await client.get("/alerts")).text)
    assert "No alerts yet." in page and "<select" not in page
    assert '<a class="act" href="/search">Find a stock to add an alert on</a>' in page
    assert '<a class="act" href="/notifications/log">Notification log</a>' in page


# --- only what must change is answered (T9-M1) -----------------------------------------------


async def test_the_page_has_a_place_for_each_part_that_is_answered(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    alert_id = stored(db, wagen)
    page = (await client.get("/alerts")).text
    # Nothing was done yet: the place of the sentence is there, and empty.
    assert '<p id="alerts-said" class="said" role="status"></p>' in page
    # The choice of a stock has its own place, and the form opens outside it.
    picker = page[page.index('<div id="alerts-picker">') :]
    assert picker.index("</select>") < picker.index('<div class="alert-form"></div>')
    assert picker.index('<div class="alert-form"></div>') < picker.index('<div id="alerts-list"')
    # A delete says which stock is chosen, so that the choice is kept.
    assert f'hx-delete="/alerts/{alert_id}" hx-include="#alert-add-stock"' in page
    assert 'action="/alerts/delete" hx-post="/alerts/delete" hx-include="#alert-add-stock"' in page


async def test_a_delete_clears_what_was_said_and_reads_the_stocks_again(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    wagen: Instrument,
) -> None:
    held = add_stock("ZZZH", "Made-up Held")
    bought(db, held, "1", "10")
    other = add_stock("ZZZO", "Made-up Other")
    stored(db, held)
    on_wagen, on_other = stored(db, wagen), stored(db, other)
    # Wagen was followed through its alert alone: it is no longer offered. The stock
    # that was chosen is still the one chosen.
    r = await client.delete(f"/alerts/{on_wagen}?instrument_id={other.id}", headers=HTMX)
    assert r.status_code == 200 and "HX-Retarget" not in r.headers
    assert main_of(r.text) == "" and said_of(r.text) == ""
    picker = picker_of(r.text)
    assert re.findall(r'<option value="(\d+)"( selected)?>', picker) == [
        (str(held.id), ""),
        (str(other.id), " selected"),
    ]
    assert "<tr" not in r.text and 'class="alert-form"' not in r.text
    # The chosen stock is the one that goes: the first is chosen, as on a page read anew.
    r = await client.delete(f"/alerts/{on_other}?instrument_id={other.id}", headers=HTMX)
    assert re.findall(r'<option value="(\d+)"( selected)?>', picker_of(r.text)) == [
        (str(held.id), "")
    ]
    # Several at once: the same, and what is chosen comes with the form.
    more = stored(db, wagen)
    r = await client.post(
        "/alerts/delete", data={"alert": str(more), "instrument_id": str(held.id)}, headers=HTMX
    )
    assert re.findall(r'<option value="(\d+)"( selected)?>', picker_of(r.text)) == [
        (str(held.id), " selected")
    ]


async def test_deleting_the_last_alert_of_the_last_stock_sends_to_the_search(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    alert_id = stored(db, wagen)
    r = await client.delete(f"/alerts/{alert_id}?instrument_id={wagen.id}", headers=HTMX)
    assert r.headers["HX-Retarget"] == "#alerts-list" and said_of(r.text) == ""
    picker = picker_of(r.text)
    assert "<select" not in picker and "Find a stock to add an alert on" in picker
    # The place a form may be open in is not in it.
    assert 'class="alert-form"' not in r.text


async def test_an_edit_saved_on_the_alerts_page_answers_its_row_alone(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    alert_id, other = stored(db, wagen), stored(db, wagen, note="other")
    edit = {"where": "alerts", "direction": "rises_to", "price": "80", "note": "changed"}
    r = await client.post(f"/alerts/{alert_id}", data=edit, headers=HTMX)
    # The form's own place, empty again; the row of figures to its place, by its id.
    assert r.status_code == 200 and "HX-Retarget" not in r.headers
    assert main_of(r.text) == '<div class="alert-form"></div>'
    assert f'<template><tr id="alert-row-{alert_id}" hx-swap-oob="true">' in r.text
    assert r.text.count("<tr") == 1 and notes(r.text) == ["changed"] and "€80.00" in r.text
    assert said_of(r.text) == ""
    assert 'id="alerts-panel"' not in r.text and 'id="alerts-list"' not in r.text
    assert "<select" not in r.text and f"alert-row-{other}" not in r.text
    assert [a.threshold for a in stored_alerts(db)] == [D("80"), D("76")]
    # Without scripts the browser goes back to the page.
    r = await client.post(f"/alerts/{alert_id}", data=edit | {"price": "81"})
    assert r.status_code == 303 and r.headers["location"] == "/alerts"


async def test_a_status_changed_on_a_stocks_page_answers_its_row_and_the_track(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    alert_id, other = stored(db, wagen), stored(db, wagen, threshold=D("90"))
    page = unescape((await client.get(f"/stocks/{wagen.id}")).text)
    pause = f"/alerts/{alert_id}/pause"
    assert (
        f'action="{pause}" hx-post="{pause}" hx-target="#stock-alert-row-{alert_id}" '
        'hx-swap="outerHTML"' in page
    )
    # The row stands before the place its form opens in, not around it.
    row = page[page.index(f'<li id="stock-alert-{alert_id}">') :]
    row = row[: row.index("</li>")]
    assert row.index(f'<div id="stock-alert-row-{alert_id}"') < row.index("Delete")
    assert row.index("Delete") < row.index('<div class="alert-form"></div>')
    assert page.count('<div id="stock-alerts-track">') == 1

    async def change(action: str) -> str:
        r = await client.post(f"/alerts/{alert_id}/{action}", data={"where": "stock"}, headers=HTMX)
        assert r.status_code == 200 and "HX-Retarget" not in r.headers
        assert r.headers["HX-Trigger"] == "alerts-changed"
        assert r.text.lstrip().startswith(
            f'<div id="stock-alert-row-{alert_id}" class="target-row">'
        )
        assert r.text.count('<div id="stock-alerts-track" hx-swap-oob="true">') == 1
        assert r.text.count("hx-swap-oob") == 1 and "<svg" in r.text
        # Nothing of another row, of the list around them or of what adds an alert.
        assert f"stock-alert-row-{other}" not in r.text and "<li id" not in r.text
        assert 'class="alert-form"' not in r.text and 'id="stock-alerts-list"' not in r.text
        assert "<section" not in r.text and "Add an alert" not in r.text
        return words(main_of(r.text))

    assert "Paused Resume" in await change("pause")
    assert "Active Pause" in await change("resume")
    with db.begin() as session:
        fired = session.get_one(Alert, alert_id)
        fired.status, fired.armed, fired.last_fired_at = "fired", False, WEDNESDAY
    assert "Active Pause" in await change("switch_on")
    assert [(a.status, a.armed) for a in stored_alerts(db)] == [("active", True)] * 2
    # Without scripts the browser goes back to the stock's page, at its alerts.
    r = await client.post(pause, data={"where": "stock"})
    assert r.status_code == 303 and r.headers["location"] == f"/stocks/{wagen.id}#stock-alerts"


async def test_a_delete_on_a_stocks_page_takes_its_row_out_and_answers_the_track(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    alert_id, other = stored(db, wagen), stored(db, wagen, threshold=D("90"))
    # The page it is deleted on: the track is measured from the price it showed.
    await client.get(f"/stocks/{wagen.id}")
    r = await client.delete(f"/alerts/{alert_id}?where=stock", headers=HTMX)
    # Nothing takes the row's place; the track is drawn again, without its target.
    assert r.status_code == 200 and "HX-Retarget" not in r.headers
    assert r.headers["HX-Trigger"] == "alerts-changed"
    assert main_of(r.text) == "" and r.text.count("hx-swap-oob") == 1
    assert r.text.lstrip().startswith('<div id="stock-alerts-track" hx-swap-oob="true">')
    assert "€90.00" in r.text and "€76.00" not in r.text
    assert "<li id" not in r.text and 'class="alert-form"' not in r.text
    assert [a.id for a in stored_alerts(db)] == [other]
    # Without scripts a delete is answered with nothing, as it was.
    r = await client.delete(f"/alerts/{other}?where=stock")
    assert r.status_code == 200 and r.text == ""


async def test_an_edit_saved_on_a_stocks_page_answers_its_row_and_the_track(
    client: AsyncClient, db: sessionmaker[Session], wagen: Instrument
) -> None:
    alert_id, other = stored(db, wagen), stored(db, wagen, threshold=D("90"))
    edit = {"where": "stock", "direction": "rises_to", "price": "80"}
    r = await client.post(f"/alerts/{alert_id}", data=edit, headers=HTMX)
    assert r.status_code == 200 and "HX-Retarget" not in r.headers
    assert r.headers["HX-Trigger"] == "alerts-changed"
    # The form's own place, empty again; the row and the track each to its place.
    assert main_of(r.text) == '<div class="alert-form"></div>'
    assert r.text.count('class="alert-form"') == 1
    assert f'<div id="stock-alert-row-{alert_id}" class="target-row" hx-swap-oob="true">' in r.text
    assert '<div id="stock-alerts-track" hx-swap-oob="true">' in r.text
    assert r.text.count("hx-swap-oob") == 2 and "when it rises to €80.00" in words(r.text)
    assert f"stock-alert-row-{other}" not in r.text and "<li id" not in r.text
    assert "<section" not in r.text and 'id="stock-alerts-list"' not in r.text
    r = await client.post(f"/alerts/{alert_id}", data=edit | {"price": "81"})
    assert r.status_code == 303 and r.headers["location"] == f"/stocks/{wagen.id}#stock-alerts"
