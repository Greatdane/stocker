"""A backup: a copy of the database made by SQLite, stripped of secrets, and vacuumed."""

import sqlite3
import stat
import threading
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.db.models import (
    Base,
    FundamentalsRow,
    Instrument,
    NotificationLog,
    Notifier,
    Portfolio,
    ProviderSetting,
    QuoteCache,
    Setting,
    Transaction,
)
from stocker.db.session import (
    DATABASE_FILE,
    LOCAL_USER_ID,
    ensure_local_user,
    make_engine,
    make_session_factory,
    run_migrations,
)
from stocker.secrets import seal
from stocker.services import access, backup, user_settings
from stocker.services.backup import BackupError, backup_name, write_backup

NOW = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)
# Made up, and plainly so: no service hands out an address or a key like these.
WEBHOOK = "https://hooks.example.net/T0ken"
SECOND_PLACE = "ntfy://example.net/made-up-topic"
SOURCE_KEY = "madeupmadeup5678"
STORED_HASH = "scrypt:16384:8:1:bWFkZXVwbWFkZXVw:bWFkZXVwbWFkZXVwbWFkZXVwbWFkZXVw"
# What a backup always empties: sign-ins, and two caches that are fetched again.
EMPTIED = {"sessions", "quotes_cache", "fundamentals"}


def _trade(session: Session, number: int) -> None:
    session.add(
        Transaction(
            user_id=LOCAL_USER_ID,
            portfolio_id=1,
            instrument_id=1,
            side="buy",
            trade_date=date(2026, 3, 1),
            quantity=Decimal(number),
            price=Decimal("69.36"),
            fee_currency="EUR",
            paid_currency="EUR",
            created_at=NOW,
        )
    )


def _fill(factory: sessionmaker[Session], settings: Settings) -> None:
    """H18: 3 trades, 2 saved places, 1 provider key, 1 token, 2 sign-ins, the stored hash."""
    with factory.begin() as session:
        ensure_local_user(session)
        session.add(
            Instrument(
                id=1,
                kind="share",
                ticker="VOW3.DE",
                name="Volkswagen AG",
                quote_currency="EUR",
                quote_unit_scale=1,
                created_at=NOW,
            )
        )
        session.add(Portfolio(id=1, user_id=LOCAL_USER_ID, name="ISA", created_at=NOW))
        session.flush()
        for number in (1, 2, 3):
            _trade(session, number)
        session.add(
            Notifier(
                id=1,
                user_id=LOCAL_USER_ID,
                kind="webhook",
                name="Home",
                address_sealed=seal(WEBHOOK, settings),
            )
        )
        session.add(
            Notifier(
                id=2,
                user_id=LOCAL_USER_ID,
                kind="apprise",
                name="Phone",
                address_sealed=seal(SECOND_PLACE, settings),
            )
        )
        session.flush()
        session.add(
            NotificationLog(
                sent_at=NOW,
                cause="target_reached",
                channel="webhook",
                title="Volkswagen AG reached €76.40",
                body="VOW3.DE rose to €76.40.",
                delivered=False,
                notifier_id=1,
                next_attempt_at=NOW,
            )
        )
        session.add(
            ProviderSetting(
                provider="made_up_main",
                api_key_sealed=seal(SOURCE_KEY, settings),
                capabilities=["quote"],
                updated_at=NOW,
            )
        )
        access.create_token(session, "Home script", NOW)
        access.start_session(session, NOW, 30)
        access.start_session(session, NOW, 30)
        session.add(Setting(user_id=LOCAL_USER_ID, key=access.HASH_KEY, value=STORED_HASH))
        user_settings.set_display_currency(session, "EUR")
        session.add(
            QuoteCache(
                instrument_id=1,
                price=Decimal("69.36"),
                currency="EUR",
                as_of=NOW,
                provider="made_up_main",
                fetched_at=NOW,
            )
        )
        session.add(
            FundamentalsRow(instrument_id=1, as_of=NOW, provider="made_up_main", fetched_at=NOW)
        )


@pytest.fixture
def filled(session_factory: sessionmaker[Session], settings: Settings) -> Engine:
    _fill(session_factory, settings)
    engine = session_factory.kw["bind"]
    assert isinstance(engine, Engine)
    return engine


def _rows(path: Path, sql: str) -> list[Any]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def _count(path: Path, table: str) -> int:
    count: int = _rows(path, f"SELECT count(*) FROM {table}")[0][0]
    return count


def _around(path: Path) -> set[str]:
    """The names of everything in the folder ``path`` is in."""
    return {one.name for one in path.parent.iterdir()}


def _live(settings: Settings) -> Path:
    return settings.data_dir / DATABASE_FILE


