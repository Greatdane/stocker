"""A backup of the database: one file, made while stocker runs.

The copy is made by SQLite's own backup, from a connection of its own that only
reads, so it is whole whatever is being written meanwhile and the live database is
never written. Everything after that happens to the copy alone: it is taken out of
WAL mode, stripped, vacuumed and checked.

What is stripped, always: the sign-ins and the stored hash of the password, which no
backup holds, asked or not; and the stored quotes and market values, which stocker
fetches again and some of which may not be kept for longer than a day. Unless the
secrets were asked for: every saved place, every access token, and every provider's
key with what that key was found able to do. A key given in the environment is not in
the database, and so in no backup.

Vacuuming is what takes a deleted secret out of the file: a deleted row's bytes stay
in the file's free pages until it is rebuilt. While the copy is stripped, SQLite
keeps a journal beside it that holds what was deleted. So a copy that is to leave
this machine's data folder is made in the folder ``scratch_dir`` names, and only the
finished file is taken elsewhere.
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
from datetime import datetime
from pathlib import Path

from sqlalchemy import Engine

from stocker.data_dir import PRIVATE_DIR_MODE, PRIVATE_FILE_MODE, create_private_file
from stocker.db.models import (
    ApiToken,
    FundamentalsRow,
    Notifier,
    ProviderSetting,
    QuoteCache,
    Setting,
    SignIn,
)
from stocker.i18n import _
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

# Emptied in every backup: sign-ins, and the two caches that are fetched again.
_ALWAYS_EMPTIED = (SignIn.__tablename__, QuoteCache.__tablename__, FundamentalsRow.__tablename__)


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
