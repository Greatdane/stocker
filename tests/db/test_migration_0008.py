"""Revision 0008 on a database that already holds everything the earlier revisions keep.

The rows are written with plain SQL, as the earlier revisions stored them. Every
value is made up: no hash here is the hash of anything.
"""

from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError
from test_migration_0002 import (
    MOMENT,
    broken_references,
    downgrade,
    foreign_keys,
    other_engine,
    rows,
    table_sql,
    version,
    write,
)
from test_migration_0007 import ALERT_COLUMNS, LOG_COLUMNS, fill_at_0006
from test_migration_0007 import OLD_TABLES as TABLES_OF_0007
from test_models import _schema as schema

from stocker.db.base import Base
from stocker.db.session import run_migrations

REVISION = "0008"

NEW_TABLES = ["api_tokens", "sessions"]
OLD_TABLES = TABLES_OF_0007
LATER = "2026-04-03 15:00:00.000000"

SESSION_COLUMNS = [
    ("id", "INTEGER", False),
    ("user_id", "INTEGER", False),
    ("token_hash", "VARCHAR", False),
    ("created_at", "DATETIME", False),
    ("expires_at", "DATETIME", False),
]
TOKEN_COLUMNS = [
    ("id", "INTEGER", False),
    ("user_id", "INTEGER", False),
    ("name", "VARCHAR", False),
    ("token_hash", "VARCHAR", False),
    ("hint", "VARCHAR", False),
    ("created_at", "DATETIME", False),
    ("last_used_at", "DATETIME", True),
]
SIGN_IN = (1, 1, "a" * 64, MOMENT, LATER)
OTHER_SIGN_IN = (2, 1, "b" * 64, MOMENT, LATER)
NEVER_USED = (1, 1, "A script", "c" * 64, "AAAA", MOMENT, None)
USED = (2, 1, "The kitchen display", "d" * 64, "wxyz", MOMENT, LATER)

# What the scheduler and a person keep in ``settings``, beside the row of the earlier
# revisions; and the two rows only this revision's stocker writes.
KEPT_SETTINGS = [
    (1, "made_up", '{"a": 1}'),
    (1, "daily_sync_started_at", '"2026-03-04T02:00:00+00:00"'),
    (1, "daily_sync_completed_at", '"2026-03-04T02:03:00+00:00"'),
    (1, "display_currency", '"EUR"'),
    (1, "theme", '"dark"'),
    # Named alike, and not this revision's.
    (1, "access_password_hash_2", '"x"'),
    (1, "setup_done_once", "true"),
]
ACCESS_SETTINGS = [
    (1, "access_password_hash", '"scrypt:16384:8:1:bWFkZS11cA==:bWFkZS11cA=="'),
    (1, "setup_done", "true"),
]


def old_rows(engine: Engine) -> dict[str, list[tuple[Any, ...]]]:
    return {table: rows(engine, table) for table in OLD_TABLES}


def columns(engine: Engine, table: str) -> list[tuple[Any, ...]]:
    return [(c["name"], str(c["type"]), c["nullable"]) for c in inspect(engine).get_columns(table)]


@pytest.fixture
def at_0007(engine: Engine) -> Engine:
    """A database at revision 0007 with a row in every table it has."""
    fill_at_0006(engine)
    run_migrations(engine, "0007")
    for setting in KEPT_SETTINGS[1:]:
        write(engine, "INSERT INTO settings VALUES (?)", setting)
    assert rows(engine, "settings") == KEPT_SETTINGS
    for table in OLD_TABLES:
        assert rows(engine, table) != [], table
    return engine


def test_revision_0008_adds_two_tables_and_changes_no_row(at_0007: Engine) -> None:
    assert version(at_0007) == "0007"
    stored = old_rows(at_0007)
    before = table_sql(at_0007)

    run_migrations(at_0007, REVISION)

    assert version(at_0007) == REVISION
    # Every row of every table as it was: no UPDATE is run (ruling 155).
    assert old_rows(at_0007) == stored
    after = table_sql(at_0007)
    assert {name: sql for name, sql in after.items() if name in before} == before
    assert sorted(set(inspect(at_0007).get_table_names()) - set(OLD_TABLES)) == [
        "alembic_version",
        *NEW_TABLES,
    ]
    assert rows(at_0007, "sessions") == [] and rows(at_0007, "api_tokens") == []
    assert columns(at_0007, "sessions") == SESSION_COLUMNS
    assert columns(at_0007, "api_tokens") == TOKEN_COLUMNS