def test_what_a_backup_keeps_and_leaves_out(
    filled: Engine, settings: Settings, tmp_path: Path
) -> None:
    without = write_backup(filled, tmp_path / "without.db", with_secrets=False)
    with_ = write_backup(filled, tmp_path / "with.db", with_secrets=True)

    hash_row = f"SELECT count(*) FROM settings WHERE key = '{access.HASH_KEY}'"
    key = "SELECT api_key_sealed, capabilities FROM provider_settings"
    assert _count(without.path, "transactions") == 3
    assert _count(without.path, "notifiers") == 0
    assert _rows(without.path, key) == [(None, None)]
    assert _count(without.path, "api_tokens") == 0
    assert _count(without.path, "sessions") == 0
    assert _rows(without.path, hash_row) == [(0,)]
    assert (without.places_left_out, without.keys_left_out, without.tokens_left_out) == (2, 1, 1)
    assert without.with_secrets is False

    assert _count(with_.path, "transactions") == 3
    assert _count(with_.path, "notifiers") == 2
    assert _rows(with_.path, key) == _rows(_live(settings), key)
    assert _count(with_.path, "api_tokens") == 1
    assert _count(with_.path, "sessions") == 0
    assert _rows(with_.path, hash_row) == [(0,)]
    assert (with_.places_left_out, with_.keys_left_out, with_.tokens_left_out) == (0, 0, 0)
    assert with_.with_secrets is True

    for info in (without, with_):
        assert info.size == info.path.stat().st_size > 0
        assert (
            info.revision == _rows(_live(settings), "SELECT version_num FROM alembic_version")[0][0]
        )
        # Every other setting is still there.
        assert _rows(info.path, "SELECT count(*) FROM settings")[0][0] >= 1


def test_what_was_waiting_for_a_left_out_place_is_as_deleting_the_place_leaves_it(
    filled: Engine, tmp_path: Path
) -> None:
    info = write_backup(filled, tmp_path / "b.db", with_secrets=False)
    assert _rows(info.path, "SELECT notifier_id, delivered, title FROM notification_log") == [
        (None, 0, "Volkswagen AG reached €76.40")
    ]


def _holds(folder: Path, what: bytes) -> list[str]:
    """Every file under ``folder`` that has ``what`` in its bytes."""
    return [one.name for one in folder.rglob("*") if one.is_file() and what in one.read_bytes()]


