import re
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import fastapi.routing
import pytest
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy.orm import Session, sessionmaker
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.routing import Route
from test_access_gate import NEVER_MADE, PLAIN, bearer, browser, make_token, sign_in

from stocker.config import Settings
from stocker.db.models import Alert, Instrument, InstrumentSymbol, NotificationLog
from stocker.main import create_app
from stocker.services import user_settings
from stocker.services.alert_dispatch import record_fire
from stocker.services.alert_eval import Fire
from stocker.web import notifications_view, routes_api
from stocker.web.access import ACCESS_KEY, _bearer

NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
# Wednesday 4 March 2026, ten minutes into New York's session (the golden table).
FIRED = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)
HTMX = {"HX-Request": "true"}


async def test_every_page_asks_for_the_bell(client: AsyncClient) -> None:
    for path in ("/alerts", "/settings"):
        page = (await client.get(path)).text
        assert 'hx-get="/notifications/bell"' in page
        # It asks again by itself, and at once when a page says the count has changed.
        assert 'hx-trigger="load, every 60s, bell-refresh from:body"' in page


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
    first = add_entry(alert_id, sent_at=NOW, instrument_id=1)
    second = add_entry(alert_id, sent_at=NOW + timedelta(hours=1), price="77.1", instrument_id=1)
    add_entry(alert_id, channel="Phone", instrument_id=1)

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
        "target": None,
        "currency": "EUR",
        "symbol": "VOW3.DE",
        "instrument_id": 1,
        "alert_id": alert_id,
        "link": "/stocks/1",
        "read": False,
    }

    r = await client.get("/api/v1/notifications", params={"since": "2026-01-02T15:00:00+00:00"})
    assert [e["id"] for e in r.json()] == [second]
    r = await client.get("/api/v1/notifications", params={"since": "2026-01-02T17:30:00+01:00"})
    assert r.json() == []

    await client.post("/notifications/read")
    assert [e["read"] for e in (await client.get("/api/v1/notifications")).json()] == [True, True]


async def test_an_entry_keeps_its_symbol_after_its_alert_is_deleted(
    client: AsyncClient, add_alert: Callable[..., int], add_entry: Callable[..., int]
) -> None:
    # The entry names its stock itself, so it outlives the alert it came from.
    alert_id = add_alert()
    add_entry(alert_id, instrument_id=1, target="76")
    assert (await client.delete(f"/alerts/{alert_id}")).status_code == 200

    (entry,) = (await client.get("/api/v1/notifications")).json()
    assert (entry["symbol"], entry["currency"]) == ("VOW3.DE", "EUR")
    assert (entry["instrument_id"], entry["link"]) == (1, "/stocks/1")
    assert entry["alert_id"] is None
    assert (entry["price"], entry["target"]) == ("76.40", "76")
    assert 'href="/stocks/1"' in (await client.get("/notifications/bell")).text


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
        "target": None,
        "currency": None,
        "symbol": None,
        "instrument_id": None,
        "alert_id": None,
        "link": None,
        "read": False,
    }

    bell = (await client.get("/notifications/bell")).text
    assert 'data-unread="1"' in bell
    assert '<div class="bell-title">Made-up plc split 2 for 1</div>' in bell
    assert '<div class="bell-body">Your 10 shares are now 20.</div>' in bell
    # It shows what the entry says and when, and no price in place of the one it lacks.
    assert "None" not in bell and "null" not in bell
    # It is about no stock that is known, so it leads to none.
    assert "/stocks/" not in bell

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
    add_entry(add_alert(), instrument_id=1)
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


# --- each entry with its stock, and the bell and the address on one reader -----------------


async def test_a_bell_entry_links_to_its_stock(
    client: AsyncClient, add_alert: Callable[..., int], add_entry: Callable[..., int]
) -> None:
    add_entry(add_alert(), instrument_id=1)
    bell = (await client.get("/notifications/bell")).text
    assert (
        '<div class="bell-title"><a href="/stocks/1">Volkswagen AG reached €76.40</a></div>' in bell
    )
    # The panel ends with the way to every notification, each place it went.
    assert '<a class="bell-all" href="/notifications/log">All notifications</a>' in bell
    assert bell.index("Volkswagen AG reached") < bell.index("All notifications")


