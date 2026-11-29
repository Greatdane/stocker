"""The Your data section of Settings: a backup of the database, downloaded, and what a
person made taken out as JSON and CSV."""

import json
import logging
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import money_data
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker
from test_access_gate import At, browser, sign_in
from test_settings_pages import section, text_of

from stocker.config import Settings
from stocker.data_dir import ensure_data_dir
from stocker.db.models import Notifier, Setting
from stocker.main import create_app
from stocker.secrets import seal
from stocker.services import access, backup, provider_config
from stocker.services.backup import BackupError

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
