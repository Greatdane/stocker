from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Alert, InstrumentSymbol, NotificationLog
from stocker.services.alert_dispatch import record_fire
from stocker.services.alert_eval import Fire

NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
HTMX = {"HX-Request": "true"}


async def test_every_page_asks_for_the_bell(client: AsyncClient) -> None:
    for path in ("/alerts", "/settings/notifications"):
        page = (await client.get(path)).text
        assert 'hx-get="/notifications/bell"' in page
        assert 'hx-trigger="load, every 60s"' in page


async def test_bell_counts_unread_and_read_clears_it(
    client: AsyncClient,
    app: FastAPI,
    add_alert: Callable[..., int],
    db: sessionmaker[Session],
) -> None:
    alert_id = add_alert(threshold="76")
    assert 'data-unread="0"' in (await client.get("/notifications/bell")).text

    fire = Fire(
        alert_id=alert_id,
        direction="rises_to",
        threshold=Decimal("76"),
        price=Decimal("76.40"),
        cause="target_reached",
        source="fake",
        as_of=NOW,
    )
    with db() as session:
        record_fire(session, fire, NOW, "en_GB", source_name="Fake")

    bell = (await client.get("/notifications/bell")).text
    assert "<html" not in bell
    assert 'data-unread="1"' in bell
    assert "Volkswagen AG reached €76.40" in bell
    # Both the time the price was quoted at and the time of the entry name their zone.
    assert "Price from Fake at 2 Jan 2026, 15:00 UTC." in bell
    assert '<div class="bell-when">2 Jan 2026, 15:00 UTC</div>' in bell

    r = await client.post("/notifications/read", headers=HTMX)
    assert r.status_code == 200
    assert 'data-unread="0"' in r.text
    bell = (await client.get("/notifications/bell")).text
    assert 'data-unread="0"' in bell
    # Read entries stay in the list.
    assert "Volkswagen AG reached €76.40" in bell
    with db() as session:
        assert session.get_one(Alert, alert_id).status == "fired"


async def test_read_without_htmx_goes_back_to_a_page(
    client: AsyncClient, add_entry: Callable[..., int], db: sessionmaker[Session]
) -> None:
    entry_id = add_entry()
    r = await client.post("/notifications/read")
    assert r.status_code == 303
    with db() as session:
        assert session.get_one(NotificationLog, entry_id).read_at is not None


async def test_bell_shows_only_in_app_entries(
    client: AsyncClient, add_entry: Callable[..., int]
) -> None:
    add_entry(title="In the app")
    add_entry(channel="Phone", title="Sent to the phone")
    bell = (await client.get("/notifications/bell")).text
    assert 'data-unread="1"' in bell
    assert "In the app" in bell and "Sent to the phone" not in bell


async def test_bell_lists_the_twenty_newest(
    client: AsyncClient, add_entry: Callable[..., int]
) -> None:
    for n in range(25):
        add_entry(sent_at=NOW + timedelta(minutes=n), title=f"Entry number {n:02d}.")
    bell = (await client.get("/notifications/bell")).text
    assert 'data-unread="25"' in bell
    assert "Entry number 24." in bell and "Entry number 05." in bell
    assert "Entry number 04." not in bell
    assert bell.index("Entry number 24.") < bell.index("Entry number 05.")


async def test_bell_escapes_what_it_shows(
    client: AsyncClient, add_entry: Callable[..., int]
) -> None:
    add_entry(title="<b>Bold</b> plc reached €1.00", body="A note\n<script>x</script>")
    bell = (await client.get("/notifications/bell")).text
    assert "<script>" not in bell and "<b>Bold</b>" not in bell
    assert "&lt;script&gt;" in bell