async def test_the_bell_leads_to_the_log_with_nothing_in_it(client: AsyncClient) -> None:
    bell = (await client.get("/notifications/bell")).text
    assert "Nothing yet." in bell
    assert '<a class="bell-all" href="/notifications/log">All notifications</a>' in bell


async def test_a_splits_notice_links_to_its_stock_too(
    client: AsyncClient, add_stock: Callable[..., Instrument], add_entry: Callable[..., int]
) -> None:
    stock = add_stock("ZZZU", "Made-up Inc", currency="USD")
    add_entry(
        cause="split_applied",
        title="Made-up Inc split 2 for 1",
        body="Your 10 shares are now 20.",
        price=None,
        instrument_id=stock.id,
    )
    bell = (await client.get("/notifications/bell")).text
    assert f'<a href="/stocks/{stock.id}">Made-up Inc split 2 for 1</a>' in bell

    (entry,) = (await client.get("/api/v1/notifications")).json()
    assert (entry["symbol"], entry["currency"]) == ("ZZZU", "USD")
    assert (entry["instrument_id"], entry["link"]) == (stock.id, f"/stocks/{stock.id}")
    assert entry["price"] is None and entry["target"] is None and entry["alert_id"] is None


async def test_marking_all_read_refreshes_the_count_at_once(
    client: AsyncClient, add_entry: Callable[..., int], db: sessionmaker[Session]
) -> None:
    entry_id = add_entry()
    pushed = add_entry(channel="Phone")
    r = await client.post("/notifications/read", headers=HTMX)
    assert r.status_code == 200
    # Every bell on the page is told to ask again, whichever part of it was answered.
    assert r.headers["HX-Trigger"] == "bell-refresh"
    assert 'data-unread="0"' in r.text
    with db() as session:
        assert session.get_one(NotificationLog, entry_id).read_at is not None
        # What was sent elsewhere was never something to read here.
        assert session.get_one(NotificationLog, pushed).read_at is None


async def test_marking_all_read_is_refused_from_another_site(
    app: FastAPI, add_entry: Callable[..., int], db: sessionmaker[Session]
) -> None:
    entry_id = add_entry()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Origin": "https://elsewhere.example"},
    ) as stranger:
        assert (await stranger.post("/notifications/read")).status_code == 403
    with db() as session:
        assert session.get_one(NotificationLog, entry_id).read_at is None


async def test_the_address_and_the_bell_read_the_same_entries(
    client: AsyncClient,
    add_alert: Callable[..., int],
    add_entry: Callable[..., int],
    db: sessionmaker[Session],
) -> None:
    alert_id = add_alert()
    for n in range(4):
        add_entry(alert_id, sent_at=NOW + timedelta(minutes=n % 2), title=f"Entry number {n}.")
    add_entry(alert_id, channel="Phone", title="Sent to the phone")

    with db() as session:
        read = notifications_view.recent(session, limit=20)
        assert notifications_view.unread_count(session) == 4
    # Of two at one moment the one written later comes first.
    assert [entry.title for entry in read] == [
        "Entry number 3.",
        "Entry number 1.",
        "Entry number 2.",
        "Entry number 0.",
    ]
    served = (await client.get("/api/v1/notifications")).json()
    assert [entry["id"] for entry in served] == [entry.id for entry in read]
    bell = (await client.get("/notifications/bell")).text
    places = [bell.index(entry.title) for entry in read]
    assert places == sorted(places)
    assert "Sent to the phone" not in bell


