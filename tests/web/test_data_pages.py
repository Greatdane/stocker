"""The Your data section of Settings: a backup of the database, downloaded."""

import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.orm import Session, sessionmaker
from test_access_gate import At, browser, sign_in
from test_settings_pages import section, text_of

from stocker.config import Settings
from stocker.data_dir import ensure_data_dir
from stocker.db.models import Notifier, Setting
from stocker.main import create_app
from stocker.secrets import seal
from stocker.services import access, backup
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
