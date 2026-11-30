"""The Your data section of Settings: a backup of the database, downloaded, and what a
person made taken out as JSON and CSV."""

import asyncio
import json
import logging
import re
import sqlite3
from collections.abc import AsyncIterator, Collection
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import money_data
import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker
from test_access_gate import At, browser, sign_in
from test_settings_pages import section, text_of

from stocker import after_trade
from stocker.config import Settings
from stocker.data_dir import ensure_data_dir
from stocker.db.models import Alert, Instrument, Notifier, Setting, Transaction
from stocker.main import create_app
from stocker.secrets import seal, unseal
from stocker.services import access, alerts, backup, provider_config, user_settings
from stocker.services.alerts import NewAlert
from stocker.services.backup import BackupError
from stocker.web import uploads
from stocker.web.pages import STATIC_DIR

BACKUP = "/settings/backup"
NOW = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)
# A name as stocker gives a backup while it is made: 32 hex characters.
LEFT = "0123456789abcdef" * 2 + ".db"
# Made up, and plainly so.
WEBHOOK = "https://hooks.example.net/T0ken"


def _save_a_place(db: sessionmaker[Session], settings: Settings) -> None:
    with db.begin() as session:
        session.add(
            Notifier(user_id=1, kind="webhook", name="Home", address_sealed=seal(WEBHOOK, settings))
        )
        access.create_token(session, "Home script", NOW)


def _opened(body: bytes, tmp_path: Path, name: str = "got.db") -> sqlite3.Connection:
    path = tmp_path / name
    path.write_bytes(body)
    return sqlite3.connect(path)


def _scratch(settings: Settings) -> list[str]:
    folder = settings.data_dir / backup.SCRATCH
    return sorted(one.name for one in folder.iterdir()) if folder.exists() else []


async def test_the_download_is_named_and_opens(
    client: AsyncClient, app: FastAPI, tmp_path: Path
) -> None:
    app.state.clock = At(NOW)
    r = await client.post(BACKUP)
    assert r.status_code == 200
    assert r.headers["content-disposition"] == (
        'attachment; filename="stocker-backup-2026-03-04-1440.db"'
    )
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.content.startswith(b"SQLite format 3\x00")
    connection = _opened(r.content, tmp_path)
    assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert connection.execute("SELECT count(*) FROM users").fetchall() == [(1,)]
    connection.close()

    r = await client.post(BACKUP, data={"secrets": "1"})
    assert r.headers["content-disposition"] == (
        'attachment; filename="stocker-backup-with-secrets-2026-03-04-1440.db"'
    )


async def test_secrets_come_only_when_asked(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings, tmp_path: Path
) -> None:
    _save_a_place(db, settings)
    with db.begin() as session:
        access.start_session(session, NOW, 30)
        session.add(Setting(user_id=1, key=access.HASH_KEY, value="scrypt:made:up"))

    # Anything but the box's own value is not asking.
    for number, sent in enumerate(({}, {"secrets": ""}, {"secrets": "0"}, {"secrets": "true"})):
        r = await client.post(BACKUP, data=sent)
        assert r.status_code == 200
        assert "with-secrets" not in r.headers["content-disposition"]
        assert b"hooks.example.net/T0ken" not in r.content
        connection = _opened(r.content, tmp_path, f"without{number}.db")
        assert connection.execute("SELECT count(*) FROM notifiers").fetchall() == [(0,)]
        assert connection.execute("SELECT count(*) FROM api_tokens").fetchall() == [(0,)]
        connection.close()

    r = await client.post(BACKUP, data={"secrets": "1"})
    assert b"hooks.example.net/T0ken" in r.content
    connection = _opened(r.content, tmp_path, "with.db")
    assert connection.execute("SELECT count(*) FROM notifiers").fetchall() == [(1,)]
    assert connection.execute("SELECT count(*) FROM api_tokens").fetchall() == [(1,)]
    # Never, asked or not.
    assert connection.execute("SELECT count(*) FROM sessions").fetchall() == [(0,)]
    assert connection.execute(
        "SELECT count(*) FROM settings WHERE key = ?", (access.HASH_KEY,)
    ).fetchall() == [(0,)]
    connection.close()
    # In the address of neither: the choice is in the body alone.
    assert "secrets" not in str(r.request.url)


async def test_nothing_is_left_in_the_data_folder_after_a_download(
    client: AsyncClient, settings: Settings
) -> None:
    for sent in ({}, {"secrets": "1"}):
        r = await client.post(BACKUP, data=sent)
        assert r.status_code == 200
        assert _scratch(settings) == []
    # And the live database is still the application's to use.
    assert (await client.get("/settings")).status_code == 200