async def test_the_fields_of_an_entry(
    client: AsyncClient,
    add_stock: Callable[..., Instrument],
    add_alert: Callable[..., int],
    add_entry: Callable[..., int],
) -> None:
    add_stock("ZZZU", "Made-up Inc", currency="USD")
    add_entry(
        add_alert(threshold="400"),
        sent_at=FIRED,
        title="Made-up Inc reached US$412.00",
        body="ZZZU rose to US$412.00, past your US$400.00 target.",
        price="412",
        target="400",
        instrument_id=1,
    )
    r = await client.get("/api/v1/notifications")
    assert r.json()[0] == {
        "id": 1,
        "sent_at": "2026-03-04T14:40:00+00:00",
        "cause": "target_reached",
        "title": "Made-up Inc reached US$412.00",
        "body": "ZZZU rose to US$412.00, past your US$400.00 target.",
        "price": "412",
        "target": "400",
        "currency": "USD",
        "symbol": "ZZZU",
        "instrument_id": 1,
        "alert_id": 1,
        "link": "/stocks/1",
        "read": False,
    }


async def test_a_move_in_a_day_has_no_target(
    client: AsyncClient, add_alert: Callable[..., int], add_entry: Callable[..., int]
) -> None:
    # Its threshold is a percentage, and is never given as a price (ruling 95).
    add_entry(add_alert(), cause="moved_in_a_day", instrument_id=1)
    (entry,) = (await client.get("/api/v1/notifications")).json()
    assert entry["target"] is None and entry["price"] == "76.40"


async def test_a_link_is_a_whole_address_when_stocker_knows_its_own(
    app: FastAPI,
    client: AsyncClient,
    add_alert: Callable[..., int],
    add_entry: Callable[..., int],
) -> None:
    add_entry(add_alert(), instrument_id=1)
    app.state.settings = app.state.settings.model_copy(
        update={"public_url": "https://stocks.example.net"}
    )
    (entry,) = (await client.get("/api/v1/notifications")).json()
    assert entry["link"] == "https://stocks.example.net/stocks/1"
    # A page is where it is, so the bell's link stays a path.
    assert 'href="/stocks/1"' in (await client.get("/notifications/bell")).text


async def test_the_address_gives_no_secret_and_nothing_sent_elsewhere(
    client: AsyncClient, add_entry: Callable[..., int], db: sessionmaker[Session]
) -> None:
    add_entry()
    pushed = add_entry(channel="Hook", title="Sent to the hook")
    with db.begin() as session:
        row = session.get_one(NotificationLog, pushed)
        row.payload = {"event": "alert", "secret": "s3cr3t-t0ken"}
        row.error = "DeliveryError: The webhook answered 503."
    r = await client.get("/api/v1/notifications")
    (entry,) = r.json()
    assert set(entry) == {
        "id",
        "sent_at",
        "cause",
        "title",
        "body",
        "price",
        "target",
        "currency",
        "symbol",
        "instrument_id",
        "alert_id",
        "link",
        "read",
    }
    for part in ("s3cr3t", "Hook", "503", "payload"):
        assert part not in r.text
    # The README's table of fields names every one of them.
    readme = (Path(__file__).parent.parent.parent / "README.md").read_text(encoding="utf-8")
    table = readme[readme.index("## Notifications for a script") : readme.index("## Settings")]
    for name in entry:
        assert f"`{name}`" in table, name


async def test_since_leaves_out_what_came_before(
    client: AsyncClient, add_entry: Callable[..., int]
) -> None:
    add_entry(sent_at=NOW)
    later = add_entry(sent_at=NOW + timedelta(hours=1))

    async def since(moment: str) -> list[int]:
        r = await client.get("/api/v1/notifications", params={"since": moment})
        return [entry["id"] for entry in r.json()]

    # Only what is later than the moment itself.
    assert await since("2026-01-02T15:00:00+00:00") == [later]
    assert await since("2026-01-02T16:00:00+00:00") == []
    # Another zone's writing of a moment is that moment.
    assert await since("2026-01-02T16:30:00+01:00") == [later]
    # A time without a zone is UTC.
    assert await since("2026-01-02T15:00:00") == [later]
    assert await since("2026-01-02T16:00:00") == []


