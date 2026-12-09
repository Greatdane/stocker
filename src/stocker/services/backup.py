"""A backup of the database: one file, made while stocker runs.

The copy is made by SQLite's own backup, from a connection of its own that only
reads, so it is whole whatever is being written meanwhile and the live database is
never written. Everything after that happens to the copy alone: it is taken out of
WAL mode, stripped, vacuumed and checked.

What is stripped, always: the sign-ins and the stored hash of the password, which no
backup holds, asked or not; and the stored quotes and market values, which stocker
fetches again and some of which may not be kept for longer than a day. And every
notification still waiting to be sent is marked as given up, with why: the row stays,
and a restore sends nothing that waited when the backup was made. Unless the
secrets were asked for: every saved place, every access token, and every provider's
key with what that key was found able to do. A key given in the environment is not in
the database, and so in no backup.

Vacuuming is what takes a deleted secret out of the file: a deleted row's bytes stay
in the file's free pages until it is rebuilt. While the copy is stripped, SQLite
keeps a journal beside it that holds what was deleted. So a copy that is to leave
this machine's data folder is made in the folder ``scratch_dir`` names, and only the
finished file is taken elsewhere.

Restoring is the other way, and only while no stocker runs: ``restore_backup`` holds
the scheduler's lock for its whole run. The new database is made whole beside the
present one first, from the file given, by SQLite's backup again, and brought up to
this stocker's schema there. Only then is the present database closed, kept under a
name that says when, and the new one put in its place. Until that last step nothing
of the present database is changed, and that step either happens or is undone.
"""

import logging
import os
import re
import secrets
import shutil
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, NullPool, create_engine, event

from stocker.config import Settings
from stocker.data_dir import PRIVATE_DIR_MODE, PRIVATE_FILE_MODE, create_private_file
from stocker.db.models import (
    ApiToken,
    FundamentalsRow,
    NotificationLog,
    Notifier,
    ProviderSetting,
    QuoteCache,
    Setting,
    SignIn,
)
from stocker.db.session import DATABASE_FILE, MIGRATIONS_DIR, run_migrations
from stocker.i18n import _
from stocker.scheduler.runner import AlreadyRunning, SchedulerLock
from stocker.services.access import HASH_KEY

logger = logging.getLogger(__name__)

# The folder, in the data folder, where a backup is made before it is sent or moved.
SCRATCH = "backups"
# How long a connection waits for another's lock before giving up, in seconds.
_WAIT_SECONDS = 30
# What SQLite may leave beside a database file.
_BESIDE = ("-journal", "-wal", "-shm")
# The names stocker itself gives a file in the scratch folder, and what SQLite may
# leave beside one. Nothing with another name there is stocker's to remove.
_OWN_NAME = re.compile(r"[0-9a-f]{32}\.db(-journal|-wal|-shm)?")

# The database a restore is making, in the data folder, until it takes the place of the
# present one. One left by a restore that was killed is removed by the next.
RESTORING = DATABASE_FILE + ".restoring"
# How long a restore waits for the present database to be free, in seconds. A stocker
# that was stopped holds nothing; one that still runs will not let go by waiting.
_BUSY_SECONDS = 1.0

# Emptied in every backup: sign-ins, and the two caches that are fetched again.
_ALWAYS_EMPTIED = (SignIn.__tablename__, QuoteCache.__tablename__, FundamentalsRow.__tablename__)

# What a backup says of a notification that was still to be sent, or sent again, when it
# was made. A whole sentence, as the outbox stores for a place that is gone: the log
# shows it as it is.
NOT_SENT = _(
    "It was still waiting to be sent when the backup was made, and nothing that "
    "waited then is sent from a backup."
)


@dataclass(frozen=True)
class BackupInfo:
    """One backup that was written: where, and what was left out of it."""

    path: Path
    size: int
    # The revision of the schema it holds, as ``alembic_version`` has it.
    revision: str
    with_secrets: bool
    # How many of each were in the database and are not in the file. All 0 with secrets.
    places_left_out: int
    keys_left_out: int
    tokens_left_out: int


