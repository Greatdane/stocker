"""A new stocker end to end, over HTTP: design §13 step 7's "done when".

Wednesday 4 March 2026, 14:40 UTC. One application with a password, on an empty data
folder: turned away, signed in, led through the four first steps, an alert that follows
a cost, a CSV file of trades brought in and brought in again, a token for the API, an
alert that fires, a backup and an export taken out. Then the export is brought into a
second, empty stocker, and the backup restored into a third. The figures are H12 and
H13 of the plan, worked by hand; the times are H4 and H6. Every symbol, name, price and
address is made up, and no request leaves this machine.
"""

import asyncio
import json
import re
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from html import unescape
from pathlib import Path
from typing import Any

import pytest
import time_machine
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.models import Alert, Notifier, Portfolio, Setting, Transaction
from stocker.domain.types import SearchHit, SymbolInfo
from stocker.main import create_app
from stocker.providers.fake import FakeProvider
from stocker.scheduler.jobs import FailureLog, check_and_deliver
from stocker.services import access, backup

# The afternoon begins ten minutes before the alert fires: a price is not asked for
# twice within a few minutes, so the one that fires it is a later one.
START = datetime(2026, 3, 4, 14, 30, tzinfo=UTC)
NOW = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)
HX = {"HX-Request": "true"}
# What the owner chose for a password, as the environment gives it. Made up.
PLAIN = "correct horse"
# Made up, and plainly so. No part of it may be in a file that was not asked to hold it.
WEBHOOK = "https://hooks.example.net/T0ken"
WEBHOOK_PARTS = (b"hooks.example.net", b"T0ken")
# A token as one is written: the prefix and 43 characters of a URL-safe alphabet.
WRITTEN = re.compile(r"stk_[A-Za-z0-9_-]{43}")

# Frankfurt, as the fake provider names it: a user's own exchange table in the data
# folder, as in ``test_acceptance_screens.py``. It trades 08:00 to 16:30 UTC that day.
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
"""

# H12, as a broker in Europe writes its days: each could be read two ways.
H12 = (
    "symbol,date,side,quantity,price\n"
    "ZZZE,05/01/2026,buy,20,50\n"
    "ZZZE,02/02/2026,buy,20,70\n"
    "ZZZE,02/03/2026,sell,10,80\n"
)
H12_STORED = [
    ("buy", "2026-01-05", D("20"), D("50")),
    ("buy", "2026-02-02", D("20"), D("70")),
    ("sell", "2026-03-02", D("10"), D("80")),
]


@pytest.fixture(autouse=True)
def stocker_is_set_up() -> None:
    """Here the question is really asked: a new, empty stocker is offered its first
    steps. This replaces the fixture of ``conftest.py`` that answers it for every
    other test of a page."""


@pytest.fixture(autouse=True)
def clock() -> Iterator[time_machine.Traveller]:
    """The clock, standing at 14:30 from before the application starts. This file's own
    (ruling 31)."""
    with time_machine.travel(START, tick=False) as traveller:
        yield traveller


def folder(tmp_path: Path, name: str) -> Path:
    """A new data folder holding nothing of stocker's but the table of exchanges."""
    data_dir = tmp_path / name
    data_dir.mkdir(mode=0o700)
    (data_dir / "exchanges.toml").write_text(FAKE_EXCHANGES, encoding="utf-8")
    return data_dir


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=folder(tmp_path, "data"),
        provider="fake",
        scheduler_enabled=False,
        password=PLAIN,
    )


@asynccontextmanager
async def started(settings: Settings) -> AsyncIterator[tuple[FastAPI, AsyncClient]]:
    """Another stocker, started, and a browser on its own site that follows nothing."""
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://localhost",
            headers={"Origin": "http://localhost"},
        ) as visitor,
    ):
        market(app.state.provider)
        yield app, visitor