async def test_every_route_of_the_api_goes_through_the_access_check(
    app: FastAPI, client: AsyncClient
) -> None:
    """No list to keep: a route under ``/api/v1`` is covered by being one."""

    def refuse() -> None:
        raise HTTPException(status_code=401)

    # A router added with ``include_router`` is one entry of ``app.routes`` in the
    # FastAPI this runs on, and ``iter_route_contexts`` opens it; an older one lists
    # every route in ``app.routes`` itself.
    opened = getattr(fastapi.routing, "iter_route_contexts", None)
    routes = app.routes if opened is None else opened(app.routes)
    served = [
        (method, re.sub(r"\{[^}]+\}", "1", route.path))
        for route in routes
        if route.path and route.path.startswith("/api/v1")
        for method in sorted(route.methods or ())
    ]
    assert ("GET", "/api/v1/notifications") in served

    # With no password set the check lets everyone in.
    assert (await client.get("/api/v1/notifications")).status_code == 200
    app.dependency_overrides[routes_api.api_access] = refuse
    try:
        for method, path in served:
            assert (await client.request(method, path)).status_code == 401, (method, path)
        # And it stands before the address alone, not before the pages.
        assert (await client.get("/notifications/bell")).status_code == 200
    finally:
        del app.dependency_overrides[routes_api.api_access]


# --- the API behind an access token, once a password is set ---------------------------------

API = "/api/v1/notifications"


@pytest.fixture
async def locked_app(settings: Settings) -> AsyncIterator[FastAPI]:
    """The application with a password set, started."""
    app = create_app(settings.model_copy(update={"password": PLAIN}))
    async with app.router.lifespan_context(app):
        yield app


