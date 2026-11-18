"""Revision 0006 on a database that already holds notifications, trades, watchlists and pins.

The rows are written with plain SQL, as the earlier revisions stored them. Every
value is made up.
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
from test_migration_0005 import NEW_TABLES as TABLES_OF_0005
from test_migration_0005 import OLD_TABLES as TABLES_BEFORE_0005
from test_migration_0005 import fill_at_0004
from test_models import _schema as schema

from stocker.db.base import Base
from stocker.db.session import run_migrations

REVISION = "0006"

NEW_TABLES = ["fundamentals"]
OLD_TABLES = sorted([*TABLES_BEFORE_0005, *TABLES_OF_0005])

# Every column filled, with as many decimals as a figure can have; and an answer with
# nothing in it.
FULL = (8, "38190000000.000000000000000001", "EUR", "32.31", MOMENT, "made_up", MOMENT)
EMPTY = (7, None, None, None, MOMENT, "made_up", MOMENT)
COLUMNS = [
    ("instrument_id", "INTEGER", False),
    ("market_cap", "VARCHAR", True),
    ("market_cap_currency", "VARCHAR", True),
    ("trailing_pe", "VARCHAR", True),
    ("as_of", "DATETIME", False),
    ("provider", "VARCHAR", False),
    ("fetched_at", "DATETIME", False),
]


def old_rows(engine: Engine) -> dict[str, list[tuple[Any, ...]]]:
    return {table: rows(engine, table) for table in OLD_TABLES}


@pytest.fixture
def at_0005(engine: Engine) -> Engine:
    """A database at revision 0005 with a row in every table it has."""
    fill_at_0004(engine)
    run_migrations(engine, "0005")
    write(engine, "INSERT INTO dashboard_pins VALUES (?)", (1, 8, 0))
    for table in OLD_TABLES:
        assert rows(engine, table) != [], table
    return engine


def test_revision_0006_adds_one_table_and_changes_nothing_else(at_0005: Engine) -> None:
    assert version(at_0005) == "0005"
    stored = old_rows(at_0005)
    before = table_sql(at_0005)

    run_migrations(at_0005, REVISION)

    assert version(at_0005) == REVISION
    assert old_rows(at_0005) == stored
    after = table_sql(at_0005)
    assert {name: sql for name, sql in after.items() if name in before} == before
    assert sorted(set(inspect(at_0005).get_table_names()) - set(OLD_TABLES)) == [
        "alembic_version",
        *NEW_TABLES,
    ]
    assert rows(at_0005, "fundamentals") == []
    assert [
        (c["name"], str(c["type"]), c["nullable"])
        for c in inspect(at_0005).get_columns("fundamentals")
    ] == COLUMNS


def test_models_and_migrations_agree(engine: Engine) -> None:
    run_migrations(engine)

    assert version(engine) == REVISION
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={"compare_type": True, "compare_server_default": True}
        )
        assert compare_metadata(context, Base.metadata) == []
    assert set(NEW_TABLES) <= set(Base.metadata.tables)


def test_no_reference_is_broken(at_0005: Engine) -> None:
    run_migrations(at_0005, REVISION)

    assert foreign_keys(at_0005, "fundamentals") == [
        (
            "fk_fundamentals_instrument_id_instruments",
            ["instrument_id"],
            "instruments",
            "CASCADE",
        )
    ]
    assert inspect(at_0005).get_pk_constraint("fundamentals") == {
        "constrained_columns": ["instrument_id"],
        "name": "pk_fundamentals",
    }
    assert broken_references(at_0005) == []
    with at_0005.connect() as connection:
        assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1

    write(at_0005, "INSERT INTO fundamentals VALUES (?)", FULL)
    write(at_0005, "INSERT INTO fundamentals VALUES (?)", EMPTY)
    assert rows(at_0005, "fundamentals") == [EMPTY, FULL]
    with pytest.raises(IntegrityError):
        write(at_0005, "INSERT INTO fundamentals VALUES (?)", (99, *FULL[1:]))  # no instrument
    with pytest.raises(IntegrityError):
        write(at_0005, "INSERT INTO fundamentals VALUES (?)", FULL)  # one row an instrument
    for column in (4, 5, 6):  # when it was true, who said so, when it was fetched
        with pytest.raises(IntegrityError):
            write(
                at_0005,
                "INSERT INTO fundamentals VALUES (?)",
                tuple(None if n == column else value for n, value in enumerate(FULL)),
            )


def test_the_figures_of_a_deleted_instrument_go_with_it(engine: Engine) -> None:
    run_migrations(engine, REVISION)
    for instrument_id, ticker in ((7, "ZZZA"), (8, "ZZZB")):
        write(
            engine,
            "INSERT INTO instruments VALUES (?)",
            (instrument_id, "share", None, ticker, "Made-up plc", "GBP", 1, None, MOMENT, None),
        )
    write(engine, "INSERT INTO fundamentals VALUES (?)", FULL)
    write(engine, "INSERT INTO fundamentals VALUES (?)", EMPTY)

    write(engine, "DELETE FROM instruments WHERE id = 8")

    assert rows(engine, "fundamentals") == [EMPTY]


@pytest.mark.parametrize("start", ["0001", "0002", "0003", "0004", "0005"])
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


def test_a_failed_upgrade_changes_nothing(at_0005: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    stored = old_rows(at_0005)
    before = table_sql(at_0005)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("stopped half-way")

    # Alembic records the new revision after the revision has run: the table is there by then.
    monkeypatch.setattr(
        "alembic.runtime.migration.HeadMaintainer.update_to_step", fail, raising=True
    )
    with pytest.raises(RuntimeError, match="stopped half-way"):
        run_migrations(at_0005, REVISION)
    monkeypatch.undo()

    assert version(at_0005) == "0005"
    assert table_sql(at_0005) == before
    assert old_rows(at_0005) == stored

    run_migrations(at_0005, REVISION)
    assert version(at_0005) == REVISION
    assert old_rows(at_0005) == stored


def test_downgrade_restores_0005_and_loses_only_what_can_be_asked_for_again(
    at_0005: Engine, tmp_path_factory: pytest.TempPathFactory
) -> None:
    stored = old_rows(at_0005)
    run_migrations(at_0005, REVISION)
    # Stored figures do not hold the downgrade back: the source can be asked again.
    write(at_0005, "INSERT INTO fundamentals VALUES (?)", FULL)

    downgrade(at_0005, "0005")

    assert version(at_0005) == "0005"
    assert old_rows(at_0005) == stored
    assert sorted(inspect(at_0005).get_table_names()) == sorted([*OLD_TABLES, "alembic_version"])
    assert broken_references(at_0005) == []

    untouched = other_engine(tmp_path_factory)
    try:
        run_migrations(untouched, "0005")
        assert schema(at_0005) == schema(untouched)
        assert table_sql(at_0005).keys() == table_sql(untouched).keys()
    finally:
        untouched.dispose()

    # And up again: the table comes back empty, and everything else is still there.
    run_migrations(at_0005, REVISION)
    assert version(at_0005) == REVISION
    assert old_rows(at_0005) == stored
    assert rows(at_0005, "fundamentals") == []


def test_a_failed_downgrade_changes_nothing(
    at_0005: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_migrations(at_0005, REVISION)
    write(at_0005, "INSERT INTO fundamentals VALUES (?)", FULL)
    stored = old_rows(at_0005)
    before = table_sql(at_0005)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("stopped half-way")

    monkeypatch.setattr(
        "alembic.runtime.migration.HeadMaintainer.update_to_step", fail, raising=True
    )
    with pytest.raises(RuntimeError, match="stopped half-way"):
        downgrade(at_0005, "0005")
    monkeypatch.undo()

    assert version(at_0005) == REVISION
    assert table_sql(at_0005) == before
    assert old_rows(at_0005) == stored
    assert rows(at_0005, "fundamentals") == [FULL]