async def test_notifications_api(
    client: AsyncClient, add_alert: Callable[..., int], add_entry: Callable[..., int]
) -> None:
    alert_id = add_alert()
    first = add_entry(alert_id, sent_at=NOW)
    second = add_entry(alert_id, sent_at=NOW + timedelta(hours=1), price="77.1")
    add_entry(alert_id, channel="Phone")

    r = await client.get("/api/v1/notifications")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/json"
    entries = r.json()
    assert [e["id"] for e in entries] == [second, first]
    assert entries[1] == {
        "id": first,
        "sent_at": "2026-01-02T15:00:00+00:00",
        "cause": "target_reached",
        "title": "Volkswagen AG reached €76.40",
        "body": "VOW3.DE rose to €76.40.",
        "price": "76.40",
        "currency": "EUR",
        "symbol": "VOW3.DE",
        "read": False,
    }

    r = await client.get("/api/v1/notifications", params={"since": "2026-01-02T15:00:00+00:00"})
    assert [e["id"] for e in r.json()] == [second]
    r = await client.get("/api/v1/notifications", params={"since": "2026-01-02T17:30:00+01:00"})
    assert r.json() == []

    await client.post("/notifications/read")
    assert [e["read"] for e in (await client.get("/api/v1/notifications")).json()] == [True, True]


async def test_api_entry_of_a_deleted_alert_has_no_currency_or_symbol(
    client: AsyncClient, add_alert: Callable[..., int], add_entry: Callable[..., int]
) -> None:
    alert_id = add_alert()
    add_entry(alert_id)
    assert (await client.delete(f"/alerts/{alert_id}")).status_code == 200

    (entry,) = (await client.get("/api/v1/notifications")).json()
    assert entry["currency"] is None and entry["symbol"] is None
    assert entry["price"] == "76.40"


async def test_a_notification_without_a_price_is_listed_by_the_api_and_the_bell(
    client: AsyncClient, add_entry: Callable[..., int], db: sessionmaker[Session]
) -> None:
    # One that is not about a price: it belongs to no alert and carries no price.
    entry_id = add_entry(
        cause="split_applied",
        title="Made-up plc split 2 for 1",
        body="Your 10 shares are now 20.",
        price=None,
    )
    with db() as session:
        assert session.get_one(NotificationLog, entry_id).price is None

    (entry,) = (await client.get("/api/v1/notifications")).json()
    assert entry == {
        "id": entry_id,
        "sent_at": "2026-01-02T15:00:00+00:00",
        "cause": "split_applied",
        "title": "Made-up plc split 2 for 1",
        "body": "Your 10 shares are now 20.",
        "price": None,
        "currency": None,
        "symbol": None,
        "read": False,
    }

    bell = (await client.get("/notifications/bell")).text
    assert 'data-unread="1"' in bell
    assert '<div class="bell-title">Made-up plc split 2 for 1</div>' in bell
    assert '<div class="bell-body">Your 10 shares are now 20.</div>' in bell
    # It shows what the entry says and when, and no price in place of the one it lacks.
    assert "None" not in bell and "null" not in bell

    # Beside one that has a price, each is listed as it is, and both can be read.
    add_entry(sent_at=NOW + timedelta(minutes=1))
    priced, unpriced = (await client.get("/api/v1/notifications")).json()
    assert (priced["price"], unpriced["price"]) == ("76.40", None)
    r = await client.post("/notifications/read", headers=HTMX)
    assert r.status_code == 200 and 'data-unread="0"' in r.text
    assert "Made-up plc split 2 for 1" in r.text


async def test_api_names_a_stock_by_its_ticker_whoever_prices_it(
    client: AsyncClient,
    add_alert: Callable[..., int],
    add_entry: Callable[..., int],
    db: sessionmaker[Session],
) -> None:
    add_entry(add_alert())
    with db.begin() as session:
        # Known to another provider than the one running, under another symbol.
        session.delete(session.get_one(InstrumentSymbol, (1, "fake")))
        session.add(InstrumentSymbol(instrument_id=1, provider="another", symbol="VOW3.XX"))

    (entry,) = (await client.get("/api/v1/notifications")).json()
    assert (entry["symbol"], entry["currency"]) == ("VOW3.DE", "EUR")


async def test_api_returns_at_most_a_hundred(
    client: AsyncClient, add_entry: Callable[..., int]
) -> None:
    ids = [add_entry(sent_at=NOW + timedelta(minutes=n)) for n in range(105)]
    entries = (await client.get("/api/v1/notifications")).json()
    assert [e["id"] for e in entries] == list(reversed(ids))[:100]


async def test_api_refuses_a_since_that_is_not_a_time(client: AsyncClient) -> None:
    r = await client.get("/api/v1/notifications", params={"since": "yesterday"})
    assert r.status_code == 422