@pytest.fixture
async def locked(locked_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with browser(locked_app) as c:
        yield c


def entered(app: FastAPI, sent_at: datetime, title: str) -> int:
    """Write one notification into ``app``'s own database, as the bell lists them."""
    with app.state.session_factory.begin() as session:
        entry = NotificationLog(
            sent_at=sent_at, cause="split_applied", channel="in_app", title=title, body="",
            delivered=True,
        )  # fmt: skip
        session.add(entry)
        session.flush()
        return entry.id


async def test_a_token_opens_the_notifications_address(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    first = entered(locked_app, NOW, "The first")
    second = entered(locked_app, NOW + timedelta(hours=1), "The second")
    _, token = make_token(locked_app)

    r = await locked.get(API, headers=bearer(token))
    assert r.status_code == 200
    assert [entry["id"] for entry in r.json()] == [second, first]
    # The same entries as a browser that is signed in reads.
    by_session = await locked.get(API, headers=sign_in(locked_app))
    assert by_session.status_code == 200 and by_session.json() == r.json()
    # And ``since`` is read as for anyone.
    r = await locked.get(API, params={"since": NOW.isoformat()}, headers=bearer(token))
    assert [entry["id"] for entry in r.json()] == [second]


@pytest.mark.parametrize(
    "header",
    [
        "",
        "Bearer",
        "Bearer ",
        "Bearer stk_wrong",
        f"Bearer {NEVER_MADE}",
        "Basic c3RrXw==",
        f"bearer  {NEVER_MADE}  ",
        f"Bearer\t{NEVER_MADE}",
        f"Token {NEVER_MADE}",
        NEVER_MADE,
    ],
)
async def test_what_is_no_token_is_refused(
    locked: AsyncClient, locked_app: FastAPI, header: str
) -> None:
    make_token(locked_app)
    r = await locked.get(API, headers={"Authorization": header})
    assert r.status_code == 401
    assert r.headers["WWW-Authenticate"] == "Bearer"
    assert "detail" in r.json()
    # Nothing of what was sent is in the refusal.
    assert NEVER_MADE not in r.text and "stk_" not in r.text and "c3Rr" not in r.text


async def test_a_right_token_is_taken_however_the_scheme_is_written(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    """Ruling 159: ``bearer`` in any case, then one token, the space around it dropped."""
    _, token = make_token(locked_app)
    taken = [
        f"Bearer {token}",
        f"bearer {token}",
        f"BEARER {token}",
        f"bEaReR {token}",
        f"bearer   {token}",
        f"bearer   {token}  ",
        f"Bearer\t{token}",
        f"Bearer \t {token}\t",
    ]
    for header in taken:
        r = await locked.get(API, headers={"Authorization": header})
        assert r.status_code == 200, taken.index(header)
    refused = [
        # Not one token: two, the token and more, the token in pieces.
        f"Bearer {token} {token}",
        f"Bearer {token} x",
        f"Bearer {token[:20]} {token[20:]}",
        f"Bearer {token},",
        # Not the scheme, or the scheme with no space after it.
        f"Bearer{token}",
        f"Bearer:{token}",
        f"Bearers {token}",
        f"Basic {token}",
        token,
        # A break that is none of a header's own: only a space and a tab are.
        f"Bearer\x0b{token}",
        f"Bearer\x0c{token}",
        f"Bearer\xa0{token}",
        f"Bearer {token}\xa0",
        f"Bearer {token}\x0b",
    ]
    for header in refused:
        r = await locked.get(API, headers={"Authorization": header.encode("latin-1")})
        assert r.status_code == 401, refused.index(header)


@pytest.mark.parametrize(
    ("header", "token"),
    [
        ("Bearer abc", "abc"),
        ("bearer abc", "abc"),
        ("BEARER   abc  ", "abc"),
        ("Bearer\tabc", "abc"),
        ("  Bearer abc", "abc"),
        ("Bearer", None),
        ("Bearer ", None),
        ("Bearer \t ", None),
        ("", None),
        ("abc", None),
        ("Bearerabc", None),
        ("Basic abc", None),
        ("Bearer abc def", None),
        ("Bearer abc\tdef", None),
        ("Bearer\x0babc", None),
        ("Bearer\xa0abc", None),
        ("Bearer abc\xa0", None),
        ("Bearer abc\x0c", None),
        ("Bearer\u2003abc", None),
    ],
)
def test_how_the_header_is_read(header: str, token: str | None) -> None:
    def read(*values: str) -> str | None:
        raw = [(b"authorization", value.encode("utf-8")) for value in values]
        scope = {"type": "http", "headers": raw}
        # As the server gives a header: its bytes read one for one.
        assert Headers(scope=scope).getlist("authorization") == [
            value.encode("utf-8").decode("latin-1") for value in values
        ]
        return _bearer(HTTPConnection(scope))

    assert read(header) == token
    # Sent twice, neither is taken.
    assert read(header, header) is None
    assert read() is None


async def test_a_token_in_the_address_is_not_read(locked: AsyncClient, locked_app: FastAPI) -> None:
    _, token = make_token(locked_app)
    for name in ("token", "access_token", "authorization", "Authorization", "bearer"):
        for value in (token, f"Bearer {token}"):
            r = await locked.get(API, params={name: value})
            assert r.status_code == 401, name
            assert token not in r.text
    # Nor from a form, nor from a cookie.
    r = await locked.request("GET", API, data={"token": token})
    assert r.status_code == 401
    r = await locked.get(API, headers={"Cookie": f"token={token}; stocker_session={token}"})
    assert r.status_code == 401


async def test_a_token_opens_nothing_but_the_api(locked: AsyncClient, locked_app: FastAPI) -> None:
    _, token = make_token(locked_app)
    assert (await locked.get(API, headers=bearer(token))).status_code == 200
    r = await locked.get("/holdings", headers=bearer(token))
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Fholdings"
    for path in ("/", "/settings", "/notifications/bell", "/alerts"):
        r = await locked.get(path, headers=bearer(token))
        assert r.status_code == 303 and r.headers["location"].startswith("/login"), path
    r = await locked.post("/notifications/read", headers=bearer(token))
    assert r.status_code == 401


async def test_a_deleted_token_is_refused_at_once(locked: AsyncClient, locked_app: FastAPI) -> None:
    token_id, token = make_token(locked_app)
    _, other = make_token(locked_app, "Another")
    assert (await locked.get(API, headers=bearer(token))).status_code == 200

    signed_in = sign_in(locked_app)
    r = await locked.delete(
        f"/settings/tokens/{token_id}", headers={"HX-Request": "true", **signed_in}
    )
    assert r.status_code == 200
    # The very next request, with no restart and no wait.
    assert (await locked.get(API, headers=bearer(token))).status_code == 401
    assert (await locked.get(API, headers=bearer(other))).status_code == 200


async def test_with_no_password_the_api_answers_without_one(
    client: AsyncClient, app: FastAPI
) -> None:
    assert app.state.password_set is False
    assert (await client.get(API)).status_code == 200
    # A token is not asked for, and one that is wrong or right changes nothing.
    _, token = make_token(app)
    for headers in (bearer(token), bearer(NEVER_MADE), {"Authorization": "Basic c3RrXw=="}):
        assert (await client.get(API, headers=headers)).status_code == 200


def _asked(app: Starlette, **scope: Any) -> Request:
    return Request({"type": "http", "app": app, "headers": [], **scope})


async def test_the_access_check_refuses_a_request_the_gate_never_saw(
    app: FastAPI, locked_app: FastAPI
) -> None:
    """The check does not decide who may pass: it refuses whatever the gate did not."""
    # A password set, and no mark: the gate was not passed.
    for scope in ({}, {ACCESS_KEY: ""}, {ACCESS_KEY: "anything else"}, {ACCESS_KEY: None}):
        with pytest.raises(HTTPException) as refused:
            routes_api.api_access(_asked(locked_app, **scope))
        assert refused.value.status_code == 401
        assert refused.value.headers == {"WWW-Authenticate": "Bearer"}
    # Each of the gate's three marks passes.
    for mark in ("open", "session", "token"):
        routes_api.api_access(_asked(locked_app, **{ACCESS_KEY: mark}))
    # Before stocker has started, nothing is known and nobody passes.
    with pytest.raises(HTTPException):
        routes_api.api_access(_asked(Starlette()))
    # With no password set, everyone passes, marked or not.
    routes_api.api_access(_asked(app))


async def test_the_api_reached_around_the_gate_is_refused_by_the_check(
    locked_app: FastAPI, app: FastAPI
) -> None:
    """The API's routes with no gate in front of them: what a mistake in how the
    application is put together would leave."""

    def ungated(started: FastAPI) -> AsyncClient:
        bare = FastAPI()
        for name in ("password_set", "session_factory", "settings", "clock"):
            setattr(bare.state, name, getattr(started.state, name))
        bare.include_router(routes_api.router)
        return AsyncClient(transport=ASGITransport(app=bare), base_url="http://localhost")

    _, token = make_token(locked_app)
    async with ungated(locked_app) as c:
        # Whatever it shows: nothing here looked at it, so nothing vouches for it.
        for headers in ({}, bearer(token), sign_in(locked_app)):
            r = await c.get(API, headers=headers)
            assert r.status_code == 401 and r.headers["WWW-Authenticate"] == "Bearer"
            assert "detail" in r.json()
    # With no password it lets everyone by, as the gate would.
    async with ungated(app) as c:
        assert (await c.get(API)).status_code == 200


async def test_a_sub_app_under_the_api_is_behind_the_gate_though_not_the_check(
    settings: Settings,
) -> None:
    """T16-m2. An application mounted under ``/api/v1`` never runs the router's check,
    so the check cannot be what guards it: the gate is, and with no password it is open
    as the rest is."""
    checked: list[str] = []

    async def ping(request: Request) -> JSONResponse:
        return JSONResponse({"mark": str(request.scope.get(ACCESS_KEY))})

    def build(password: str | None) -> FastAPI:
        built = create_app(settings.model_copy(update={"password": password}))
        built.mount("/api/v1/extra", Starlette(routes=[Route("/ping", ping)]))
        built.dependency_overrides[routes_api.api_access] = lambda: checked.append("asked")
        return built

    locked_app = build(PLAIN)
    async with locked_app.router.lifespan_context(locked_app), browser(locked_app) as c:
        r = await c.get("/api/v1/extra/ping")
        assert r.status_code == 401 and r.headers["WWW-Authenticate"] == "Bearer"
        for header in (f"Bearer {NEVER_MADE}", "Basic c3RrXw==", "Bearer"):
            r = await c.get("/api/v1/extra/ping", headers={"Authorization": header})
            assert r.status_code == 401, header
        _, token = make_token(locked_app)
        assert (await c.get("/api/v1/extra/ping", params={"token": token})).status_code == 401
        r = await c.get("/api/v1/extra/ping", headers=bearer(token))
        assert r.status_code == 200 and r.json() == {"mark": "token"}
        r = await c.get("/api/v1/extra/ping", headers=sign_in(locked_app))
        assert r.status_code == 200 and r.json() == {"mark": "session"}
        # The router's check was never asked: it is not what stood in the way.
        assert checked == []
        assert (await c.get(API, headers=bearer(token))).status_code == 200
        assert checked == ["asked"]

    checked.clear()
    open_app = build(None)
    async with open_app.router.lifespan_context(open_app), browser(open_app) as c:
        r = await c.get("/api/v1/extra/ping")
        assert r.status_code == 200 and r.json() == {"mark": "open"}
        assert checked == []


# --- the time zone of Settings ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("zone", "written"),
    [
        # H6.
        (None, "4 Mar 2026, 14:40 UTC"),
        ("Europe/Berlin", "4 Mar 2026, 15:40 CET"),
        ("Asia/Tokyo", "4 Mar 2026, 23:40 +0900"),
        ("America/New_York", "4 Mar 2026, 09:40 Eastern Standard Time"),
    ],
)
async def test_the_bell_shows_times_in_the_zone_chosen(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_entry: Callable[..., int],
    zone: str | None,
    written: str,
) -> None:
    add_entry(sent_at=FIRED)
    if zone is not None:
        with db.begin() as session:
            user_settings.set_time_zone(session, zone)
    bell = (await client.get("/notifications/bell")).text
    assert f'<div class="bell-when">{written}</div>' in bell
    # Marking as read answers with the bell, in the same zone.
    r = await client.post("/notifications/read", headers=HTMX)
    assert f'<div class="bell-when">{written}</div>' in r.text


async def test_the_bell_puts_a_late_time_on_the_next_day_in_tokyo(
    client: AsyncClient, db: sessionmaker[Session], add_entry: Callable[..., int]
) -> None:
    add_entry(sent_at=datetime(2026, 3, 4, 23, 30, tzinfo=UTC))
    with db.begin() as session:
        user_settings.set_time_zone(session, "Asia/Tokyo")
    bell = (await client.get("/notifications/bell")).text
    assert '<div class="bell-when">5 Mar 2026, 08:30 +0900</div>' in bell


@pytest.mark.parametrize("zone", ["Europe/Berlin", "Asia/Tokyo", "America/New_York"])
async def test_the_api_keeps_utc_whatever_the_zone(
    client: AsyncClient, db: sessionmaker[Session], add_entry: Callable[..., int], zone: str
) -> None:
    add_entry(sent_at=FIRED)
    with db.begin() as session:
        user_settings.set_time_zone(session, zone)
    (entry,) = (await client.get("/api/v1/notifications")).json()
    assert entry["sent_at"] == "2026-03-04T14:40:00+00:00"
    # And ``since`` is still read as it was.
    r = await client.get("/api/v1/notifications", params={"since": "2026-03-04T14:40:00+00:00"})
    assert r.json() == []
