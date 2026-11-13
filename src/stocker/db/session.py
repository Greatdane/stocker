"""The engine, sessions, migrations and the single local user."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.data_dir import create_private_file, ensure_data_dir
from stocker.db.models import User

DATABASE_FILE = "stocker.db"
LOCAL_USER_ID = 1
LOCAL_USER_NAME = "local"

# Inside the package, so migrations run from an installed wheel with no checkout.
MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def make_engine(settings: Settings) -> Engine:
    """An engine on ``data_dir/stocker.db``. Creates the data directory if it is missing.

    A new directory and a new database are readable by their owner alone.
    """
    ensure_data_dir(settings.data_dir)
    database = settings.data_dir / DATABASE_FILE
    # SQLite gives its journal, -wal and -shm files the permissions of the database file.
    create_private_file(database)
    # hide_parameters: a failed statement's error names the statement but not its values,
    # which may be a notification address or an API key.
    engine = create_engine(f"sqlite:///{database}", hide_parameters=True)

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        # SQLite ignores foreign keys unless each connection asks for them.
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine)


class MigrationError(Exception):
    """A change of schema was abandoned, and the database is as it was before."""


@contextmanager
def schema_change(engine: Engine) -> Iterator[Connection]:
    """A connection on which tables that others refer to can be rebuilt.

    SQLite changes most things about a table by building it anew and dropping the
    old one. With foreign keys enforced, dropping a table that others refer to
    either fails or deletes the rows that refer to it. So, as SQLite's own
    procedure has it, enforcement is off on this one connection, everything
    happens in one transaction, and ``PRAGMA foreign_key_check`` must come back
    empty before that transaction is committed. If it does not, or anything else
    fails, the transaction is rolled back and the database is untouched.

    The connection is the caller's for the duration and is closed afterwards, never
    returned to the pool: no later user can find enforcement switched off.
    """
    with engine.connect() as connection:
        connection.detach()
        # The switch is ignored inside a transaction, and none is open yet.
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        if connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() != 0:
            raise MigrationError("foreign-key enforcement could not be switched off")
        try:
            # An explicit BEGIN: left to itself, the driver starts no transaction
            # for CREATE or DROP, and a failure would leave half a change behind.
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                yield connection
                broken = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
                if broken:
                    tables = ", ".join(sorted({str(row[0]) for row in broken}))
                    raise MigrationError(
                        f"{len(broken)} row(s) refer to a row that does not exist "
                        f"(in: {tables}); nothing was changed"
                    )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        finally:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")


def run_migrations(engine: Engine, revision: str = "head") -> None:
    """Bring the database up to ``revision``, the newest by default. Safe on every start.

    A database that is already there is only read: nothing is written, no write
    lock is taken and nothing is checked, so a start is never held up or refused
    over a database that needs no change. Otherwise all or nothing: see
    ``schema_change``. Raises ``MigrationError`` if the result would hold a
    reference to a row that does not exist.
    """
    config = Config()
    config.set_main_option("script_location", MIGRATIONS_DIR.as_posix())
    wanted = ScriptDirectory.from_config(config).get_revision(revision)
    with engine.connect() as connection:
        current = MigrationContext.configure(connection).get_current_revision()
    if wanted is not None and current == wanted.revision:
        return
    # Another process may have got there first; the upgrade then finds nothing to do.
    with schema_change(engine) as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, revision)


def ensure_local_user(session: Session) -> User:
    """Return the single user, creating it on first call. The caller commits."""
    user = session.get(User, LOCAL_USER_ID)
    if user is None:
        user = User(id=LOCAL_USER_ID, name=LOCAL_USER_NAME)
        session.add(user)
        session.flush()
    return user