def market(fake: FakeProvider) -> None:
    """What the fake provider knows: one share in Frankfurt, found by "made-up", at €55."""
    fake.set_info(
        "ZZZE",
        SymbolInfo(
            symbol="ZZZE",
            name="Made-up Euro Co",
            kind="share",
            currency="EUR",
            unit_scale=1,
            exchange_code="FAKE-DE",
            base_asset=None,
        ),
    )
    fake.set_search(
        "made-up",
        [
            SearchHit(
                symbol="ZZZE",
                name="Made-up Euro Co",
                kind="share",
                exchange_code="FAKE-DE",
                exchange_name=None,
                source="fake",
            )
        ],
    )
    fake.set_quote("ZZZE", D("55"), "EUR", prev_close=D("55"))


def text_of(html: str) -> str:
    """What a page says: scripts and tags taken out, and spaces brought together."""
    html = re.sub(r"<script\b.*?</script>", " ", html, flags=re.DOTALL)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def named(text: str, pattern: str) -> int:
    """The id that ``text``, a page or an address, names by ``pattern``: one group of digits."""
    found = re.search(pattern, text)
    assert found, pattern
    return int(found[1])


def chosen(html: str) -> dict[str, str]:
    """What sending the page's first form of an import with nothing changed would send."""
    form = re.split(r'<form[^>]*action="/import/', html, maxsplit=1)[1].split("</form>", 1)[0]
    sent: dict[str, str] = {}
    for name, value in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form):
        sent[name] = unescape(value)
    for name, value in re.findall(
        r'<input type="radio" name="([^"]+)" value="([^"]*)" checked>', form
    ):
        sent[name] = value
    for name, body in re.findall(r'<select[^>]* name="([^"]+)"[^>]*>(.*?)</select>', form, re.S):
        picked = re.search(r'<option value="([^"]*)" selected>', body)
        first = re.search(r'<option value="([^"]*)"', body)
        assert first is not None
        sent[name] = (picked or first).group(1)
    return sent


def trades(db: sessionmaker[Session]) -> list[tuple[str, str, D, D]]:
    with db() as session:
        return [
            (row.side, row.trade_date.isoformat(), row.quantity, row.price)
            for row in session.scalars(select(Transaction).order_by(Transaction.id))
        ]


def alert_of(db: sessionmaker[Session], alert_id: int) -> Alert:
    with db() as session:
        return session.get_one(Alert, alert_id)


def firing_of(alert: Alert) -> tuple[object, ...]:
    """What only a check of the alerts may change."""
    return (alert.status, alert.armed, alert.last_fired_at)


async def holdings_are_h12(visitor: AsyncClient) -> None:
    """H12, first in, first out: 10 x 50 + 20 x 70 = 1,900 left for 30 shares, and
    (80 - 50) x 10 = 300 from the 10 sold."""
    page = await visitor.get("/holdings")
    assert page.status_code == 200
    table = page.text.split('<table class="held">', 1)[1].split("</table>", 1)[0]
    row = text_of(table)
    # 1,900 / 30 = 63.3333 a share.
    assert "ZZZE ISA 30 €1,900.00 €63.3333 each, First in, first out" in row
    assert "From shares you sold ▲ up €300.00" in row
    # The totals over the table are the one holding's.
    totals = text_of(page.text.split("Your holdings", 1)[0])
    assert "Cost €1,900.00" in totals
    assert "From shares you sold ▲ up €300.00" in totals


# --- one helper for each row of the plan's table -------------------------------------------


async def turned_away(visitor: AsyncClient) -> None:
    # The first page is where signing in goes anyway: it is not carried as ``next``.
    r = await visitor.get("/")
    assert (r.status_code, r.headers["location"]) == (303, "/login")
    r = await visitor.get("/holdings")
    assert (r.status_code, r.headers["location"]) == (303, "/login?next=%2Fholdings")
    assert (await visitor.get("/api/v1/notifications")).status_code == 401
    assert (await visitor.post("/setup/skip")).status_code == 401
    # The four open paths answer all the same.
    assert (await visitor.get("/login")).status_code == 200
    assert (await visitor.get("/healthz")).status_code == 200


