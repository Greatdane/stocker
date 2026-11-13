"""The engine, sessions, migrations and the single local user."""

from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, event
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
    engine = create_engine(f"sqlite:///{database}")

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


def run_migrations(engine: Engine) -> None:
    """Bring the database up to the newest revision. Safe to call on every start."""
    config = Config()
    config.set_main_option("script_location", MIGRATIONS_DIR.as_posix())
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")


def ensure_local_user(session: Session) -> User:
    """Return the single user, creating it on first call. The caller commits."""
    user = session.get(User, LOCAL_USER_ID)
    if user is None:
        user = User(id=LOCAL_USER_ID, name=LOCAL_USER_NAME)
        session.add(user)
        session.flush()
    return user
