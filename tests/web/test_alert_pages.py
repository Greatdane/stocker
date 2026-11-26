from collections.abc import Callable
from decimal import Decimal
from html import unescape

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Alert

HTMX = {"HX-Request": "true"}


def stored_alerts(db: sessionmaker[Session]) -> list[Alert]:
    with db() as session:
        return list(session.scalars(select(Alert).order_by(Alert.id)))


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
    assert "rises to €5.00" not in page and "falls to" not in page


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
    assert "<html" not in r.text
    assert f"/alerts/{alert_id}/pause" in r.text
    assert [a.status for a in stored_alerts(db)] == ["active"]


async def test_rearm_a_fired_alert(
    client: AsyncClient, add_alert: Callable[..., int], db: sessionmaker[Session]
) -> None:
    alert_id = add_alert(status="fired")
    page = (await client.get("/alerts")).text
    assert "Fired" in page and f"/alerts/{alert_id}/rearm" in page

    r = await client.post(f"/alerts/{alert_id}/rearm")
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
    await client.post(f"/alerts/{fired}/rearm")
    await client.post(f"/alerts/{waiting}/resume")
    assert [(a.status, a.armed) for a in stored_alerts(db)] == [
        ("active", True),
        ("active", False),
    ]
    assert (await client.post("/alerts/999/pause")).status_code == 404


@pytest.mark.parametrize(
    ("status", "action"),
    [("fired", "pause"), ("fired", "resume"), ("paused", "rearm"), ("active", "rearm")],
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

    assert (await client.delete(f"/alerts/{alert_id}")).status_code == 200
    assert stored_alerts(db) == []


async def test_fired_time_names_its_zone(
    client: AsyncClient, add_alert: Callable[..., int]
) -> None:
    add_alert(status="fired")
    page = unescape((await client.get("/alerts")).text)
    assert "Fired 2 Jan 2026, 15:00 UTC" in page
