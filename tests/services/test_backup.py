"""A backup: a copy of the database made by SQLite, stripped of secrets, and vacuumed."""

import sqlite3
import stat
import threading
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.db.models import (
    ApiToken,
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
from stocker.main import create_app
from stocker.scheduler.runner import AlreadyRunning, SchedulerLock
from stocker.secrets import seal
from stocker.services import access, backup, user_settings
from stocker.services.backup import BackupError, backup_name, write_backup
from stocker.services.outbox import claim_due, deliver_due_once, saved_notifiers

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


def _more_in_the_log(factory: sessionmaker[Session]) -> None:
    """Beside the one not tried yet: one that failed and waits, one that arrived, and
    one that was given up before."""
    with factory.begin() as session:
        for title, delivered, attempts, error, due in (
            ("Failed and waiting", False, 2, "ConnectError", NOW),
            ("Arrived", True, 1, None, None),
            ("Given up before", False, 6, "ConnectError", None),
        ):
            session.add(
                NotificationLog(
                    sent_at=NOW,
                    cause="target_reached",
                    channel="webhook",
                    title=title,
                    body="VOW3.DE rose to €76.40.",
                    delivered=delivered,
                    notifier_id=1,
                    attempts=attempts,
                    error=error,
                    next_attempt_at=due,
                )
            )


LOG = "SELECT title, delivered, attempts, error, next_attempt_at FROM notification_log ORDER BY id"


@pytest.mark.parametrize("with_secrets", [False, True])
def test_what_was_waiting_to_be_sent_is_given_up_in_a_backup_and_not_deleted(
    filled: Engine,
    session_factory: sessionmaker[Session],
    settings: Settings,
    tmp_path: Path,
    with_secrets: bool,
) -> None:
    # Ruling 188: a restore, days later, sends nothing that waited when the backup was made.
    _more_in_the_log(session_factory)
    live = _rows(_live(settings), LOG)

    info = write_backup(filled, tmp_path / "b.db", with_secrets=with_secrets)

    assert _rows(info.path, LOG) == [
        ("Volkswagen AG reached €76.40", 0, 0, backup.NOT_SENT, None),
        ("Failed and waiting", 0, 2, backup.NOT_SENT, None),
        ("Arrived", 1, 1, None, None),
        ("Given up before", 0, 6, "ConnectError", None),
    ]
    assert backup.NOT_SENT == (
        "It was still waiting to be sent when the backup was made, and nothing that "
        "waited then is sent from a backup."
    )
    assert _count(info.path, "notification_log WHERE next_attempt_at IS NOT NULL") == 0
    # The stocker that runs still sends its own.
    assert _rows(_live(settings), LOG) == live
    assert _count(_live(settings), "notification_log WHERE next_attempt_at IS NOT NULL") == 2


@pytest.mark.parametrize("with_secrets", [False, True])
def test_a_restored_backup_has_no_row_due_to_send(
    filled: Engine,
    session_factory: sessionmaker[Session],
    settings: Settings,
    tmp_path: Path,
    with_secrets: bool,
) -> None:
    _more_in_the_log(session_factory)
    source = _a_backup(filled, tmp_path, with_secrets=with_secrets)
    backup.restore_backup(settings, source, NOW)

    engine = make_engine(settings)
    try:
        long_after = datetime(2027, 3, 4, 14, 40, tzinfo=UTC)
        assert claim_due(make_session_factory(engine), long_after, None) == []
    finally:
        engine.dispose()
    assert _count(_live(settings), "notification_log") == 4
    # With its secrets the place is still there to send to, and still nothing is sent.
    assert _count(_live(settings), "notifiers") == (2 if with_secrets else 0)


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
        if table.name == "notification_log":
            # What was waiting to be sent is given up in a backup: all but those two.
            kept = ", ".join(
                column.name
                for column in table.columns
                if column.name not in ("error", "next_attempt_at")
            )
            everything = f"SELECT {kept} FROM notification_log ORDER BY rowid"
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


# --- restoring ------------------------------------------------------------------------------

KEPT = "stocker.db.before-restore-20260304-144000"


def _a_backup(filled: Engine, tmp_path: Path, *, with_secrets: bool = False) -> Path:
    """A backup of H18's database, and nobody left with the database open."""
    source = write_backup(filled, tmp_path / "b.db", with_secrets=with_secrets).path
    filled.dispose()
    return source


def _one_more_trade(session_factory: sessionmaker[Session]) -> None:
    with session_factory.begin() as session:
        _trade(session, 4)


def _nothing_of_a_restore(settings: Settings) -> bool:
    """Nothing a restore makes is in the data folder: no kept database, no half-made one."""
    names = {one.name for one in settings.data_dir.iterdir()}
    return not any("restor" in name for name in names)


def test_restoring_brings_the_backup_back_and_keeps_what_it_replaced(
    filled: Engine, session_factory: sessionmaker[Session], settings: Settings, tmp_path: Path
) -> None:
    source = _a_backup(filled, tmp_path)
    _one_more_trade(session_factory)
    filled.dispose()
    backup_bytes = source.read_bytes()

    kept = backup.restore_backup(settings, source, NOW)

    assert kept == settings.data_dir / KEPT  # H19
    live = _live(settings)
    # Nothing SQLite could replay over the new file is beside it.
    for suffix in ("-wal", "-shm", "-journal"):
        assert not live.with_name(live.name + suffix).exists()
        assert not kept.with_name(kept.name + suffix).exists()
    assert stat.S_IMODE(live.stat().st_mode) == 0o600
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    # The backup itself is as it was.
    assert source.read_bytes() == backup_bytes
    # Both open: the new one the way stocker opens it, the kept one as a plain file.
    engine = make_engine(settings)
    try:
        run_migrations(engine)
        with make_session_factory(engine)() as session:
            quantities = session.scalars(
                Transaction.__table__.select().with_only_columns(Transaction.quantity)
            ).all()
            assert sorted(quantities) == [Decimal(1), Decimal(2), Decimal(3)]
            assert user_settings.display_currency(session) == "EUR"
    finally:
        engine.dispose()
    assert _rows(kept, "PRAGMA integrity_check") == [("ok",)]
    assert _count(kept, "transactions") == 4
    assert _count(kept, "notifiers") == 2
    # The lock was given back.
    lock = SchedulerLock(settings.data_dir)
    lock.acquire()
    lock.release()
    assert [one.name for one in settings.data_dir.iterdir() if "restoring" in one.name] == []


def test_restoring_an_older_revision_migrates_it(settings: Settings, tmp_path: Path) -> None:
    old = Settings(data_dir=tmp_path / "old", provider="fake", scheduler_enabled=False)
    engine = make_engine(old)
    try:
        run_migrations(engine, "0007")
        with make_session_factory(engine).begin() as session:
            ensure_local_user(session)
            session.add(Portfolio(id=1, user_id=LOCAL_USER_ID, name="ISA", created_at=NOW))
    finally:
        engine.dispose()
    source = old.data_dir / DATABASE_FILE
    tables = "SELECT name FROM sqlite_master WHERE type = 'table'"
    assert ("sessions",) not in _rows(source, tables)

    assert backup.restore_backup(settings, source, NOW) is None

    live = _live(settings)
    assert _rows(live, "SELECT version_num FROM alembic_version") == [("0008",)]
    assert ("sessions",) in _rows(live, tables)
    assert _rows(live, "SELECT name FROM portfolios") == [("ISA",)]
    # The file restored from was only read.
    assert _rows(source, "SELECT version_num FROM alembic_version") == [("0007",)]


def test_restoring_a_file_from_a_newer_stocker_is_refused(
    filled: Engine, settings: Settings, tmp_path: Path
) -> None:
    source = _a_backup(filled, tmp_path)
    connection = sqlite3.connect(source)
    connection.execute("UPDATE alembic_version SET version_num = '9999'")
    connection.commit()
    connection.close()
    before = _live(settings).read_bytes()

    with pytest.raises(BackupError) as refused:
        backup.restore_backup(settings, source, NOW)

    assert "This backup was made by a newer stocker." in refused.value.message
    assert _live(settings).read_bytes() == before  # byte for byte
    assert _nothing_of_a_restore(settings)
    assert _count(_live(settings), "transactions") == 3


@pytest.mark.parametrize(
    "what",
    [
        "text",
        "empty",
        "sqlite_without_stocker",
        "truncated",
        "no_revision",
        "missing",
        "a_folder",
        "the_database_itself",
    ],
)
def test_restoring_what_is_no_backup_is_refused_and_changes_nothing(
    filled: Engine, settings: Settings, tmp_path: Path, what: str
) -> None:
    good = _a_backup(filled, tmp_path)
    source = tmp_path / "given.db"
    if what == "text":
        source.write_text("ticker,quantity\nVOW3.DE,3\n" * 400)
    elif what == "empty":
        source.write_bytes(b"")
    elif what == "sqlite_without_stocker":
        connection = sqlite3.connect(source)
        connection.execute("CREATE TABLE notes (said TEXT)")
        connection.commit()
        connection.close()
    elif what == "truncated":
        whole = good.read_bytes()
        source.write_bytes(whole[: len(whole) // 2])
    elif what == "no_revision":
        source.write_bytes(good.read_bytes())
        connection = sqlite3.connect(source)
        connection.execute("DELETE FROM alembic_version")
        connection.commit()
        connection.close()
    elif what == "a_folder":
        source.mkdir()
    elif what == "the_database_itself":
        source = _live(settings)
    before = _live(settings).read_bytes()

    with pytest.raises(BackupError) as refused:
        backup.restore_backup(settings, source, NOW)

    assert refused.value.message
    assert "Nothing was changed." in refused.value.message
    assert _live(settings).read_bytes() == before
    assert _nothing_of_a_restore(settings)
    assert _count(_live(settings), "transactions") == 3


def test_restoring_while_stocker_runs_is_refused(
    filled: Engine, settings: Settings, tmp_path: Path
) -> None:
    source = _a_backup(filled, tmp_path)
    before = _live(settings).read_bytes()
    running = SchedulerLock(settings.data_dir)
    running.acquire()
    try:
        with pytest.raises(BackupError) as refused:
            backup.restore_backup(settings, source, NOW)
    finally:
        running.release()
    assert "Stop stocker first." in refused.value.message
    assert _live(settings).read_bytes() == before
    assert _nothing_of_a_restore(settings)


def test_restoring_while_a_stocker_without_a_scheduler_has_the_database_open_is_refused(
    filled: Engine, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One that serves pages with its scheduler off holds no lock, but has the file open.
    monkeypatch.setattr(backup, "_BUSY_SECONDS", 0.1)
    source = _a_backup(filled, tmp_path)
    with filled.connect() as serving:
        assert serving.exec_driver_sql("SELECT count(*) FROM transactions").scalar_one() == 3
        with pytest.raises(BackupError) as refused:
            backup.restore_backup(settings, source, NOW)
        assert "Stop stocker first." in refused.value.message
        assert _nothing_of_a_restore(settings)
        # It goes on as it was.
        serving.exec_driver_sql("DELETE FROM transactions WHERE quantity = 3")
        serving.commit()
    filled.dispose()
    assert _count(_live(settings), "transactions") == 2
    # And with it stopped, the restore goes through.
    assert backup.restore_backup(settings, source, NOW) == settings.data_dir / KEPT
    assert _count(_live(settings), "transactions") == 3


def test_a_restore_holds_the_lock_so_no_scheduler_starts_meanwhile(
    filled: Engine, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _a_backup(filled, tmp_path)
    seen: list[str] = []
    migrate = backup.run_migrations

    def meanwhile(engine: Engine, revision: str = "head") -> None:
        try:
            SchedulerLock(settings.data_dir).acquire()
        except AlreadyRunning:
            seen.append("held")
        migrate(engine, revision)

    monkeypatch.setattr(backup, "run_migrations", meanwhile)
    backup.restore_backup(settings, source, NOW)
    assert seen == ["held"]


def _left_by_a_crash(running: Settings, folder: Path) -> Path:
    """A byte copy of a database and the -wal beside it, as a stocker that was killed
    leaves them: the newest rows are in the -wal alone. Returns the copy's main file."""
    engine = make_engine(running)
    try:
        run_migrations(engine)
        factory = make_session_factory(engine)
        _fill(factory, running)
        with engine.connect() as held:
            # Everything so far goes into the main file, and what follows stays out of it.
            held.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
            held.exec_driver_sql("PRAGMA wal_autocheckpoint=0")
            held.exec_driver_sql(
                "INSERT INTO portfolios (user_id, name, created_at) "
                "VALUES (1, 'Only in the WAL', '2026-03-04 14:40:00')"
            )
            held.commit()
            folder.mkdir(parents=True, exist_ok=True)
            main = running.data_dir / DATABASE_FILE
            copy = folder / DATABASE_FILE
            copy.write_bytes(main.read_bytes())
            wal = main.with_name(main.name + "-wal")
            assert wal.stat().st_size > 0
            copy.with_name(copy.name + "-wal").write_bytes(wal.read_bytes())
    finally:
        engine.dispose()
    return copy


def test_a_backup_whose_wal_is_beside_it_is_restored_whole(
    settings: Settings, tmp_path: Path
) -> None:
    running = Settings(data_dir=tmp_path / "running", provider="fake", scheduler_enabled=False)
    source = _left_by_a_crash(running, tmp_path / "given")
    # The main file alone does not have the row: a byte copy of it would lose it.
    alone = tmp_path / "alone.db"
    alone.write_bytes(source.read_bytes())
    assert _rows(alone, "SELECT name FROM portfolios ORDER BY id") == [("ISA",)]

    assert backup.restore_backup(settings, source, NOW) is None

    names = _rows(_live(settings), "SELECT name FROM portfolios ORDER BY id")
    assert names == [("ISA",), ("Only in the WAL",)]
    assert _count(_live(settings), "transactions") == 3


def test_what_a_killed_stocker_left_in_its_wal_is_kept_and_not_replayed_over_the_restore(
    filled: Engine, settings: Settings, tmp_path: Path
) -> None:
    source = _a_backup(filled, tmp_path)
    # The live database is swapped for one a kill left: rows in a -wal beside it.
    running = Settings(data_dir=tmp_path / "running", provider="fake", scheduler_enabled=False)
    crashed = _left_by_a_crash(running, tmp_path / "crashed")
    live = _live(settings)
    live.write_bytes(crashed.read_bytes())
    wal = live.with_name(live.name + "-wal")
    wal.write_bytes(crashed.with_name(crashed.name + "-wal").read_bytes())

    kept = backup.restore_backup(settings, source, NOW)

    assert kept is not None
    assert not wal.exists() and not live.with_name(live.name + "-shm").exists()
    # What the old -wal held is in the kept file, and not in the restored one.
    assert _rows(kept, "SELECT name FROM portfolios ORDER BY id") == [
        ("ISA",),
        ("Only in the WAL",),
    ]
    engine = make_engine(settings)
    try:
        with engine.connect() as connection:
            names = connection.exec_driver_sql("SELECT name FROM portfolios ORDER BY id").all()
            assert [tuple(row) for row in names] == [("ISA",)]
            assert connection.exec_driver_sql("PRAGMA integrity_check").all() == [("ok",)]
    finally:
        engine.dispose()


def test_an_empty_wal_left_beside_the_database_is_no_trouble(
    filled: Engine, settings: Settings, tmp_path: Path
) -> None:
    source = _a_backup(filled, tmp_path)
    # What a command that only read the database leaves when no stocker runs.
    live = _live(settings)
    write_backup(filled, tmp_path / "another.db", with_secrets=False)
    filled.dispose()
    live.with_name(live.name + "-wal").touch()
    live.with_name(live.name + "-shm").touch()

    kept = backup.restore_backup(settings, source, NOW)

    assert kept is not None and _count(kept, "transactions") == 3
    assert _around(live) >= {DATABASE_FILE, KEPT}
    assert not {DATABASE_FILE + "-wal", DATABASE_FILE + "-shm"} & _around(live)


def test_a_database_that_cannot_be_read_is_kept_as_it_is_and_replaced(
    settings: Settings, filled: Engine, tmp_path: Path
) -> None:
    source = _a_backup(filled, tmp_path)
    live = _live(settings)
    broken = b"this was a database once\n" * 300
    live.write_bytes(broken)
    live.with_name(live.name + "-wal").write_bytes(b"and this was beside it")

    kept = backup.restore_backup(settings, source, NOW)

    assert kept is not None and kept.read_bytes() == broken
    assert kept.with_name(kept.name + "-wal").read_bytes() == b"and this was beside it"
    assert not live.with_name(live.name + "-wal").exists()
    assert _count(live, "transactions") == 3
    assert _rows(live, "PRAGMA integrity_check") == [("ok",)]


def test_restoring_into_a_folder_with_no_database_keeps_nothing(
    filled: Engine, tmp_path: Path
) -> None:
    source = _a_backup(filled, tmp_path)
    empty = Settings(data_dir=tmp_path / "third", provider="fake", scheduler_enabled=False)

    assert backup.restore_backup(empty, source, NOW) is None

    live = empty.data_dir / DATABASE_FILE
    assert _count(live, "transactions") == 3
    assert stat.S_IMODE(live.stat().st_mode) == 0o600
    assert stat.S_IMODE(empty.data_dir.stat().st_mode) == 0o700
    assert {one.name for one in empty.data_dir.iterdir()} == {DATABASE_FILE, "scheduler.lock"}


@pytest.mark.parametrize(
    "fails", ["the_migrations", "the_swap", "the_swap_after_a_move", "the_keeping"]
)
def test_a_restore_that_fails_leaves_the_database_as_it_was(
    filled: Engine,
    session_factory: sessionmaker[Session],
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fails: str,
) -> None:
    source = _a_backup(filled, tmp_path)
    _one_more_trade(session_factory)
    filled.dispose()
    before = _live(settings).read_bytes()

    def broken(*_args: object, **_kwargs: object) -> None:
        raise OSError("No space left on device: /made/up/path")

    if fails == "the_migrations":
        monkeypatch.setattr(backup, "run_migrations", broken)
    elif fails == "the_swap":
        monkeypatch.setattr(backup.os, "replace", broken)
    elif fails == "the_swap_after_a_move":
        monkeypatch.setattr(backup.os, "link", broken)
        monkeypatch.setattr(backup.os, "replace", broken)
    else:
        monkeypatch.setattr(backup.os, "link", broken)
        monkeypatch.setattr(backup.os, "rename", broken)

    with pytest.raises(BackupError) as refused:
        backup.restore_backup(settings, source, NOW)
    monkeypatch.undo()

    assert "Nothing was changed." in refused.value.message
    assert "/made/up/path" not in refused.value.message
    assert _nothing_of_a_restore(settings)
    live = _live(settings)
    assert _rows(live, "PRAGMA integrity_check") == [("ok",)]
    assert _count(live, "transactions") == 4
    assert _count(live, "notifiers") == 2
    if fails == "the_migrations":
        # Nothing had been touched yet: byte for byte.
        assert live.read_bytes() == before
    # And it can be tried again.
    assert backup.restore_backup(settings, source, NOW) == settings.data_dir / KEPT
    assert _count(live, "transactions") == 3


def test_a_restore_where_files_cannot_be_linked_moves_the_old_database_instead(
    filled: Engine,
    session_factory: sessionmaker[Session],
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _a_backup(filled, tmp_path)
    _one_more_trade(session_factory)
    filled.dispose()

    def unsupported(*_args: object, **_kwargs: object) -> None:
        raise OSError("Operation not supported")

    monkeypatch.setattr(backup.os, "link", unsupported)
    kept = backup.restore_backup(settings, source, NOW)
    assert kept == settings.data_dir / KEPT
    assert _count(kept, "transactions") == 4
    assert _count(_live(settings), "transactions") == 3


def test_a_kept_database_is_never_written_over(
    filled: Engine, settings: Settings, tmp_path: Path
) -> None:
    source = _a_backup(filled, tmp_path)
    earlier = settings.data_dir / KEPT
    earlier.write_bytes(b"kept by a restore in the same second")
    before = _live(settings).read_bytes()

    with pytest.raises(BackupError) as refused:
        backup.restore_backup(settings, source, NOW)

    assert "Nothing was changed." in refused.value.message
    assert earlier.read_bytes() == b"kept by a restore in the same second"
    assert _live(settings).read_bytes() == before


def test_what_a_restore_that_was_killed_left_half_made_is_cleared_by_the_next(
    filled: Engine, settings: Settings, tmp_path: Path
) -> None:
    source = _a_backup(filled, tmp_path)
    half = settings.data_dir / backup.RESTORING
    half.write_bytes(b"half a database")
    half.with_name(half.name + "-journal").write_bytes(b"and its journal")

    assert backup.restore_backup(settings, source, NOW) == settings.data_dir / KEPT

    assert not half.exists() and not half.with_name(half.name + "-journal").exists()
    assert _count(_live(settings), "transactions") == 3


async def test_a_stocker_restored_without_its_secrets_starts_and_sends_nothing(
    filled: Engine, settings: Settings, tmp_path: Path
) -> None:
    source = _a_backup(filled, tmp_path)
    backup.restore_backup(settings, source, NOW)

    protected = settings.model_copy(update={"password": "a made-up password"})
    app = create_app(protected)
    async with app.router.lifespan_context(app):
        factory = app.state.session_factory
        with factory() as session:
            # No backup holds the hash: the start stores it again from the environment.
            stored = session.get(Setting, (LOCAL_USER_ID, access.HASH_KEY))
            assert stored is not None
            assert access.password_matches("a made-up password", stored.value)
        # What was waiting for a place that was left out goes nowhere, and nothing breaks.
        async with httpx.AsyncClient() as http:
            sent = await deliver_due_once(
                factory,
                protected,
                app.state.clock,
                resolve=saved_notifiers(factory, protected, http),
            )
        assert sent.delivered == 0 and sent.failed == 0
    assert _count(_live(settings), "notifiers") == 0
    waiting = _rows(_live(settings), "SELECT notifier_id, delivered FROM notification_log")
    assert [row[0] for row in waiting] == [None]


def test_a_wal_beside_a_database_that_is_not_in_wal_mode_is_not_left_for_the_new_one(
    filled: Engine, settings: Settings, tmp_path: Path
) -> None:
    source = _a_backup(filled, tmp_path)
    # A database a restore put there and no stocker has opened since is one plain file.
    backup.restore_backup(settings, source, NOW)
    live = _live(settings)
    assert _rows(live, "PRAGMA journal_mode") == [("delete",)]
    stale = live.with_name(live.name + "-wal")
    stale.write_bytes(b"left from before")

    later = datetime(2026, 3, 4, 14, 41, tzinfo=UTC)
    kept = backup.restore_backup(settings, source, later)

    assert kept == settings.data_dir / "stocker.db.before-restore-20260304-144100"
    assert not stale.exists()
    assert _count(live, "transactions") == 3


# --- what a restore brought back ------------------------------------------------------------

# Made up: what a stored token's SHA-256 looks like, and no more.
FIRST_STORED = "a" * 64
SECOND_STORED = "b" * 64


def _two_tokens(factory: sessionmaker[Session]) -> None:
    """J5: ``phone`` (ends AAAA) and ``script`` (ends BBBB), and no other. ``script`` was
    stored first and made later, so the order read is that of the making."""
    with factory.begin() as session:
        session.query(ApiToken).delete()
        session.add(
            ApiToken(
                id=1,
                user_id=LOCAL_USER_ID,
                name="script",
                token_hash=SECOND_STORED,
                hint="BBBB",
                created_at=datetime(2026, 3, 2, tzinfo=UTC),
                last_used_at=None,
            )
        )
        session.add(
            ApiToken(
                id=2,
                user_id=LOCAL_USER_ID,
                name="phone",
                token_hash=FIRST_STORED,
                hint="AAAA",
                created_at=datetime(2026, 3, 1, tzinfo=UTC),
                last_used_at=None,
            )
        )


def test_the_tokens_a_backup_holds_are_read_oldest_first(
    filled: Engine, session_factory: sessionmaker[Session], settings: Settings, tmp_path: Path
) -> None:
    _two_tokens(session_factory)
    source = _a_backup(filled, tmp_path, with_secrets=True)
    # Deleted after the backup was made: the restore brings it back all the same.
    with session_factory.begin() as session:
        session.query(ApiToken).filter(ApiToken.name == "script").delete()
    filled.dispose()
    assert backup.tokens_in(settings.data_dir) == (backup.TokenBack("phone", "AAAA"),)

    backup.restore_backup(settings, source, NOW)

    assert backup.tokens_in(settings.data_dir) == (  # J5: 2
        backup.TokenBack("phone", "AAAA"),
        backup.TokenBack("script", "BBBB"),
    )
    # Only read: nothing is left beside the database, and it is whole.
    live = _live(settings)
    for suffix in ("-wal", "-shm", "-journal"):
        assert not live.with_name(live.name + suffix).exists()
    assert _rows(live, "PRAGMA integrity_check") == [("ok",)]


def test_a_backup_without_secrets_holds_none(
    filled: Engine, session_factory: sessionmaker[Session], settings: Settings, tmp_path: Path
) -> None:
    _two_tokens(session_factory)
    source = _a_backup(filled, tmp_path)

    backup.restore_backup(settings, source, NOW)

    assert backup.tokens_in(settings.data_dir) == ()  # J5: ()


def test_no_tokens_are_read_where_there_is_no_database_or_no_table_of_them(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert backup.tokens_in(tmp_path) == ()
    assert not (tmp_path / DATABASE_FILE).exists()
    with sqlite3.connect(tmp_path / DATABASE_FILE) as connection:
        connection.execute("CREATE TABLE other (id INTEGER)")
    connection.close()
    assert backup.tokens_in(tmp_path) == ()
    assert caplog.records == []


def test_a_database_that_cannot_be_read_gives_none_and_the_log_only_the_class(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / DATABASE_FILE).write_text("not a database at all\n" * 200)

    assert backup.tokens_in(tmp_path) is None

    (record,) = caplog.records
    assert "DatabaseError" in record.getMessage()
    assert "not a database" not in record.getMessage() and str(tmp_path) not in record.getMessage()


def test_a_name_that_is_not_utf8_is_read_with_what_cannot_be_read_replaced(
    filled: Engine,
    session_factory: sessionmaker[Session],
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # T2-M1. Only a file made by hand holds one, and its token works all the same.
    _two_tokens(session_factory)
    filled.dispose()
    with sqlite3.connect(_live(settings)) as connection:
        connection.execute(
            "UPDATE api_tokens SET name = CAST(X'70ff6f6e65' AS TEXT), "
            "hint = CAST(X'41ff4242' AS TEXT) WHERE name = 'phone'"
        )
    connection.close()

    first, second = backup.tokens_in(settings.data_dir) or ()

    assert first == backup.TokenBack("p\ufffdone", "A\ufffdBB")
    assert second == backup.TokenBack("script", "BBBB")
    assert caplog.records == []


def test_a_table_of_tokens_that_cannot_be_read_is_told_apart_from_one_that_is_empty(
    filled: Engine,
    session_factory: sessionmaker[Session],
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _two_tokens(session_factory)
    filled.dispose()
    with sqlite3.connect(_live(settings)) as connection:
        connection.execute("ALTER TABLE api_tokens RENAME COLUMN hint TO other")
    connection.close()

    assert backup.tokens_in(settings.data_dir) is None

    (record,) = caplog.records
    assert "OperationalError" in record.getMessage()
    assert "hint" not in record.getMessage() and "SELECT" not in record.getMessage()


def test_only_the_last_four_characters_of_what_is_stored_as_an_ending_are_read(
    filled: Engine, session_factory: sessionmaker[Session], settings: Settings
) -> None:
    # A file that was not made by stocker may hold anything where the last four belong.
    _two_tokens(session_factory)
    with session_factory.begin() as session:
        session.query(ApiToken).filter(ApiToken.name == "phone").update({"hint": FIRST_STORED})
    filled.dispose()

    first, second = backup.tokens_in(settings.data_dir) or ()

    assert first == backup.TokenBack("phone", "aaaa") and second.ending == "BBBB"