async def signed_in(visitor: AsyncClient) -> None:
    """H4: a session of 30 days, 30 x 86,400 seconds."""
    r = await visitor.post("/login", data={"password": "correct horsf", "next": "/"})
    assert r.status_code == 401 and "set-cookie" not in r.headers
    r = await visitor.post("/login", data={"password": PLAIN, "next": "/"})
    assert (r.status_code, r.headers["location"]) == (303, "/")
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"{access.SESSION_COOKIE}=")
    parts = {part.strip().lower() for part in cookie.split(";")[1:]}
    assert parts == {"httponly", "max-age=2592000", "path=/", "samesite=lax"}
    # H21: nothing is stored yet that a person made, so the first page is the first steps.
    r = await visitor.get("/")
    assert (r.status_code, r.headers["location"]) == (303, "/setup")
    assert "Step 1 of 4" in text_of((await visitor.get("/setup")).text)


async def first_steps(visitor: AsyncClient, db: sessionmaker[Session]) -> int:
    """Ruling 150: euros, Berlin, dark, a portfolio "ISA" first in, first out, no place
    and no key. The portfolio's number."""
    r = await visitor.post("/setup/1", data={"display": "EUR", "other": ""})
    assert (r.status_code, r.headers["location"]) == (303, "/setup?step=2")
    r = await visitor.post("/setup/2", data={"time_zone": "Europe/Berlin"})
    assert (r.status_code, r.headers["location"]) == (303, "/setup?step=3")
    r = await visitor.post("/setup/3", data={"theme": "dark", "name": "ISA", "cost_method": "fifo"})
    assert (r.status_code, r.headers["location"]) == (303, "/setup?step=4")
    r = await visitor.post("/setup/4")
    assert (r.status_code, r.headers["location"]) == (303, "/")
    with db() as session:
        stored = {row.key: row.value for row in session.scalars(select(Setting))}
        stored.pop(access.HASH_KEY)
        assert stored == {
            "display_currency": "EUR",
            "time_zone": "Europe/Berlin",
            "theme": "dark",
            "setup_done": True,
        }
        (portfolio,) = session.scalars(select(Portfolio)).all()
        assert (portfolio.name, portfolio.cost_method) == ("ISA", "fifo")
        assert session.scalars(select(Notifier)).all() == []
        portfolio_id = portfolio.id
    assert (await visitor.get("/")).status_code == 200
    # Dark whatever the device says: outside any question put to it.
    look = (await visitor.get("/chrome/look.css")).text
    assert "color-scheme:dark" in look and "prefers-color-scheme" not in look
    return portfolio_id


async def stock_opened(visitor: AsyncClient) -> int:
    """ZZZE found by its name and opened, and so stored on its market."""
    found = await visitor.get("/search", params={"q": "made-up"})
    assert found.text.count('action="/stocks/open"') == 1
    r = await visitor.post("/stocks/open", data={"provider": "fake", "symbol": "ZZZE"})
    assert r.status_code == 303
    return named(r.headers["location"], r"/stocks/(\d+)")