async def test_a_backup_cannot_be_started_by_a_link(client: AsyncClient) -> None:
    r = await client.get(BACKUP)
    assert r.status_code == 405
    r = await client.get(BACKUP, params={"secrets": "1"})
    assert r.status_code == 405


async def test_a_backup_asked_for_from_another_site_is_refused(
    client: AsyncClient, settings: Settings
) -> None:
    r = await client.post(BACKUP, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    assert _scratch(settings) == []


async def test_a_backup_is_behind_the_password(settings: Settings) -> None:
    locked = create_app(settings.model_copy(update={"password": "correct horse"}))
    async with locked.router.lifespan_context(locked), browser(locked) as c:
        r = await c.post(BACKUP)
        assert r.status_code == 401
        assert not r.content.startswith(b"SQLite")
        assert _scratch(settings) == []
        r = await c.post(BACKUP, headers=sign_in(locked))
        assert r.status_code == 200
        assert r.content.startswith(b"SQLite format 3\x00")


async def test_what_a_crash_left_is_removed_at_the_next_start(settings: Settings) -> None:
    ensure_data_dir(settings.data_dir)
    folder = backup.scratch_dir(settings.data_dir)
    (folder / LEFT).write_bytes(b"left by a crash")
    (folder / (LEFT + "-journal")).write_bytes(b"left by a crash")
    # Not a name stocker makes: someone put it there, and it is theirs.
    (folder / "mine.db").write_bytes(b"kept by a person")
    started = create_app(settings)
    async with started.router.lifespan_context(started):
        assert _scratch(settings) == ["mine.db"]
    assert (folder / "mine.db").read_bytes() == b"kept by a person"


async def test_what_an_old_download_left_is_removed_before_the_next_backup(
    client: AsyncClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = backup.scratch_dir(settings.data_dir)
    (folder / LEFT).write_bytes(b"left long ago")
    # One just made may be on its way to a browser now: it is left.
    r = await client.post(BACKUP)
    assert r.status_code == 200
    assert _scratch(settings) == [LEFT]
    monkeypatch.setattr("stocker.web.routes_data.STALE_SECONDS", -1)
    r = await client.post(BACKUP)
    assert r.status_code == 200
    assert _scratch(settings) == []


async def test_a_backup_that_cannot_be_made_is_said_on_the_page(
    client: AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise BackupError("The backup could not be made: made up for this test.")

    monkeypatch.setattr(backup, "write_backup", refuse)
    with caplog.at_level(logging.DEBUG):
        r = await client.post(BACKUP, data={"secrets": "1"})
    assert r.status_code == 500
    assert "content-disposition" not in r.headers
    said = section(r.text, "data")
    assert 'role="alert"' in said
    assert "The backup could not be made: made up for this test." in text_of(said)
    assert _scratch(settings) == []


async def test_the_section_says_what_a_backup_is(client: AsyncClient) -> None:
    html = section((await client.get("/settings")).text, "data")
    said = text_of(html)
    for sentence in (
        "A backup is one file with everything stocker has stored",
        "are left out unless you tick the box",
        "Sign-ins and the password are never in a backup.",
        "can only be read by a stocker started with the same STOCKER_SECRET_KEY",
        "stocker restore",
        "Stop stocker first",
    ):
        assert sentence in said, sentence
    # A plain form, sent as a POST: the browser saves what comes back, and HTMX is not
    # asked to put a file into the page.
    assert f'<form class="form" method="post" action="{BACKUP}"' in html
    assert "hx-post" not in html
    assert 'type="checkbox" name="secrets" value="1"' in html
    assert " checked" not in html
    assert "Download a backup" in said


# --- what you made, as a JSON file, and the trades as CSV ---------------------------------

EXPORT = "/settings/export"
TRADES_CSV = "/holdings/trades.csv"
SOURCE_VALUE = "madeupmadeup5678"
FROM_OUTSIDE = "madeupfromoutside1234"


def _h12(db: sessionmaker[Session]) -> None:
    """H12, in a portfolio called ISA, and one trade in another."""
    with db.begin() as session:
        isa = money_data.portfolio(session, "ISA")
        other = money_data.portfolio(session, "Broker B")
        zzze = money_data.instrument(session, currency="EUR", ticker="ZZZE", mic="XETR")
        money_data.trade(session, isa, zzze, "buy", date(2026, 1, 5), 20, 50)
        money_data.trade(session, isa, zzze, "buy", date(2026, 2, 2), 20, 70)
        money_data.trade(session, isa, zzze, "sell", date(2026, 3, 2), 10, 80)
        money_data.trade(session, other, zzze, "buy", date(2026, 1, 7), 1, 55, note="=1+1")


async def test_the_export_is_named_and_is_json(
    client: AsyncClient, app: FastAPI, db: sessionmaker[Session]
) -> None:
    app.state.clock = At(NOW)
    _h12(db)
    r = await client.post(EXPORT)
    assert r.status_code == 200
    # H19.
    assert r.headers["content-disposition"] == (
        'attachment; filename="stocker-export-2026-03-04-1440.json"'
    )
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-type"] == "application/json"
    # No number in it is read as a float: a price is a string.
    data = json.loads(r.content, parse_float=_never)
    assert data["stocker_export"] == 1
    assert data["exported_at"] == "2026-03-04T14:40:00+00:00"
    assert [one["name"] for one in data["portfolios"]] == ["Broker B", "ISA"]
    assert data["portfolios"][1]["trades"][0]["price"] == "50"
    # The same name whether or not the secrets are in it: H19 has one name for an export.
    r = await client.post(EXPORT, data={"secrets": "1"})
    assert r.headers["content-disposition"] == (
        'attachment; filename="stocker-export-2026-03-04-1440.json"'
    )


def _never(written: str) -> None:
    raise AssertionError(f"{written} is a number with a point, not a string")


async def test_an_exports_secrets_come_only_when_asked(
    client: AsyncClient,
    db: sessionmaker[Session],
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save_a_place(db, settings)
    # Ruling 139: one key saved, and another given where stocker is started.
    monkeypatch.setenv(provider_config.api_key_variable("made_up_second"), FROM_OUTSIDE)
    with db.begin() as session:
        provider_config.set_api_key(session, settings, "made_up_main", SOURCE_VALUE, NOW)
        access.start_session(session, NOW, 30)
        session.add(Setting(user_id=1, key=access.HASH_KEY, value="scrypt:made:up"))

    # Anything but the box's own value is not asking.
    for sent in ({}, {"secrets": ""}, {"secrets": "0"}, {"secrets": "true"}):
        r = await client.post(EXPORT, data=sent)
        assert r.status_code == 200
        # In the bytes of the file, not only in what it parses to.
        assert b"hooks.example.net" not in r.content
        assert b"T0ken" not in r.content
        assert SOURCE_VALUE.encode() not in r.content
        data = r.json()
        assert data["notifiers"] == [{"kind": "webhook", "name": "Home", "enabled": True}]
        assert "provider_keys" not in data

    r = await client.post(EXPORT, data={"secrets": "1"})
    data = r.json()
    assert data["notifiers"][0]["address"] == WEBHOOK
    assert data["provider_keys"] == {"made_up_main": SOURCE_VALUE}
    # In the address of neither: the choice is in the body alone.
    assert "secrets" not in str(r.request.url)

    # Never, asked or not: the hash, a sign-in, a token, a key from the environment.
    for sent in ({}, {"secrets": "1"}):
        r = await client.post(EXPORT, data=sent)
        assert b"scrypt" not in r.content
        assert access.HASH_KEY.encode() not in r.content
        assert FROM_OUTSIDE.encode() not in r.content
        assert b"Home script" not in r.content
        assert b"token" not in r.content.lower().replace(b"t0ken", b"")


async def test_an_export_cannot_be_started_by_a_link_or_from_another_site(
    client: AsyncClient,
) -> None:
    assert (await client.get(EXPORT)).status_code == 405
    assert (await client.get(EXPORT, params={"secrets": "1"})).status_code == 405
    r = await client.post(EXPORT, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    assert b"stocker_export" not in r.content


async def test_an_export_and_the_trades_are_behind_the_password(settings: Settings) -> None:
    locked = create_app(settings.model_copy(update={"password": "correct horse"}))
    async with locked.router.lifespan_context(locked), browser(locked) as c:
        r = await c.post(EXPORT)
        assert r.status_code == 401
        assert b"stocker_export" not in r.content
        r = await c.get(TRADES_CSV)
        assert r.status_code in (302, 303, 307)
        assert b"portfolio,symbol" not in r.content
        r = await c.post(EXPORT, headers=sign_in(locked))
        assert r.status_code == 200
        assert r.json()["stocker_export"] == 1
        r = await c.get(TRADES_CSV, headers=sign_in(locked))
        assert r.status_code == 200
        assert r.content.startswith(b"\xef\xbb\xbfportfolio,symbol")


async def test_an_export_writes_nothing(client: AsyncClient, db: sessionmaker[Session]) -> None:
    def counted() -> list[int]:
        with db() as session:
            return [
                session.execute(text(f"SELECT count(*) FROM {name}")).scalar_one()
                for name in ("settings", "users", "provider_settings", "notifiers")
            ]

    before = counted()
    assert (await client.post(EXPORT, data={"secrets": "1"})).status_code == 200
    assert (await client.get(TRADES_CSV)).status_code == 200
    # Reading a setting never set stores nothing, so the first steps are still offered.
    assert counted() == before


async def test_the_trades_come_as_a_csv_file(
    client: AsyncClient, app: FastAPI, db: sessionmaker[Session]
) -> None:
    app.state.clock = At(NOW)
    _h12(db)
    r = await client.get(TRADES_CSV)
    assert r.status_code == 200
    # H19.
    assert r.headers["content-disposition"] == (
        'attachment; filename="stocker-trades-2026-03-04-1440.csv"'
    )
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-type"] == "text/csv; charset=utf-8"
    # Ruling 176: the file begins with a mark, so that a spreadsheet reads it as UTF-8.
    assert r.content.startswith(b"\xef\xbb\xbf")
    assert r.content.decode("utf-8-sig").splitlines() == [
        "portfolio,symbol,date,side,quantity,price,fees,fee_currency,paid_currency,paid_total,fx_rate,note",
        "ISA,XETR:ZZZE,2026-01-05,buy,20,50,0,EUR,EUR,,,",
        # Review Focus 4: a note a spreadsheet would run is written as text.
        "Broker B,XETR:ZZZE,2026-01-07,buy,1,55,0,EUR,EUR,,,'=1+1",
        "ISA,XETR:ZZZE,2026-02-02,buy,20,70,0,EUR,EUR,,,",
        "ISA,XETR:ZZZE,2026-03-02,sell,10,80,0,EUR,EUR,,,",
    ]
    # Of one portfolio.
    r = await client.get(TRADES_CSV, params={"portfolio": "2"})
    assert r.content.decode("utf-8-sig").splitlines()[1:] == [
        "Broker B,XETR:ZZZE,2026-01-07,buy,1,55,0,EUR,EUR,,,'=1+1"
    ]
    # One that is not there is no file at all, and what is no number is refused.
    r = await client.get(TRADES_CSV, params={"portfolio": "99"})
    assert r.status_code == 404
    assert "content-disposition" not in r.headers
    r = await client.get(TRADES_CSV, params={"portfolio": "=1+1"})
    assert r.status_code == 422
    assert "=1+1" not in r.text


async def test_a_stocker_with_no_trade_exports_a_header_alone(client: AsyncClient) -> None:
    r = await client.get(TRADES_CSV)
    assert r.status_code == 200
    assert r.content.decode("utf-8-sig").splitlines() == [
        "portfolio,symbol,date,side,quantity,price,fees,fee_currency,paid_currency,paid_total,fx_rate,note"
    ]


async def test_the_holdings_page_links_to_the_trades_of_what_it_shows(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    _h12(db)
    html = (await client.get("/holdings")).text
    assert f'<a class="act" href="{TRADES_CSV}">Export trades as CSV</a>' in html
    html = (await client.get("/holdings", params={"portfolio": "2"})).text
    assert f'<a class="act" href="{TRADES_CSV}?portfolio=2">Export trades as CSV</a>' in html


async def test_the_section_says_what_an_export_is(client: AsyncClient) -> None:
    html = section((await client.get("/settings")).text, "data")
    said = text_of(html)
    for sentence in (
        "An export is one file, written as JSON, with what you made and set",
        "It holds no prices, no history and no exchange rates",
        "are left out unless you tick the box",
        "Access tokens, sign-ins and the password are never in an export",
        "neither is a key that is set where stocker is started",
        "They are written in the file as you typed them",
        "Download an export",
        "Export trades as CSV",
    ):
        assert sentence in said, sentence
    # A plain form, sent as a POST, as the backup's is.
    assert f'<form class="form" method="post" action="{EXPORT}"' in html
    assert html.count('type="checkbox" name="secrets" value="1"') == 2
    assert " checked" not in html
    assert f'href="{TRADES_CSV}"' in html
    # Nothing is unreadable, so nothing is said to be left out.
    assert "cannot be read" not in said


async def test_the_section_says_how_many_secrets_cannot_be_read(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings
) -> None:
    # Saved under a secret key that this stocker was not started with.
    other = settings.model_copy(update={"secret_key": "a made up phrase"})
    with db.begin() as session:
        for name in ("Home", "Phone"):
            session.add(
                Notifier(user_id=1, kind="webhook", name=name, address_sealed=seal(WEBHOOK, other))
            )
        provider_config.set_api_key(session, other, "made_up_main", SOURCE_VALUE, NOW)
    said = text_of(section((await client.get("/settings")).text, "data"))
    assert (
        "2 saved places for notifications were saved under another STOCKER_SECRET_KEY than "
        "this stocker was started with. They cannot be read, so their addresses are left out "
        "of an export."
    ) in said
    assert (
        "1 key of a data source was saved under another STOCKER_SECRET_KEY than this stocker "
        "was started with. It cannot be read, so it is left out of an export."
    ) in said
    # And the export is still made, without them.
    r = await client.post(EXPORT, data={"secrets": "1"})
    assert r.status_code == 200
    assert [set(one) for one in r.json()["notifiers"]] == [{"kind", "name", "enabled"}] * 2
    assert r.json()["provider_keys"] == {}
    assert b"fernet" not in r.content


# --- an export brought in ------------------------------------------------------------------

IMPORT = "/settings/import"
# Where the browser is sent once a file is in, to its section of the page. Nothing of
# the file is in it.
DONE = re.compile(r"/settings/import/done/[0-9a-f]{32}#data", re.ASCII)
NOT_KEPT = "This result is no longer kept. What was brought in is on the Holdings page."
EXPORT_PATH = "/settings/export"


@pytest.fixture
async def other(settings: Settings, tmp_path: Path) -> AsyncIterator[FastAPI]:
    """Another stocker, started, in a data folder of its own, with nothing in it."""
    empty = create_app(settings.model_copy(update={"data_dir": tmp_path / "other"}))
    async with empty.router.lifespan_context(empty):
        empty.state.clock = At(NOW)
        yield empty


async def _a_file(client: AsyncClient, db: sessionmaker[Session], settings: Settings) -> bytes:
    """What a stocker with H12, a followed alert and a saved place exports, with its secrets."""
    with db.begin() as session:
        isa = money_data.portfolio(session, "ISA")
        zzze = money_data.instrument(session, currency="EUR", ticker="ZZZE", mic="XETR")
        money_data.trade(session, isa, zzze, "buy", date(2026, 1, 5), 20, 50)
        money_data.trade(session, isa, zzze, "buy", date(2026, 2, 2), 20, 70)
        money_data.trade(session, isa, zzze, "sell", date(2026, 3, 2), 10, 80)
        # H13: 20% above the cost. Stored with a target that is not the one.
        alerts.create_alert(
            session, NewAlert(zzze.id, "pct_cost", "rises_to", Decimal(1), Decimal(20)), NOW
        )
        user_settings.set_display_currency(session, "EUR")
        session.add(
            Notifier(user_id=1, kind="webhook", name="Home", address_sealed=seal(WEBHOOK, settings))
        )
    r = await client.post(EXPORT_PATH, data={"secrets": "1"})
    assert r.status_code == 200
    return r.content


def _sent(body: bytes, name: str = "stocker-export.json") -> dict[str, tuple[str, bytes, str]]:
    return {"file": (name, body, "application/json")}


async def came_in(c: AsyncClient, file: bytes, headers: dict[str, str] | None = None) -> Response:
    """Bring a file in, and read the page the answer sends the browser to."""
    r = await c.post(IMPORT, files=_sent(file), headers=headers)
    assert r.status_code == 303, text_of(r.text)
    assert r.text == "" and DONE.fullmatch(r.headers["location"]) is not None
    return await c.get(r.headers["location"], headers=headers)


def _stored(app: FastAPI) -> dict[str, int]:
    with app.state.session_factory() as session:
        return {
            name: session.execute(text(f"SELECT count(*) FROM {name}")).scalar_one()
            for name in (
                "portfolios",
                "transactions",
                "alerts",
                "notifiers",
                "settings",
                "instruments",
                "notification_log",
            )
        }


async def test_an_export_is_brought_in_and_the_page_says_what_came_in(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings, other: FastAPI
) -> None:
    file = await _a_file(client, db, settings)
    reloads: list[int] = []
    reload = other.state.data.reload

    async def counted() -> None:
        reloads.append(1)
        await reload()

    other.state.data.reload = counted
    async with browser(other) as c:
        r = await came_in(c, file)
    assert r.status_code == 200
    said = text_of(section(r.text, "data"))
    for sentence in (
        "The file was brought in. Your settings are now the ones in it.",
        "1 portfolio came in.",
        "3 trades came in.",
        "1 alert came in.",
        "Your alerts came in paused. Switch on the ones you still want.",
        "1 saved place for notifications came in.",
    ):
        assert sentence in said, sentence
    assert "Nothing was brought in" not in said
    assert _stored(other) | {"settings": 0} == {
        "portfolios": 1,
        "transactions": 3,
        "alerts": 1,
        "notifiers": 1,
        "settings": 0,
        "instruments": 1,
        "notification_log": 0,
    }
    with other.state.session_factory() as session:
        assert user_settings.display_currency(session) == "EUR"
        alert = session.query(Alert).one()
        # Paused, never armed by coming in, and H13's target worked out from the trades
        # once the file was in: 1,900 for 30 shares, and 20% above that.
        assert (alert.status, alert.armed) == ("paused", True)
        assert (alert.threshold, alert.target_known) == (Decimal(76), True)
        place = session.query(Notifier).one()
        assert unseal(place.address_sealed, settings) == WEBHOOK
    # What came in with the sources is put in force, once.
    assert reloads == [1]
    # The address of the place is in the file, and nowhere in the answer.
    assert WEBHOOK not in r.text and "hooks.example.net" not in r.text


async def test_a_file_that_is_refused_is_said_with_its_place_and_brings_in_nothing(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings, other: FastAPI
) -> None:
    data = json.loads(await _a_file(client, db, settings))
    data["portfolios"][0]["trades"][2]["quantity"] = "41"
    before = _stored(other)
    async with browser(other) as c:
        r = await c.post(IMPORT, files=_sent(json.dumps(data).encode()))
        assert r.status_code == 422
        said = text_of(section(r.text, "data"))
        assert "Nothing was brought in." in said
        assert "This sells more than the portfolio holds of the stock on that day" in said
        assert "Where in the file: portfolios[0].trades[2].quantity." in said
        assert "came in." not in said
        assert _stored(other) == before
        assert WEBHOOK not in r.text

        # A float, which the reader never takes.
        data["portfolios"][0]["trades"][2]["quantity"] = 0.1
        r = await c.post(IMPORT, files=_sent(json.dumps(data).encode()))
        assert r.status_code == 422
        assert "portfolios[0].trades[2].quantity" in text_of(r.text)

        for body in (
            b"portfolio,symbol\r\nISA,XETR:ZZZE\r\n",
            b"\xff\xfe\x00",
            b"[]",
            b"{" * 200_000,
        ):
            r = await c.post(IMPORT, files=_sent(body))
            assert r.status_code == 422
            assert "Nothing was brought in." in text_of(section(r.text, "data"))
        assert _stored(other) == before


async def test_a_file_is_refused_by_a_stocker_that_has_something_in_it(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings, app: FastAPI
) -> None:
    file = await _a_file(client, db, settings)
    before = _stored(app)
    r = await client.post(IMPORT, files=_sent(file))
    assert r.status_code == 422
    said = text_of(section(r.text, "data"))
    assert (
        "This stocker already has a portfolio, ISA. A file comes only into a stocker "
        "with nothing in it: delete ISA on Holdings first."
    ) in said
    assert "Where in the file" not in said
    assert _stored(app) == before
    with db() as session:
        assert session.query(Transaction).count() == 3


async def test_a_secret_in_a_file_that_is_refused_is_not_sent_back(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings, other: FastAPI
) -> None:
    data = json.loads(await _a_file(client, db, settings))
    data["notifiers"][0]["address"] = "ftp://user:madeuppass@hooks.example.net/made-up"
    data["provider_keys"] = {"fake": SOURCE_VALUE}
    async with browser(other) as c:
        r = await c.post(IMPORT, files=_sent(json.dumps(data).encode()))
    assert r.status_code == 422
    assert "Where in the file: notifiers[0].address." in text_of(section(r.text, "data"))
    for secret in ("madeuppass", "hooks.example.net", SOURCE_VALUE):
        assert secret not in r.text
    assert _stored(other)["notifiers"] == 0


async def test_no_file_and_a_file_sent_as_text_are_said_and_not_echoed(
    client: AsyncClient,
) -> None:
    # The form with no file chosen, as a browser sends it.
    r = await client.post(IMPORT, files={"file": ("", b"", "application/octet-stream")})
    assert r.status_code == 422
    assert "Choose a file first: an export that stocker wrote." in text_of(section(r.text, "data"))
    # Ruling 170: what was sent where a file belongs is never repeated.
    r = await client.post(
        IMPORT, files={"other": ("x.json", b"{}", "application/json")}, data={"file": SOURCE_VALUE}
    )
    assert r.status_code == 422
    assert SOURCE_VALUE not in r.text
    r = await client.post(IMPORT, json={"file": SOURCE_VALUE})
    assert r.status_code in (400, 422)
    assert SOURCE_VALUE not in r.text


async def test_a_file_over_the_limit_is_refused_and_one_of_the_limit_is_read(
    client: AsyncClient, app: FastAPI
) -> None:
    # H8 and decision 15: 20 MB.
    assert uploads.MAX_JSON_BYTES == 20_971_520
    before = _stored(app)
    r = await client.post(IMPORT, files=_sent(b" " * uploads.MAX_JSON_BYTES))
    # Read, and then refused for what it is: no export.
    assert r.status_code == 422
    r = await client.post(IMPORT, files=_sent(b" " * (uploads.MAX_JSON_BYTES + 1)))
    assert r.status_code == 413
    said = text_of(section(r.text, "data"))
    assert "That file is too large: an export can be 20 MB at most. Nothing was brought in." in said
    assert _stored(app) == before


async def test_an_upload_is_judged_by_its_length_before_it_is_read(app: FastAPI) -> None:
    async def status(headers: dict[str, str]) -> int:
        sent: list[dict[str, object]] = []

        async def receive() -> dict[str, object]:
            raise AssertionError("the body was read")

        async def send(message: dict[str, object]) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": IMPORT,
            "raw_path": IMPORT.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()],
            "client": ("127.0.0.1", 50000),
            "server": ("localhost", 80),
        }
        await app(scope, receive, send)  # type: ignore[arg-type]
        start = next(one for one in sent if one["type"] == "http.response.start")
        assert isinstance(start["status"], int)
        return start["status"]

    same_site = {
        "Host": "localhost",
        "Origin": "http://localhost",
        "Content-Type": "multipart/form-data; boundary=made-up",
    }
    assert await status(same_site) == 411
    over = uploads.MAX_JSON_BYTES + uploads.FORM_ROOM + 1
    assert await status(same_site | {"Content-Length": str(over)}) == 413


async def test_a_file_cannot_be_brought_in_by_a_link_or_from_another_site(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings, other: FastAPI
) -> None:
    file = await _a_file(client, db, settings)
    before = _stored(other)
    async with browser(other) as c:
        r = await c.get(IMPORT)
        assert (r.status_code, r.headers["location"]) == (303, "/settings#data")
        r = await c.post(IMPORT, files=_sent(file), headers={"Origin": "http://evil.example"})
        assert r.status_code == 403
    assert _stored(other) == before


async def test_bringing_a_file_in_is_behind_the_password(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings, tmp_path: Path
) -> None:
    file = await _a_file(client, db, settings)
    locked = create_app(
        settings.model_copy(update={"password": "correct horse", "data_dir": tmp_path / "locked"})
    )
    async with locked.router.lifespan_context(locked), browser(locked) as c:
        r = await c.post(IMPORT, files=_sent(file))
        assert r.status_code == 401
        assert _stored(locked)["portfolios"] == 0
        signed_in = sign_in(locked)
        r = await c.post(IMPORT, files=_sent(file), headers=signed_in)
        assert r.status_code == 303
        assert _stored(locked)["portfolios"] == 1
        # What came in is said to someone signed in, and to no one else.
        where = r.headers["location"]
        r = await c.get(where)
        assert r.status_code == 303 and r.headers["location"].startswith("/login")
        r = await c.get(where, headers=signed_in)
        assert r.status_code == 200 and "3 trades came in." in text_of(r.text)


async def test_a_refresh_that_fails_does_not_fail_what_was_brought_in(
    client: AsyncClient,
    db: sessionmaker[Session],
    settings: Settings,
    other: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # R-T5b.
    file = await _a_file(client, db, settings)

    async def broken(_instrument_id: int | None = None) -> int:
        raise RuntimeError("made-up failure")

    monkeypatch.setattr(other.state.data.follow_targets, "refresh", broken)
    async with browser(other) as c:
        r = await came_in(c, file)
    assert r.status_code == 200
    assert "3 trades came in." in text_of(section(r.text, "data"))
    assert _stored(other)["transactions"] == 3


async def test_what_follows_a_file_brought_in_is_begun_and_not_waited_for(
    client: AsyncClient,
    db: sessionmaker[Session],
    settings: Settings,
    other: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ruling 147: ``after_import`` for the stocks of the file, in the background.
    file = await _a_file(client, db, settings)
    go = asyncio.Event()
    begun: list[set[int]] = []
    finished: list[int] = []

    async def slow(data: object, instrument_ids: Collection[int], *, rates: bool = True) -> None:
        assert data is other.state.data and rates
        begun.append(set(instrument_ids))
        await go.wait()
        finished.append(1)

    monkeypatch.setattr(after_trade, "after_import", slow)
    async with browser(other) as c:
        r = await c.post(IMPORT, files=_sent(file))
    assert r.status_code == 303
    await asyncio.sleep(0)
    with other.state.session_factory() as session:
        stocks = {row.id for row in session.query(Instrument)}
    # The page has answered, and what follows is under way for the one stock of the file.
    assert begun == [stocks] and len(stocks) == 1 and finished == []
    go.set()
    for _ in range(5):
        await asyncio.sleep(0)
    assert finished == [1]


async def test_a_file_that_is_refused_is_followed_by_nothing(
    other: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    begun: list[int] = []

    async def counted(*_: object, **__: object) -> None:
        begun.append(1)

    monkeypatch.setattr(after_trade, "after_import", counted)
    async with browser(other) as c:
        r = await c.post(IMPORT, files=_sent(b"{}"))
    assert r.status_code == 422
    await asyncio.sleep(0)
    assert begun == []


async def test_bringing_a_file_in_asks_no_source_for_anything(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings, other: FastAPI
) -> None:
    file = await _a_file(client, db, settings)
    fake = other.state.provider
    asked = len(fake.calls)
    async with browser(other) as c:
        assert (await came_in(c, file)).status_code == 200
    assert len(fake.calls) == asked


async def test_the_section_says_how_a_file_is_brought_in(client: AsyncClient) -> None:
    r = await client.get("/settings")
    part = section(r.text, "data")
    assert '<form class="form" id="bring-in" method="post" action="/settings/import#data"' in part
    assert 'enctype="multipart/form-data"' in part
    assert '<input class="input" id="import-file" type="file" name="file"' in part
    said = text_of(part)
    for sentence in (
        "An export can be brought into a stocker that has nothing in it yet: no "
        "portfolio, trade, watchlist, pinned stock or alert.",
        "It comes in whole or not at all",
        "No data source is asked for anything.",
        "Every alert comes in paused, for you to switch on the ones you still want.",
        "Your own table of exchanges (exchanges.toml) and what stocker is started with "
        "are not part of an export, and do not come in with it.",
        "A file of 20 MB at most.",
    ):
        assert sentence in said, sentence
    # Nothing is said of a file until one is sent.
    assert "came in." not in said and "Nothing was brought in" not in said


# --- what came in, read again ------------------------------------------------------------


async def test_a_json_import_answers_with_an_address_that_can_be_reloaded(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings, other: FastAPI
) -> None:
    # W-5.
    file = await _a_file(client, db, settings)
    async with browser(other) as c:
        r = await c.post(IMPORT, files=_sent(file))
        assert r.status_code == 303 and r.text == ""
        where = r.headers["location"]
        assert DONE.fullmatch(where) is not None
        stored = _stored(other)
        assert stored["transactions"] == 3
        for _time in range(2):
            r = await c.get(where)
            assert r.status_code == 200
            said = text_of(section(r.text, "data"))
            assert "The file was brought in." in said and "3 trades came in." in said
            assert "1 saved place for notifications came in." in said
            # The address of the place came in with the file, and is on no page.
            assert WEBHOOK not in r.text
        assert _stored(other) == stored
        # The same file sent again is refused: this stocker is no longer empty.
        assert (await c.post(IMPORT, files=_sent(file))).status_code == 422
        assert _stored(other) == stored


async def test_an_htmx_json_import_is_sent_to_the_result_address(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings, other: FastAPI
) -> None:
    # Ruling 206.
    file = await _a_file(client, db, settings)
    async with browser(other) as c:
        r = await c.post(IMPORT, files=_sent(file), headers={"HX-Request": "true"})
        assert r.status_code == 200 and r.content == b""
        assert "location" not in r.headers
        where = r.headers["HX-Redirect"]
        assert DONE.fullmatch(where) is not None
        assert _stored(other)["transactions"] == 3
        assert "3 trades came in." in text_of((await c.get(where)).text)


@pytest.mark.parametrize("result_id", ["0" * 32, "nothing", "A" * 32])
async def test_a_json_result_no_longer_kept_says_so(client: AsyncClient, result_id: str) -> None:
    r = await client.get(f"{IMPORT}/done/{result_id}")
    assert r.status_code == 200
    said = text_of(section(r.text, "data"))
    assert NOT_KEPT in said
    assert "came in." not in said and "Nothing was brought in" not in said


async def test_a_result_of_trades_is_not_shown_as_an_export(
    client: AsyncClient, app: FastAPI
) -> None:
    other_kind = app.state.results.keep(object())
    r = await client.get(f"{IMPORT}/done/{other_kind}")
    assert r.status_code == 200 and NOT_KEPT in text_of(section(r.text, "data"))


# --- commands on a page ------------------------------------------------------------------


def test_every_command_in_a_template_carries_a_note_for_translators() -> None:
    # W-7. A command in a translated string: only its made-up words are translated.
    note = "{# Translators: a command. Translate only FILE. #}"
    templates = Path(STATIC_DIR).parent / "templates"
    commands = []
    for template in sorted(templates.glob("*.html")):
        lines = template.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines):
            if re.search(r"<code>\s*{{\s*_\(", line) is None:
                continue
            commands.append((template.name, line.strip()))
            assert lines[number - 1].strip() == note, (template.name, number + 1)
    assert commands == [
        ("_settings_data.html", '<p><code>{{ _("stocker restore FILE") }}</code></p>')
    ]
