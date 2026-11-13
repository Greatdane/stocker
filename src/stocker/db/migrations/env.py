"""Alembic environment.

The application calls ``stocker.db.session.run_migrations``, which hands over an open
connection. The ``alembic`` command line (developer use) has none, so the database is
then found the same way the application finds it: through ``Settings``.
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import Connection

import stocker.db.models  # noqa: F401  (registers every table on Base.metadata)
from stocker.config import Settings
from stocker.db.base import Base
from stocker.db.session import make_engine, schema_change

config = context.config

# Only the command line has an ini file. Inside the application, logging is left alone.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)


def _migrate(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        # SQLite cannot alter most things in place; batch mode rebuilds the table.
        render_as_batch=True,
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _run() -> None:
    if context.is_offline_mode():
        raise SystemExit("Offline (--sql) mode is not supported; run against the database.")

    connection = config.attributes.get("connection")
    if connection is not None:
        _migrate(connection)
        return

    engine = make_engine(Settings())
    try:
        # As the application does it: a revision may rebuild a table that others refer to.
        with schema_change(engine) as own_connection:
            _migrate(own_connection)
    finally:
        engine.dispose()


_run()