async def an_alert_that_waits(
    visitor: AsyncClient, db: sessionmaker[Session], portfolio: int, stock: int
) -> int:
    """An alert 20% above the cost of ZZZE, of all portfolios, with nothing held.

    With nothing held there is no cost, and the form says so and stores nothing. So one
    share is bought, the alert is typed, and the buy is deleted: the alert then waits
    for a cost to follow, which is how H13 starts.
    """
    follows = {
        "instrument_id": str(stock),
        "where": "stock",
        "direction": "rises_to",
        "follow": "1",
        "follow_pct": "20",
        "after_fire": "spend",
    }
    r = await visitor.post("/alerts", data=follows, headers=HX)
    assert r.status_code == 422
    assert "Nothing is held of ZZZE, so there is no cost to follow." in text_of(r.text)
    with db() as session:
        assert session.scalars(select(Alert)).all() == []

    bought = {
        "portfolio_id": str(portfolio),
        "instrument_id": str(stock),
        "side": "buy",
        "trade_date": "2026-03-03",
        "quantity": "1",
        "price": "50",
    }
    r = await visitor.post("/trades", data=bought)
    assert r.status_code == 303, text_of(r.text)
    r = await visitor.post("/alerts", data=follows, headers=HX)
    assert r.status_code == 200, text_of(r.text)
    with db() as session:
        (alert,) = session.scalars(select(Alert)).all()
        (trade,) = session.scalars(select(Transaction)).all()
    # 50 x 1.20.
    assert (alert.kind, alert.threshold, alert.target_known) == ("pct_cost", D("60"), True)
    r = await visitor.delete(f"/trades/{trade.id}")
    assert r.status_code in (200, 303), text_of(r.text)

    waiting = alert_of(db, alert.id)
    assert trades(db) == []
    assert (waiting.status, waiting.armed, waiting.target_known) == ("active", True, False)
    row = (await visitor.get("/alerts")).text
    row = text_of(row.split(f'id="alert-row-{alert.id}"', 1)[1].split("</tr>", 1)[0])
    # Its target names no price: there is no cost to follow.
    assert "Watch 20% above your cost €55.00 Price from" in row
    assert "No cost to follow just now: nothing is held" in row
    return alert.id


async def csv_page(visitor: AsyncClient, portfolio: int) -> tuple[str, str]:
    """H12 sent, and its days said to be day first. The id it is kept under, and the
    page that shows what would come in."""
    r = await visitor.post(
        "/import",
        files={"file": ("trades.csv", H12.encode(), "text/csv")},
        data={"portfolio_id": str(portfolio)},
    )
    assert r.status_code == 200, text_of(r.text)
    kept_as = re.search(r'action="/import/([0-9a-f]{32})/preview"', r.text)
    assert kept_as is not None
    sent = chosen(r.text)
    # H9: 05/01/2026 is 5 January or 1 May. It is asked, never assumed.
    assert "date_form" not in sent
    r = await visitor.post(f"/import/{kept_as[1]}/preview", data=sent)
    assert r.status_code == 422
    assert "Choose how the dates are written." in text_of(r.text)
    r = await visitor.post(f"/import/{kept_as[1]}/preview", data=sent | {"date_form": "dmy"})
    assert r.status_code == 200, text_of(r.text)
    return kept_as[1], r.text


async def h12_brought_in(
    visitor: AsyncClient, db: sessionmaker[Session], portfolio: int, alert_id: int
) -> None:
    before = firing_of(alert_of(db, alert_id))
    kept_as, preview = await csv_page(visitor, portfolio)
    said = text_of(preview)
    assert "3 trades will be added." in said
    assert "0 are already there" in said and "0 cannot be brought in" in said
    assert "5 Jan 2026" in said and "2 Mar 2026" in said
    assert trades(db) == []

    r = await visitor.post(f"/import/{kept_as}", data=chosen(preview))
    assert r.status_code == 303, text_of(r.text)
    # The page that says what came in is read with a GET, and again: nothing is sent twice.
    for _time in range(2):
        done = await visitor.get(r.headers["location"])
        assert done.status_code == 200
        assert "3 trades were brought in." in text_of(done.text)
    assert trades(db) == H12_STORED
    await holdings_are_h12(visitor)

    # What follows an import is begun and not waited for by the page that answers.
    for _wait in range(500):
        if alert_of(db, alert_id).target_known:
            break
        await asyncio.sleep(0.01)
    # H13: 1,900 / 30 x 1.20 = 76. The price is €55: it has not fired, and bringing the
    # trades in wrote nothing of its firing.
    followed = alert_of(db, alert_id)
    assert (followed.threshold, followed.target_known) == (D("76"), True)
    assert firing_of(followed) == before == ("active", True, None)
    row = (await visitor.get("/alerts")).text
    row = text_of(row.split(f'id="alert-row-{alert_id}"', 1)[1].split("</tr>", 1)[0])
    assert "€76.00, 20% above your cost" in row