def test_the_new_tables_hold_what_they_should_and_refuse_the_rest(at_0007: Engine) -> None:
    run_migrations(at_0007, REVISION)

    assert foreign_keys(at_0007, "sessions") == [
        ("fk_sessions_user_id_users", ["user_id"], "users", None)
    ]
    assert foreign_keys(at_0007, "api_tokens") == [
        ("fk_api_tokens_user_id_users", ["user_id"], "users", None)
    ]
    for table in NEW_TABLES:
        assert inspect(at_0007).get_pk_constraint(table) == {
            "constrained_columns": ["id"],
            "name": f"pk_{table}",
        }
        assert [
            (u["name"], u["column_names"]) for u in inspect(at_0007).get_unique_constraints(table)
        ] == [(f"uq_{table}_token_hash", ["token_hash"])]
    with at_0007.connect() as connection:
        assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1

    for sign_in in (SIGN_IN, OTHER_SIGN_IN):
        write(at_0007, "INSERT INTO sessions VALUES (?)", sign_in)
    for token in (NEVER_USED, USED):
        write(at_0007, "INSERT INTO api_tokens VALUES (?)", token)
    assert rows(at_0007, "sessions") == [SIGN_IN, OTHER_SIGN_IN]
    assert rows(at_0007, "api_tokens") == [NEVER_USED, USED]

    # No two sign-ins and no two tokens with one hash.
    with pytest.raises(IntegrityError):
        write(at_0007, "INSERT INTO sessions VALUES (?)", (3, *SIGN_IN[1:]))
    with pytest.raises(IntegrityError):
        write(at_0007, "INSERT INTO api_tokens VALUES (?)", (3, *USED[1:]))
    # Each belongs to a user there is.
    with pytest.raises(IntegrityError):
        write(at_0007, "INSERT INTO sessions VALUES (?)", (3, 99, "e" * 64, MOMENT, LATER))
    with pytest.raises(IntegrityError):
        write(
            at_0007,
            "INSERT INTO api_tokens VALUES (?)",
            (3, 99, "A script", "e" * 64, "AAAA", MOMENT, None),
        )
    # Nothing but when a token was last used can be left empty.
    for column in range(1, 5):
        with pytest.raises(IntegrityError):
            write(
                at_0007,
                "INSERT INTO sessions VALUES (?)",
                tuple(
                    None if n == column else value
                    for n, value in enumerate((3, 1, "e" * 64, MOMENT, LATER))
                ),
            )
    for column in range(1, 6):
        with pytest.raises(IntegrityError):
            write(
                at_0007,
                "INSERT INTO api_tokens VALUES (?)",
                tuple(
                    None if n == column else value
                    for n, value in enumerate((3, 1, "A script", "e" * 64, "AAAA", MOMENT, LATER))
                ),
            )
    assert rows(at_0007, "sessions") == [SIGN_IN, OTHER_SIGN_IN]
    assert rows(at_0007, "api_tokens") == [NEVER_USED, USED]
    assert broken_references(at_0007) == []


def test_models_and_migrations_agree(engine: Engine) -> None:
    run_migrations(engine)

    assert version(engine) == REVISION
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={"compare_type": True, "compare_server_default": True}
        )
        assert compare_metadata(context, Base.metadata) == []
    assert set(NEW_TABLES) <= set(Base.metadata.tables)
    for table, expected in (("sessions", SESSION_COLUMNS), ("api_tokens", TOKEN_COLUMNS)):
        assert [c.name for c in Base.metadata.tables[table].columns] == [c[0] for c in expected]
        assert columns(engine, table) == expected
    # What revision 0007 added is still last in its tables.
    for table, names in (("alerts", ALERT_COLUMNS), ("notification_log", LOG_COLUMNS)):
        assert [c.name for c in Base.metadata.tables[table].columns][-len(names) :] == names
    assert [c.name for c in Base.metadata.tables["corporate_actions"].columns][-1] == "announced_at"