class BackupError(Exception):
    """A backup could not be made. Nothing is left of it. The message is for the
    person who asked, and never holds anything read from the database."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def backup_name(now: datetime, *, with_secrets: bool) -> str:
    """What a downloaded backup is called: its day and time in UTC, and whether the
    secrets are in it."""
    kind = "stocker-backup-with-secrets" if with_secrets else "stocker-backup"
    return f"{kind}-{now:%Y-%m-%d-%H%M}.db"


def scratch_dir(data_dir: Path) -> Path:
    """The folder a backup is made in, created for its owner alone if it is missing."""
    folder = data_dir / SCRATCH
    try:
        folder.mkdir(mode=PRIVATE_DIR_MODE)
    except FileExistsError:
        return folder
    folder.chmod(PRIVATE_DIR_MODE)
    return folder


def scratch_file(data_dir: Path) -> Path:
    """A path in the scratch folder that nothing has yet: its name is random."""
    return scratch_dir(data_dir) / f"{secrets.token_hex(16)}.db"


def clear_scratch(data_dir: Path, *, older_than_seconds: float = 0) -> int:
    """Remove what was left in the scratch folder, by a crash or a download that was
    never finished. Returns how many files went. Never raises.

    Only a file with a name stocker makes itself (``scratch_file``'s, and what SQLite
    leaves beside one) is removed. Anything else there was put there by a person,
    and is left.

    With ``older_than_seconds``, a file changed more recently than that is left: it
    may be a backup that is being made or sent right now.
    """
    folder = data_dir / SCRATCH
    removed = 0
    try:
        found = list(folder.iterdir())
    except OSError:
        return 0
    newest = time.time() - older_than_seconds
    for one in found:
        try:
            if _OWN_NAME.fullmatch(one.name) is None or one.is_symlink() or not one.is_file():
                continue
            if older_than_seconds and one.stat().st_mtime > newest:
                continue
            one.unlink()
            removed += 1
        except OSError as error:
            # Only the class: the text of the error names the file, and nothing is gained.
            logger.warning(
                "A file left by a backup could not be removed (%s)", type(error).__name__
            )
    return removed


def remove_backup(path: Path) -> None:
    """Remove a backup, and anything SQLite left beside it. Never raises."""
    for one in (path, *(path.with_name(path.name + suffix) for suffix in _BESIDE)):
        try:
            one.unlink(missing_ok=True)
        except OSError as error:
            logger.warning("A backup could not be removed (%s)", type(error).__name__)


def write_backup(engine: Engine, dest: Path, *, with_secrets: bool) -> BackupInfo:
    """Write a backup of the engine's database to ``dest``, which must not exist yet.

    Blocking, and it may take seconds: call it in a worker thread. The live database
    is only read. Raises ``BackupError``, with nothing left at ``dest``, when the copy
    cannot be made or does not pass SQLite's check.

    ``dest`` is readable by its owner alone. While it is made, a journal that holds
    what is being left out sits beside it: see the module's note on where to make it.
    """
    database = engine.url.database
    if not database or database == ":memory:":
        raise BackupError(_("There is no database file to make a backup of."))
    if dest.exists() or dest.is_symlink():
        raise BackupError(
            _("There is already a file at {path}. Nothing was written.").format(path=dest)
        )
    create_private_file(dest)
    try:
        _copy(Path(database), dest)
        info = _strip(dest, with_secrets=with_secrets)
    except sqlite3.Error as error:
        remove_backup(dest)
        # Only the class: SQLite's text may repeat a statement, or a value in a row.
        raise BackupError(
            _("The backup could not be made: the database could not be copied ({error}).").format(
                error=type(error).__name__
            )
        ) from None
    except BaseException:
        remove_backup(dest)
        raise
    return info


def save_backup(engine: Engine, data_dir: Path, dest: Path, *, with_secrets: bool) -> BackupInfo:
    """Write a backup to ``dest``, a path anywhere, by way of the scratch folder.

    The copy is made, stripped and vacuumed in ``data_dir``, and only the finished
    file is put at ``dest``: the journal that for a moment holds what was left out
    never touches the folder, or the disk, the backup is meant for. Blocking. Raises
    ``BackupError``, with nothing of the backup left at ``dest`` or in the scratch
    folder.

    A file that is at ``dest`` already is never written over and never removed,
    whenever it appeared: ``dest`` is created here, and only if nothing is there.
    The scratch folder itself is refused as a place to keep one: stocker clears it.
    """
    if dest.exists() or dest.is_symlink():
        raise BackupError(_already_there(dest))
    if not dest.parent.is_dir():
        raise BackupError(
            _("There is no folder {path}. Nothing was written.").format(path=dest.parent)
        )
    scratch = scratch_dir(data_dir).resolve()
    if dest.parent.resolve().is_relative_to(scratch):
        raise BackupError(
            _(
                "{path} is the folder stocker makes its backups in, and stocker clears "
                "that folder out. Choose another place for yours. Nothing was written."
            ).format(path=dest.parent)
        )
    made = write_backup(engine, scratch_file(data_dir), with_secrets=with_secrets)
    try:
        try:
            # Exclusively: a file that appeared since it was looked for is someone
            # else's, and is neither written over nor removed.
            descriptor = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, PRIVATE_FILE_MODE)
        except FileExistsError:
            raise BackupError(_already_there(dest)) from None
        except OSError as error:
            raise BackupError(_not_written(dest, error)) from None
        # From here on the file at ``dest`` is this function's own.
        try:
            with os.fdopen(descriptor, "wb") as target, made.path.open("rb") as source:
                shutil.copyfileobj(source, target)
            size = dest.stat().st_size
        except OSError as error:
            remove_backup(dest)
            raise BackupError(_not_written(dest, error)) from None
    finally:
        remove_backup(made.path)
    return replace(made, path=dest, size=size)


def _already_there(dest: Path) -> str:
    return _("There is already a file at {path}. Nothing was written.").format(path=dest)


def _not_written(dest: Path, error: OSError) -> str:
    # Only the class of the error: the path is what the person typed.
    return _("The backup could not be written to {path} ({error}).").format(
        path=dest, error=type(error).__name__
    )


def _copy(database: Path, dest: Path) -> None:
    """Copy the live database into ``dest`` with SQLite's backup, in one step: one
    read transaction, and so one moment of the database, whoever writes meanwhile."""
    address = f"{database.resolve().as_uri()}?mode=ro"
    with (
        closing(sqlite3.connect(address, uri=True, timeout=_WAIT_SECONDS)) as source,
        closing(sqlite3.connect(dest, timeout=_WAIT_SECONDS)) as target,
    ):
        source.backup(target)


def _checked(connection: sqlite3.Connection) -> bool:
    """Whether SQLite finds the file whole."""
    return connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


def _count(connection: sqlite3.Connection, sql: str) -> int:
    count: int = connection.execute(sql).fetchone()[0]
    return count


def _strip(dest: Path, *, with_secrets: bool) -> BackupInfo:
    """Take out of the copy what a backup does not hold, rebuild the file and check it."""
    places = Notifier.__tablename__
    tokens = ApiToken.__tablename__
    providers = ProviderSetting.__tablename__
    # isolation_level None: the transaction is opened and closed here, by name, and
    # VACUUM and the journal mode can only be changed outside one.
    with closing(sqlite3.connect(dest, timeout=_WAIT_SECONDS, isolation_level=None)) as connection:
        # First of all: the copy says WAL in its header, as the live database does, and
        # would make a -wal and a -shm beside itself wherever it is opened.
        mode = connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
        if mode != "delete":
            raise sqlite3.OperationalError("journal mode")
        # So that what refers to a deleted place is left as deleting the place leaves it.
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        try:
            for table in _ALWAYS_EMPTIED:
                connection.execute(f"DELETE FROM {table}")
            connection.execute(
                f"DELETE FROM {Setting.__tablename__} WHERE key = ?",
                (HASH_KEY,),
            )
            # Given up, as the outbox gives a row up: no next time, and why. A restore
            # is made days later, and would send again what the stocker that made the
            # backup went on to send itself (ruling 188). The rows are kept.
            connection.execute(
                f"UPDATE {NotificationLog.__tablename__} SET error = ?, next_attempt_at = NULL "
                "WHERE next_attempt_at IS NOT NULL",
                (NOT_SENT,),
            )
            left_out = (0, 0, 0)
            if not with_secrets:
                left_out = (
                    _count(connection, f"SELECT count(*) FROM {places}"),
                    _count(
                        connection,
                        f"SELECT count(*) FROM {providers} WHERE api_key_sealed IS NOT NULL",
                    ),
                    _count(connection, f"SELECT count(*) FROM {tokens}"),
                )
                connection.execute(f"DELETE FROM {places}")
                connection.execute(f"DELETE FROM {tokens}")
                connection.execute(
                    f"UPDATE {providers} SET api_key_sealed = NULL, capabilities = NULL"
                )
            revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        # A deleted row's bytes are still in the file until it is rebuilt.
        connection.execute("VACUUM")
        whole = _checked(connection)
    if not whole or revision is None:
        remove_backup(dest)
        raise BackupError(
            _("The backup could not be made: the copy did not pass its check. Nothing was written.")
        )
    return BackupInfo(
        path=dest,
        size=dest.stat().st_size,
        revision=str(revision[0]),
        with_secrets=with_secrets,
        places_left_out=left_out[0],
        keys_left_out=left_out[1],
        tokens_left_out=left_out[2],
    )


def restore_backup(settings: Settings, source: Path, now: datetime) -> Path | None:
    """Put the backup at ``source`` in the place of the database in the data folder.

    Returns where the database that was there is kept, beside the new one and named
    for ``now``; None when there was none. ``source`` is only read. For a stocker that
    is stopped: the scheduler's lock is held from the first step to the last, so none
    can start meanwhile, and one that has the database open is found out and refused.

    A backup from an older stocker is brought up to this one's schema. Raises
    ``BackupError`` when stocker runs, when ``source`` is not a whole stocker database
    or was made by a newer stocker, or when anything fails on the way. The database is
    then what it was: nothing of it is changed before the new one stands ready, and
    the exchange itself is undone if it cannot be finished.
    """
    lock = SchedulerLock(settings.data_dir)
    try:
        lock.acquire()
    except AlreadyRunning:
        raise BackupError(_stop_first()) from None
    except OSError as error:
        raise BackupError(_not_restored(error)) from None
    try:
        return _restore(settings.data_dir, source, now)
    finally:
        lock.release()


@dataclass(frozen=True)
class TokenBack:
    """An access token a database holds, as it can be named: never the token nor what is
    stored of it, only its name and its last four characters."""

    name: str
    ending: str


# How much of what is stored as a token's last characters is ever read.
_ENDING_CHARACTERS = 4


def tokens_in(data_dir: Path) -> tuple[TokenBack, ...] | None:
    """The access tokens in the database of ``data_dir``, oldest first.

    For the moment after a restore, when no stocker has the database open: the file is
    opened by a connection that can only read, and nothing is left beside it. Empty
    when there is no database or it has no table of tokens. Never raises: for a
    database, or a table of tokens, that cannot be read the answer is None, which is
    not "none are there", and the log says so with the class of the error.

    A name is given as it is stored, and a restored file may not have been written by
    stocker: whoever shows one takes out what a terminal would act on. Text that is not
    UTF-8 is read all the same, with a mark in the place of each part that is not: its
    token works whatever its name is. Of the ending, the last four characters at most
    are read, whatever the file holds there.
    """
    database = data_dir / DATABASE_FILE
    if not database.is_file():
        return ()
    table = ApiToken.__tablename__
    try:
        address = f"{database.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(address, uri=True, timeout=_BUSY_SECONDS)) as connection:
            connection.text_factory = _readable
            there = connection.execute(
                "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            ).fetchone()[0]
            if not there:
                return ()
            rows = connection.execute(
                f"SELECT name, hint FROM {table} ORDER BY created_at, id"
            ).fetchall()
    except sqlite3.Error as error:
        # Only the class: SQLite's text may repeat a statement, or a value in a row.
        logger.warning(
            "The access tokens of the restored database could not be read (%s)",
            type(error).__name__,
        )
        return None
    return tuple(
        TokenBack(name=_text(name), ending=_text(hint)[-_ENDING_CHARACTERS:]) for name, hint in rows
    )


def _readable(stored: bytes) -> str:
    """Stored text as text, with U+FFFD in the place of what is not UTF-8."""
    return stored.decode("utf-8", errors="replace")


def _text(value: object) -> str:
    """A column that holds text, as text; anything else a file may hold there, as none."""
    return value if isinstance(value, str) else ""


def _stop_first() -> str:
    return _(
        "Stop stocker first. A stocker is running on this data folder, and a database "
        "cannot be exchanged under one. Nothing was changed."
    )


def _not_restored(error: BaseException) -> str:
    # Only the class: the text of an error may repeat a statement, a value or a path.
    return _("The backup could not be restored ({error}). Nothing was changed.").format(
        error=type(error).__name__
    )


def _no_backup(source: Path, why: str) -> str:
    return _("{path} is not a backup stocker can restore: {why} Nothing was changed.").format(
        path=source, why=why
    )


def _beside(path: Path) -> list[Path]:
    return [path.with_name(path.name + suffix) for suffix in _BESIDE]


def _there(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _restore(data_dir: Path, source: Path, now: datetime) -> Path | None:
    live = data_dir / DATABASE_FILE
    making = data_dir / RESTORING
    kept = data_dir / f"{DATABASE_FILE}.before-restore-{now.astimezone(UTC):%Y%m%d-%H%M%S}"
    if not source.is_file():
        raise BackupError(_("There is no file at {path}. Nothing was changed.").format(path=source))
    ours = {one.resolve() for one in (live, making, *_beside(live), *_beside(making))}
    if source.resolve() in ours:
        raise BackupError(
            _(
                "{path} is the database stocker is using, not a backup of it. Nothing was changed."
            ).format(path=source)
        )
    present = _there(live)
    if present and any(_there(one) for one in (kept, *_beside(kept))):
        # Two restores within one second. What the first kept is never written over.
        raise BackupError(
            _(
                "There is already a file at {path}, where the present database would "
                "be kept. Try again in a moment. Nothing was changed."
            ).format(path=kept)
        )
    # What a restore that was killed left half made. The name is stocker's own.
    remove_backup(making)
    try:
        _make(source, making)
    except BackupError:
        remove_backup(making)
        raise
    except BaseException as error:
        remove_backup(making)
        if isinstance(error, Exception):
            raise BackupError(_not_restored(error)) from None
        raise
    # From here on the present database is touched: closed first, then exchanged.
    try:
        settled = present and _settle(live)
    except BaseException:
        remove_backup(making)
        raise
    _exchange(live, making, kept, present=present, settled=settled)
    _to_disk(data_dir)
    return kept if present else None


def _known_revisions() -> set[str]:
    config = Config()
    config.set_main_option("script_location", MIGRATIONS_DIR.as_posix())
    return {one.revision for one in ScriptDirectory.from_config(config).walk_revisions()}


def _examine(connection: sqlite3.Connection, source: Path) -> None:
    """Refuse what is not a whole database of a stocker no newer than this one."""
    try:
        whole = _checked(connection)
        stockers = connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name = 'alembic_version'"
        ).fetchone()[0]
        revisions = (
            connection.execute("SELECT version_num FROM alembic_version").fetchall()
            if stockers
            else []
        )
    except sqlite3.Error as error:
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_NOTADB:
            raise BackupError(_no_backup(source, _("it is not a database."))) from None
        raise BackupError(
            _no_backup(
                source,
                _("it is damaged, or could not be read ({error}).").format(
                    error=type(error).__name__
                ),
            )
        ) from None
    if not whole:
        raise BackupError(_no_backup(source, _("it is damaged.")))
    if len(revisions) != 1:
        raise BackupError(_no_backup(source, _("it is not a database of stocker.")))
    if str(revisions[0][0]) not in _known_revisions():
        raise BackupError(
            _(
                "This backup was made by a newer stocker. Update stocker, then restore "
                "it. Nothing was changed."
            )
        )


def _make(source: Path, making: Path) -> None:
    """Make the new database at ``making`` from ``source``: copied by SQLite, so that
    what a -wal beside the source holds comes too; one file, with nothing beside it;
    at this stocker's schema; and whole."""
    address = f"{source.resolve().as_uri()}?mode=ro"
    try:
        reading = sqlite3.connect(address, uri=True, timeout=_WAIT_SECONDS)
    except sqlite3.Error as error:
        raise BackupError(
            _no_backup(
                source, _("it could not be opened ({error}).").format(error=type(error).__name__)
            )
        ) from None
    with closing(reading):
        _examine(reading, source)
        # Exclusively: the name was cleared a moment ago, under the lock.
        os.close(os.open(making, os.O_CREAT | os.O_EXCL | os.O_WRONLY, PRIVATE_FILE_MODE))
        with closing(sqlite3.connect(making, timeout=_WAIT_SECONDS)) as target:
            reading.backup(target)
    with closing(sqlite3.connect(making, timeout=_WAIT_SECONDS, isolation_level=None)) as made:
        # A database copied from a running stocker says WAL in its header. This one
        # is to be one file until it is in place: a -wal could not be moved with it.
        if made.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise sqlite3.OperationalError("journal mode")
    engine = create_engine(f"sqlite:///{making}", hide_parameters=True, poolclass=NullPool)

    @event.listens_for(engine, "connect")
    def _foreign_keys(dbapi_connection: Any, _record: Any) -> None:
        # As ``make_engine`` does, but for WAL: see above.
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    try:
        run_migrations(engine)
    finally:
        engine.dispose()
    with closing(sqlite3.connect(making, timeout=_WAIT_SECONDS)) as made:
        whole = _checked(made)
    if not whole or any(_there(one) for one in _beside(making)):
        raise BackupError(
            _(
                "The backup could not be restored: the new database did not pass its "
                "check. Nothing was changed."
            )
        )
    descriptor = os.open(making, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _settle(live: Path) -> bool:
    """Bring everything the present database holds into its one file, and close it.

    True when that was done: nothing beside it holds anything any more. False when it
    cannot be read as a database at all: it is then kept as it is, with what is beside
    it. Raises ``BackupError`` when someone else has it open, which a stocker that
    serves pages does even with its scheduler off.
    """
    try:
        # Asked first of a connection that can only read. One that can write, closed
        # on a file it could not read, takes the -wal beside that file away with it.
        address = f"{live.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(address, uri=True, timeout=_BUSY_SECONDS)) as asked:
            asked.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.Error as error:
        if _busy(error):
            raise BackupError(_stop_first()) from None
        return False
    try:
        with closing(sqlite3.connect(live, timeout=_BUSY_SECONDS, isolation_level=None)) as old:
            # Leaving WAL mode needs the database to oneself: SQLite refuses while any
            # other connection is open on it, in this process or another. It moves the
            # -wal into the file and removes it and the -shm.
            mode = old.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
    except sqlite3.Error as error:
        if _busy(error):
            raise BackupError(_stop_first()) from None
        return False
    if mode != "delete":
        raise BackupError(_stop_first())
    return True


def _busy(error: sqlite3.Error) -> bool:
    """Whether SQLite gave up because someone else has the database."""
    code = getattr(error, "sqlite_errorcode", None)
    return code is not None and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _exchange(live: Path, making: Path, kept: Path, *, present: bool, settled: bool) -> None:
    """Keep the present database as ``kept`` and put ``making`` in its place, or leave
    everything as it was and raise ``BackupError``."""
    moved: list[tuple[Path, Path]] = []
    linked = False
    try:
        if present and settled:
            # Dead, after ``_settle``. Left there, SQLite would take a -wal for the
            # new database's own and replay it over the restored file.
            for one in _beside(live):
                one.unlink(missing_ok=True)
        elif present:
            # Not readable, so nothing is known to be dead: it all goes with the file.
            for one, to in zip(_beside(live), _beside(kept), strict=True):
                if _there(one):
                    os.rename(one, to)
                    moved.append((one, to))
        if present:
            try:
                # A second name for the present file: there is then no moment at
                # which the data folder holds no database, even if this is killed.
                os.link(live, kept)
                linked = True
            except FileExistsError:
                raise
            except OSError:
                # Where files cannot have two names, it is moved.
                os.rename(live, kept)
                moved.append((live, kept))
        os.replace(making, live)
    except BaseException as error:
        try:
            if linked:
                kept.unlink()
            for one, to in reversed(moved):
                os.rename(to, one)
        except OSError:
            raise BackupError(
                _(
                    "The backup could not be restored, and the database that was there "
                    "could not be put back. It is whole, at {kept}: move it back to "
                    "{live} before you start stocker."
                ).format(kept=kept, live=live)
            ) from None
        finally:
            remove_backup(making)
        if isinstance(error, Exception):
            raise BackupError(_not_restored(error)) from None
        raise


def _to_disk(folder: Path) -> None:
    """Ask that the folder's new names reach the disk. Not every system can: no matter."""
    try:
        descriptor = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)