async def the_same_file_again(
    visitor: AsyncClient, db: sessionmaker[Session], portfolio: int, alert_id: int
) -> None:
    before = firing_of(alert_of(db, alert_id))
    kept_as, preview = await csv_page(visitor, portfolio)
    said = text_of(preview)
    assert "0 trades will be added." in said
    assert "3 are already there" in said and "0 cannot be brought in" in said
    # Sent all the same, as a page left open would: nothing comes in twice.
    await visitor.post(f"/import/{kept_as}", data=chosen(preview))
    assert trades(db) == H12_STORED
    await holdings_are_h12(visitor)
    again = alert_of(db, alert_id)
    assert again.threshold == D("76") and firing_of(again) == before


async def a_token_made(visitor: AsyncClient, app: FastAPI) -> str:
    r = await visitor.post("/settings/tokens", data={"name": "Home script"}, headers=HX)
    assert r.status_code == 200
    (token,) = set(WRITTEN.findall(r.text))
    assert len(token) == 47
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as script:
        r = await script.get("/api/v1/notifications", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200 and r.json() == []
        assert (await script.get("/api/v1/notifications")).status_code == 401
        wrong = token[:-1] + ("A" if token[-1] != "A" else "B")
        r = await script.get("/api/v1/notifications", headers={"Authorization": f"Bearer {wrong}"})
        assert r.status_code == 401
        # A token is for the API alone.
        r = await script.get("/holdings", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 303
    return token


async def an_alert_fires(
    visitor: AsyncClient,
    app: FastAPI,
    stock: int,
    followed: int,
    token: str,
    clock: time_machine.Traveller,
) -> int:
    """H6: fired at 14:40 UTC, which the log and the bell show as 15:40 in Berlin. The
    API keeps UTC."""
    db: sessionmaker[Session] = app.state.session_factory
    data: DataLayer = app.state.data
    fake: FakeProvider = app.state.provider
    typed = {
        "instrument_id": str(stock),
        "where": "stock",
        "direction": "rises_to",
        "price": "58",
        "after_fire": "spend",
    }
    r = await visitor.post("/alerts", data=typed, headers=HX)
    assert r.status_code == 200, text_of(r.text)
    with db() as session:
        made = session.scalars(select(Alert.id).where(Alert.id != followed)).one()
    # Nothing is due yet at €55.
    result = await check_and_deliver(data, app.state.settings, data.clock, failure_log=FailureLog())
    assert (result.checked, result.fired, result.failures) == (2, 0, 0)
    clock.move_to(NOW)
    fake.set_quote("ZZZE", D("59"), "EUR", prev_close=D("55"))
    result = await check_and_deliver(data, app.state.settings, data.clock, failure_log=FailureLog())
    assert (result.checked, result.fired, result.failures) == (2, 1, 0)

    fired = alert_of(db, made)
    assert (fired.status, fired.last_fired_at) == ("fired", NOW)
    # €59 is below €76: the one that follows the cost has not fired.
    assert firing_of(alert_of(db, followed)) == ("active", True, None)

    log = text_of((await visitor.get("/notifications/log")).text)
    assert "4 Mar 2026, 15:40 CET Target reached Made-up Euro Co reached €59.00" in log
    assert "14:40" not in log
    bell = text_of((await visitor.get("/notifications/bell", headers=HX)).text)
    # The message is as it was sent, and says its price's time in UTC, as every place
    # it goes to reads it. The time the bell gives it is the zone's.
    assert (
        "ZZZE rose to €59.00, at or above your target of €58.00. "
        "Price from Fake at 4 Mar 2026, 14:40 UTC. 4 Mar 2026, 15:40 CET"
    ) in bell
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as script:
        r = await script.get("/api/v1/notifications", headers={"Authorization": f"Bearer {token}"})
    (entry,) = r.json()
    assert entry["sent_at"].startswith("2026-03-04T14:40:00")
    assert entry["cause"] == "target_reached"
    return made


async def backup_without_secrets(visitor: AsyncClient, tmp_path: Path) -> Path:
    """H18's first column, of this stocker: 3 trades, and no saved place, key, token,
    sign-in or stored hash. The webhook's address is nowhere in the file."""
    r = await visitor.post(
        "/settings/notifiers", data={"name": "House", "kind": "webhook", "address": WEBHOOK}
    )
    assert r.status_code in (200, 303), text_of(r.text)
    page = (await visitor.get("/settings")).text
    assert "House" in page and "T0ken" not in page

    r = await visitor.post("/settings/backup")
    assert r.status_code == 200
    assert r.headers["content-disposition"] == (
        'attachment; filename="stocker-backup-2026-03-04-1440.db"'
    )
    for part in WEBHOOK_PARTS:
        assert part not in r.content
    saved = tmp_path / "stocker-backup-2026-03-04-1440.db"
    saved.write_bytes(r.content)
    connection = sqlite3.connect(saved)
    try:
        counted = {
            table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("transactions", "notifiers", "api_tokens", "sessions", "alerts")
        }
        keys = connection.execute(
            "SELECT count(*) FROM provider_settings WHERE api_key_sealed IS NOT NULL"
        ).fetchone()[0]
        hashes = connection.execute(
            "SELECT count(*) FROM settings WHERE key = ?", (access.HASH_KEY,)
        ).fetchone()[0]
    finally:
        connection.close()
    assert counted == {
        "transactions": 3,
        "notifiers": 0,
        "api_tokens": 0,
        "sessions": 0,
        "alerts": 2,
    }
    assert (keys, hashes) == (0, 0)
    return saved


async def exported(visitor: AsyncClient) -> dict[str, Any]:
    """Everything a person made, as the JSON file without secrets says it."""
    r = await visitor.post("/settings/export")
    assert r.status_code == 200
    for part in WEBHOOK_PARTS:
        assert part not in r.content
    assert WRITTEN.search(r.text) is None
    # A number that is not whole is read as a decimal, never a float.
    file: dict[str, Any] = json.loads(r.content, parse_float=D)
    # Every amount is a string, digit for digit: H22.
    (portfolio,) = file["portfolios"]
    assert (portfolio["name"], portfolio["cost_method"]) == ("ISA", "fifo")
    assert [
        (trade["side"], trade["trade_date"], trade["quantity"], trade["price"])
        for trade in portfolio["trades"]
    ] == [
        ("buy", "2026-01-05", "20", "50"),
        ("buy", "2026-02-02", "20", "70"),
        ("sell", "2026-03-02", "10", "80"),
    ]
    assert [(alert["kind"], alert["threshold"]) for alert in file["alerts"]] == [
        ("pct_cost", "76"),
        ("price", "58"),
    ]
    assert file["settings"]["display_currency"] == "EUR"
    assert file["settings"]["time_zone"] == "Europe/Berlin"
    return file


def but_for_when_and_status(file: dict[str, Any]) -> dict[str, Any]:
    """``file`` without what H22 says a second export differs in: when it was written,
    and each alert's status. And without its saved places: a file made without secrets
    names each with no address, and a place with no address cannot be brought in."""
    rest = {key: value for key, value in file.items() if key not in ("exported_at", "notifiers")}
    rest["alerts"] = [
        {key: value for key, value in alert.items() if key != "status"} for alert in file["alerts"]
    ]
    return rest


async def into_a_second_stocker(
    first: dict[str, Any], raw: bytes, tmp_path: Path, clock: time_machine.Traveller
) -> None:
    """H22, ruling 136: the export brought into an empty stocker gives the same
    holdings, every alert paused, and writes the same export again."""
    clock.move_to(NOW + timedelta(minutes=5))
    second = Settings(data_dir=folder(tmp_path, "second"), provider="fake", scheduler_enabled=False)
    async with started(second) as (app, visitor):
        db: sessionmaker[Session] = app.state.session_factory
        # No password here, and the file brought none.
        assert (await visitor.get("/settings")).status_code == 200
        r = await visitor.post(
            "/settings/import", files={"file": ("export.json", raw, "application/json")}
        )
        assert r.status_code == 303, text_of(r.text)
        r = await visitor.get(r.headers["location"])
        assert r.status_code == 200, text_of(r.text)
        said = text_of(r.text)
        assert "3 trades came in." in said
        assert "2 alerts came in." in said
        assert "Your alerts came in paused. Switch on the ones you still want." in said
        assert (
            "1 saved place in the file has no address there, and was not brought in. "
            "An export holds addresses only when it is made with them."
        ) in said

        assert trades(db) == H12_STORED
        await holdings_are_h12(visitor)
        with db() as session:
            alerts = list(session.scalars(select(Alert).order_by(Alert.id)))
        followed, spent = alerts
        assert [alert.status for alert in alerts] == ["paused", "paused"]
        assert (followed.kind, followed.threshold, followed.armed) == ("pct_cost", D("76"), True)
        assert (spent.threshold, spent.last_fired_at is not None) == (D("58"), True)

        again = await exported(visitor)
    assert again["exported_at"] != first["exported_at"]
    assert [alert["status"] for alert in first["alerts"]] == ["active", "fired"]
    assert [alert["status"] for alert in again["alerts"]] == ["paused", "paused"]
    assert first["notifiers"] == [{"kind": "webhook", "name": "House", "enabled": True}]
    assert again["notifiers"] == []
    assert but_for_when_and_status(again) == but_for_when_and_status(first)


async def restored_into_a_third(saved: Path, tmp_path: Path, old_cookie: str) -> None:
    """The backup put into an empty data folder with stocker stopped, and started."""
    data_dir = tmp_path / "third"
    third = Settings(data_dir=data_dir, provider="fake", scheduler_enabled=False, password=PLAIN)
    # Ruling 140: there was no database to keep.
    assert backup.restore_backup(third, saved, NOW) is None
    async with started(third) as (app, visitor):
        db: sessionmaker[Session] = app.state.session_factory
        # The sign-ins were left out of the backup: the browser that was signed in to
        # the first stocker is asked again, and so is everybody else.
        r = await visitor.get("/", headers={"Cookie": old_cookie})
        assert (r.status_code, r.headers["location"]) == (303, "/login")
        assert (await visitor.get("/holdings")).status_code == 303
        r = await visitor.post("/login", data={"password": PLAIN, "next": "/"})
        assert r.status_code == 303
        # A portfolio is there: the first page is the dashboard, not the first steps.
        assert (await visitor.get("/")).status_code == 200

        assert trades(db) == H12_STORED
        await holdings_are_h12(visitor)
        with db() as session:
            assert session.scalars(select(Notifier)).all() == []
            assert [a.status for a in session.scalars(select(Alert).order_by(Alert.id))] == [
                "active",
                "fired",
            ]
        page = (await visitor.get("/settings")).text
        assert "House" not in page and "T0ken" not in page


async def test_a_new_stocker_from_first_page_to_restored_backup(
    app: FastAPI,
    client: AsyncClient,
    db: sessionmaker[Session],
    fake_provider: FakeProvider,
    tmp_path: Path,
    clock: time_machine.Traveller,
) -> None:
    market(fake_provider)

    await turned_away(client)
    await signed_in(client)
    portfolio = await first_steps(client, db)
    stock = await stock_opened(client)
    followed = await an_alert_that_waits(client, db, portfolio, stock)
    await h12_brought_in(client, db, portfolio, followed)
    await the_same_file_again(client, db, portfolio, followed)
    token = await a_token_made(client, app)
    await an_alert_fires(client, app, stock, followed, token, clock)
    saved = await backup_without_secrets(client, tmp_path)
    first = await exported(client)
    raw = (await client.post("/settings/export")).content
    old_cookie = f"{access.SESSION_COOKIE}={client.cookies[access.SESSION_COOKIE]}"

    await into_a_second_stocker(first, raw, tmp_path, clock)
    await restored_into_a_third(saved, tmp_path, old_cookie)