def test_no_byte_of_a_left_out_address_is_in_the_file(filled: Engine, tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    info = write_backup(filled, out / "b.db", with_secrets=False)
    assert b"hooks.example.net/T0ken" not in info.path.read_bytes()
    # Nor in anything made beside it: no journal, no -wal, no temporary file.
    for secret in (b"hooks.example.net/T0ken", b"made-up-topic", SOURCE_KEY.encode()):
        assert _holds(out, secret) == []
    assert STORED_HASH.encode() not in info.path.read_bytes()
    # The same copy with secrets does hold it, so the search above can find one.
    kept = write_backup(filled, out / "kept.db", with_secrets=True)
    assert b"hooks.example.net/T0ken" in kept.path.read_bytes()


def test_no_byte_of_an_encrypted_address_is_in_the_file(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "sealed", provider="fake", scheduler_enabled=False, secret_key="k" * 40
    )
    engine = make_engine(settings)
    try:
        run_migrations(engine)
        factory = make_session_factory(engine)
        _fill(factory, settings)
        with factory() as session:
            sealed = [session.get_one(Notifier, 1).address_sealed]
            sealed.append(session.get_one(ProviderSetting, "made_up_main").api_key_sealed or "")
        out = tmp_path / "out"
        out.mkdir()
        write_backup(engine, out / "b.db", with_secrets=False)
    finally:
        engine.dispose()
    for text in sealed:
        assert text.startswith("fernet:")
        assert _holds(out, text.removeprefix("fernet:").encode()) == []


def test_the_stored_hash_and_the_sign_ins_are_left_out_even_with_secrets(
    filled: Engine, tmp_path: Path
) -> None:
    info = write_backup(filled, tmp_path / "b.db", with_secrets=True)
    assert _count(info.path, "sessions") == 0
    assert _rows(info.path, "SELECT key FROM settings") == [("display_currency",)]
    assert STORED_HASH.encode() not in info.path.read_bytes()
    with make_session_factory(filled)() as session:
        hashes = [row[0] for row in session.execute(SignInHashes)]
    assert len(hashes) == 2
    for one in hashes:
        assert one.encode() not in info.path.read_bytes()


SignInHashes = (
    Base.metadata.tables["sessions"]
    .select()
    .with_only_columns(Base.metadata.tables["sessions"].c.token_hash)
)


def test_every_other_table_is_row_for_row_the_same(
    filled: Engine, settings: Settings, tmp_path: Path
) -> None:
    info = write_backup(filled, tmp_path / "b.db", with_secrets=True)
    seen = 0
    for table in Base.metadata.sorted_tables:
        everything = f"SELECT * FROM {table.name} ORDER BY rowid"
        if table.name in EMPTIED:
            assert _count(_live(settings), table.name) > 0
            assert _count(info.path, table.name) == 0
            continue
        if table.name == "settings":
            everything = (
                f"SELECT * FROM settings WHERE key != '{access.HASH_KEY}' ORDER BY user_id, key"
            )
        live = _rows(_live(settings), everything)
        assert _rows(info.path, everything) == live, table.name
        seen += len(live)
    assert seen > 10
    # Nothing but what the models name is in either file.
    tables = "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    assert _rows(info.path, tables) == _rows(_live(settings), tables)


def test_a_backup_made_during_a_write_is_whole(
    filled: Engine, session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    stop = threading.Event()
    started = threading.Event()
    failed: list[BaseException] = []

    def write() -> None:
        number = 100
        try:
            while not stop.is_set() and number < 5000:
                with session_factory.begin() as session:
                    _trade(session, number)
                number += 1
                started.set()
        except BaseException as error:
            failed.append(error)
            started.set()

    writer = threading.Thread(target=write)
    writer.start()
    try:
        assert started.wait(10)
        made = [
            write_backup(filled, tmp_path / f"b{number}.db", with_secrets=False)
            for number in range(5)
        ]
    finally:
        stop.set()
        writer.join()
    assert failed == []
    with session_factory() as session:
        written = [
            str(row[0])
            for row in session.execute(Transaction.__table__.select().order_by("id")).all()
        ]
    assert len(written) > 3
    for info in made:
        assert _rows(info.path, "PRAGMA integrity_check") == [("ok",)]
        assert _rows(info.path, "PRAGMA foreign_key_check") == []
        ids = _rows(info.path, "SELECT id FROM transactions ORDER BY id")
        copied = [str(row[0]) for row in ids]
        # Every trade written before the copy and none after: a prefix, with no gap.
        assert len(copied) >= 3
        assert copied == written[: len(copied)]


def test_the_live_database_is_not_changed_by_a_backup(
    filled: Engine, settings: Settings, tmp_path: Path
) -> None:
    def everything() -> dict[str, list[Any]]:
        with filled.connect() as connection:
            return {
                table.name: [tuple(row) for row in connection.execute(table.select()).all()]
                for table in Base.metadata.sorted_tables
            }

    before = everything()
    main_before = _live(settings).read_bytes()
    write_backup(filled, tmp_path / "a.db", with_secrets=False)
    write_backup(filled, tmp_path / "b.db", with_secrets=True)
    assert everything() == before
    assert _live(settings).read_bytes() == main_before
    with filled.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
    assert len(before["notifiers"]) == 2
    assert len(before["sessions"]) == 2


def test_the_file_is_private_and_alone(filled: Engine, tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    for name, with_secrets in (("a.db", False), ("b.db", True)):
        info = write_backup(filled, out / name, with_secrets=with_secrets)
        assert stat.S_IMODE(info.path.stat().st_mode) == 0o600
        assert _rows(info.path, "PRAGMA journal_mode") == [("delete",)]
    assert _around(out / "a.db") == {"a.db", "b.db"}
    # Opening it makes nothing beside it either: it is not in WAL mode.
    connection = sqlite3.connect(out / "a.db")
    connection.execute("SELECT count(*) FROM transactions").fetchall()
    assert _around(out / "a.db") == {"a.db", "b.db"}
    connection.close()


def test_a_backup_is_never_written_over_a_file_that_is_there(
    filled: Engine, tmp_path: Path
) -> None:
    there = tmp_path / "there.db"
    there.write_bytes(b"mine")
    with pytest.raises(BackupError) as refused:
        write_backup(filled, there, with_secrets=False)
    assert refused.value.message
    assert there.read_bytes() == b"mine"


def test_a_copy_that_fails_its_check_is_removed(
    filled: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(backup, "_checked", lambda connection: False)
    dest = tmp_path / "out" / "b.db"
    dest.parent.mkdir()
    with pytest.raises(BackupError):
        write_backup(filled, dest, with_secrets=True)
    assert _around(dest) == set()


def test_a_database_that_cannot_be_copied_leaves_no_file_and_repeats_nothing(
    engine: Engine, tmp_path: Path
) -> None:
    # No migration has run: there is no table to strip.
    dest = tmp_path / "out" / "b.db"
    dest.parent.mkdir()
    with pytest.raises(BackupError) as refused:
        write_backup(engine, dest, with_secrets=False)
    assert "sessions" not in refused.value.message
    assert _around(dest) == set()


def test_the_names() -> None:
    assert backup_name(NOW, with_secrets=False) == "stocker-backup-2026-03-04-1440.db"
    assert backup_name(NOW, with_secrets=True) == "stocker-backup-with-secrets-2026-03-04-1440.db"


def test_what_is_left_in_the_scratch_folder_is_removed(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    # Nothing there: nothing to do, and no folder is made for it.
    assert backup.clear_scratch(data_dir) == 0
    scratch = backup.scratch_dir(data_dir)
    assert stat.S_IMODE(scratch.stat().st_mode) == 0o700
    first = backup.scratch_file(data_dir)
    second = backup.scratch_file(data_dir)
    assert first != second
    assert first.parent == scratch
    first.write_bytes(b"left")
    (scratch / (first.name + "-journal")).write_bytes(b"left")
    assert backup.clear_scratch(data_dir) == 2
    assert list(scratch.iterdir()) == []


def test_a_database_that_nobody_has_open_is_backed_up_too(
    filled: Engine, settings: Settings, tmp_path: Path
) -> None:
    # As for a command run while no stocker serves: no -wal and no -shm are there.
    filled.dispose()
    assert _around(_live(settings)) == {DATABASE_FILE}
    before = _live(settings).read_bytes()
    info = write_backup(filled, tmp_path / "b.db", with_secrets=False)
    assert _count(info.path, "transactions") == 3
    assert _live(settings).read_bytes() == before
    # A connection that only reads cannot take away the -wal it had to make. It is
    # empty: nothing was written to the database, beside it or in it.
    wal = _live(settings).with_name(DATABASE_FILE + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0


def test_only_what_stocker_made_is_removed_from_the_scratch_folder(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    scratch = backup.scratch_dir(data_dir)
    own = backup.scratch_file(data_dir)
    stockers = [own.name, *(own.name + suffix for suffix in ("-journal", "-wal", "-shm"))]
    # A person's own files, one of them named almost as stocker names its own.
    theirs = [
        "mine.db",
        "stocker-backup-2026-03-04-1440.db",
        "notes.txt",
        "x" + own.name,
        own.name + ".bak",
        own.name[:-3] + "0.db",
    ]
    for name in (*stockers, *theirs):
        (scratch / name).write_bytes(b"here")
    (scratch / "kept").mkdir()

    assert backup.clear_scratch(data_dir, older_than_seconds=-1) == 4
    assert sorted(one.name for one in scratch.iterdir()) == sorted([*theirs, "kept"])
    assert backup.clear_scratch(data_dir) == 0
    for name in theirs:
        assert (scratch / name).read_bytes() == b"here"


def test_a_backup_is_not_saved_into_the_folder_stocker_clears(
    filled: Engine, settings: Settings
) -> None:
    scratch = backup.scratch_dir(settings.data_dir)
    (scratch / "deeper").mkdir()
    for dest in (
        scratch / "mine.db",
        scratch / "deeper" / "mine.db",
        settings.data_dir / "." / backup.SCRATCH / "mine.db",
    ):
        with pytest.raises(BackupError) as refused:
            backup.save_backup(filled, settings.data_dir, dest, with_secrets=False)
        assert "stocker clears that folder out" in refused.value.message
        assert not dest.exists()
    assert [one.name for one in scratch.iterdir()] == ["deeper"]
    # Beside it is fine.
    info = backup.save_backup(
        filled, settings.data_dir, settings.data_dir / "mine.db", with_secrets=False
    )
    assert _count(info.path, "transactions") == 3
    assert stat.S_IMODE(info.path.stat().st_mode) == 0o600
    assert info.size == info.path.stat().st_size


def test_a_file_that_appears_while_the_backup_is_made_is_left_untouched(
    filled: Engine, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "mine.db"
    make = backup.write_backup

    def make_then_someone_writes(*args: Any, **kwargs: Any) -> backup.BackupInfo:
        # After ``save_backup`` looked and found nothing there, before it writes.
        info = make(*args, **kwargs)
        dest.write_bytes(b"theirs")
        return info

    monkeypatch.setattr(backup, "write_backup", make_then_someone_writes)
    with pytest.raises(BackupError) as refused:
        backup.save_backup(filled, settings.data_dir, dest, with_secrets=False)
    assert refused.value.message == f"There is already a file at {dest}. Nothing was written."
    assert dest.read_bytes() == b"theirs"
    assert list(backup.scratch_dir(settings.data_dir).iterdir()) == []


def test_a_backup_that_cannot_be_copied_out_leaves_nothing(
    filled: Engine, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("no room, and a path that is not repeated")

    monkeypatch.setattr(backup.shutil, "copyfileobj", fail)
    dest = tmp_path / "out" / "mine.db"
    dest.parent.mkdir()
    with pytest.raises(BackupError) as refused:
        backup.save_backup(filled, settings.data_dir, dest, with_secrets=False)
    assert "no room" not in refused.value.message and "OSError" in refused.value.message
    assert list(dest.parent.iterdir()) == []
    assert list(backup.scratch_dir(settings.data_dir).iterdir()) == []