@pytest.mark.parametrize("start", ["0001", "0002", "0003", "0004", "0005", "0006", "0007"])
def test_an_upgraded_database_is_built_like_a_new_one(
    engine: Engine, tmp_path_factory: pytest.TempPathFactory, start: str
) -> None:
    run_migrations(engine, start)
    write(engine, "INSERT INTO users VALUES (1, 'local')")
    run_migrations(engine, REVISION)
    fresh = other_engine(tmp_path_factory)
    try:
        run_migrations(fresh, REVISION)
        assert schema(engine) == schema(fresh)
        assert table_sql(engine).keys() == table_sql(fresh).keys()
    finally:
        fresh.dispose()


def test_a_failed_upgrade_changes_nothing(at_0007: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    stored = old_rows(at_0007)
    before = table_sql(at_0007)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("stopped half-way")

    # Alembic records the new revision after the revision has run: the tables are there by then.
    monkeypatch.setattr(
        "alembic.runtime.migration.HeadMaintainer.update_to_step", fail, raising=True
    )
    with pytest.raises(RuntimeError, match="stopped half-way"):
        run_migrations(at_0007, REVISION)
    monkeypatch.undo()

    assert version(at_0007) == "0007"
    assert table_sql(at_0007) == before
    assert old_rows(at_0007) == stored

    run_migrations(at_0007, REVISION)
    assert version(at_0007) == REVISION
    assert old_rows(at_0007) == stored


def test_downgrade_signs_everyone_out_forgets_every_token_and_keeps_all_else(
    at_0007: Engine, tmp_path_factory: pytest.TempPathFactory
) -> None:
    stored = old_rows(at_0007)
    run_migrations(at_0007, REVISION)
    # Sign-ins, tokens, the stored hash and the wizard's mark do not hold the downgrade back.
    for sign_in in (SIGN_IN, OTHER_SIGN_IN):
        write(at_0007, "INSERT INTO sessions VALUES (?)", sign_in)
    for token in (NEVER_USED, USED):
        write(at_0007, "INSERT INTO api_tokens VALUES (?)", token)
    for setting in ACCESS_SETTINGS:
        write(at_0007, "INSERT INTO settings VALUES (?)", setting)
    assert sorted(rows(at_0007, "settings")) == sorted([*KEPT_SETTINGS, *ACCESS_SETTINGS])

    downgrade(at_0007, "0007")

    assert version(at_0007) == "0007"
    assert sorted(inspect(at_0007).get_table_names()) == sorted([*OLD_TABLES, "alembic_version"])
    # The two rows are gone; every other setting, the daily keys among them, is as it
    # was (ruling 168), and so is every row of every other table.
    assert rows(at_0007, "settings") == KEPT_SETTINGS
    assert old_rows(at_0007) == stored
    assert broken_references(at_0007) == []

    untouched = other_engine(tmp_path_factory)
    try:
        run_migrations(untouched, "0007")
        assert schema(at_0007) == schema(untouched)
        assert table_sql(at_0007).keys() == table_sql(untouched).keys()
    finally:
        untouched.dispose()

    # And up again: both tables come back empty, and everything else is still there.
    run_migrations(at_0007, REVISION)
    assert version(at_0007) == REVISION
    assert old_rows(at_0007) == stored
    assert rows(at_0007, "sessions") == [] and rows(at_0007, "api_tokens") == []


def test_downgrade_of_a_database_with_nothing_to_forget(at_0007: Engine) -> None:
    stored = old_rows(at_0007)
    run_migrations(at_0007, REVISION)

    downgrade(at_0007, "0007")

    assert version(at_0007) == "0007"
    assert old_rows(at_0007) == stored


def test_a_failed_downgrade_changes_nothing(
    at_0007: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_migrations(at_0007, REVISION)
    write(at_0007, "INSERT INTO sessions VALUES (?)", SIGN_IN)
    write(at_0007, "INSERT INTO api_tokens VALUES (?)", USED)
    for setting in ACCESS_SETTINGS:
        write(at_0007, "INSERT INTO settings VALUES (?)", setting)
    stored = old_rows(at_0007)
    before = table_sql(at_0007)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("stopped half-way")

    monkeypatch.setattr(
        "alembic.runtime.migration.HeadMaintainer.update_to_step", fail, raising=True
    )
    with pytest.raises(RuntimeError, match="stopped half-way"):
        downgrade(at_0007, "0007")
    monkeypatch.undo()

    assert version(at_0007) == REVISION
    assert table_sql(at_0007) == before
    assert old_rows(at_0007) == stored
    assert rows(at_0007, "sessions") == [SIGN_IN]
    assert rows(at_0007, "api_tokens") == [USED]
