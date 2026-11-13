"""Revision 0003 on a database that already holds a user's instruments and alerts.

The rows are written with plain SQL, as the earlier revisions stored them. Every
value is made up.
"""

from typing import Any

import pytest
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError
from test_migration_0002 import (
    ALERT,
    ALERT_TIMES,
    INSTRUMENT,
    LOG,
    LOG_REST,
    MOMENT,
    SYMBOL,
    broken_references,
    downgrade,
    foreign_keys,
    other_engine,
    rows,
    table_sql,
    version,
    write,
)
from test_models import _schema as schema

from stocker.db.session import run_migrations

REVISION = "0003"

# As revision 0002 stores them: resolved, with the provider's exchange code.
INSTRUMENT_0002 = (*INSTRUMENT, "XETR:VOW3")
SYMBOL_0002 = (*SYMBOL, "GER")
# A second instrument, which nothing holds an alert on.
SPARE = (8, "share", None, "ZZZT", "Made-up plc", "GBP", 100, None, MOMENT, None)

NEW_TABLES = [
    "corporate_actions",
    "fx_rates",
    "price_bars",
    "price_series",
    "provider_health",
    "provider_settings",
    "quotes_cache",
]
OLD_TABLES = [
    "alerts",
    "instrument_symbols",
    "instruments",
    "notification_log",
    "notifiers",
    "settings",
    "users",
]


def old_rows(engine: Engine) -> dict[str, list[tuple[Any, ...]]]:
    return {table: rows(engine, table) for table in OLD_TABLES}


STORED = {
    "alerts": [ALERT + ALERT_TIMES],
    "instrument_symbols": [SYMBOL_0002],
    "instruments": [INSTRUMENT_0002, SPARE],
    "notification_log": [LOG + LOG_REST],
    "notifiers": [(2, 1, "apprise", "Phone", "sealed-token", 1)],
    "settings": [(1, "made_up", '{"a": 1}')],
    "users": [(1, "local")],
}


@pytest.fixture
def at_0002(engine: Engine) -> Engine:
    """A database at revision 0002 with a row in every table it has."""
    run_migrations(engine, "0002")
    write(engine, "INSERT INTO users VALUES (1, 'local')")
    write(engine, "INSERT INTO instruments VALUES (?)", INSTRUMENT_0002)
    write(engine, "INSERT INTO instruments VALUES (?)", SPARE)
    write(engine, "INSERT INTO instrument_symbols VALUES (?)", SYMBOL_0002)
    write(engine, "INSERT INTO alerts VALUES (?)", ALERT + ALERT_TIMES)
    write(engine, "INSERT INTO notification_log VALUES (?)", LOG + LOG_REST)
    write(engine, "INSERT INTO notifiers VALUES (?)", STORED["notifiers"][0])
    write(engine, "INSERT INTO settings VALUES (?)", STORED["settings"][0])
    assert old_rows(engine) == STORED
    return engine


def fill_new_tables(engine: Engine) -> None:
    """One row in each of this revision's tables, for both instruments where it has one."""
    for instrument_id in (7, 8):
        write(
            engine,
            "INSERT INTO price_series VALUES (?)",
            (instrument_id, "1d", "2026-01-01", "fake", MOMENT),
        )
        write(
            engine,
            "INSERT INTO price_bars VALUES (?)",
            (instrument_id, "1d", "2026-01-02 00:00:00.000000", "1", "2", "0.5", "1.5", None),
        )
        write(
            engine,
            "INSERT INTO corporate_actions VALUES (?)",
            (
                None,
                instrument_id,
                "split",
                "2026-01-01",
                1,
                2,
                None,
                None,
                "fake",
                "applied",
                MOMENT,
            ),
        )
        write(
            engine,
            "INSERT INTO quotes_cache VALUES (?)",
            (instrument_id, "1.5", "EUR", None, MOMENT, None, None, None, None, "fake", MOMENT),
        )
    write(
        engine,
        "INSERT INTO fx_rates VALUES (?)",
        (None, "EUR", "GBP", "daily", "2026-01-03", "2026-01-02", "0.85", "fake", MOMENT),
    )
    write(
        engine,
        "INSERT INTO provider_settings VALUES (?)",
        ("made_up", None, "sealed-token", "{}", None, MOMENT),
    )
    write(
        engine,
        "INSERT INTO provider_health VALUES (?)",
        ("made_up", "ok", 0, MOMENT, None, None, None),
    )


def test_upgrade_from_0002_keeps_every_row(at_0002: Engine) -> None:
    assert version(at_0002) == "0002"
    before = table_sql(at_0002)

    run_migrations(at_0002, REVISION)

    assert version(at_0002) == REVISION
    assert old_rows(at_0002) == STORED
    # No existing table was rebuilt or altered.
    after = table_sql(at_0002)
    assert {name: sql for name, sql in after.items() if name in before} == before
    assert sorted(set(inspect(at_0002).get_table_names()) - set(OLD_TABLES)) == [
        "alembic_version",
        *NEW_TABLES,
    ]
    for table in NEW_TABLES:
        assert rows(at_0002, table) == []


def test_upgrade_from_0002_keeps_the_foreign_keys_whole(at_0002: Engine) -> None:
    run_migrations(at_0002, REVISION)

    assert foreign_keys(at_0002, "alerts") == [
        ("fk_alerts_instrument_id_instruments", ["instrument_id"], "instruments", "RESTRICT"),
        ("fk_alerts_user_id_users", ["user_id"], "users", None),
    ]
    for table in ("price_series", "price_bars", "corporate_actions", "quotes_cache"):
        assert foreign_keys(at_0002, table) == [
            (f"fk_{table}_instrument_id_instruments", ["instrument_id"], "instruments", "CASCADE")
        ]
    for table in ("fx_rates", "provider_settings", "provider_health"):
        assert foreign_keys(at_0002, table) == []
    assert broken_references(at_0002) == []
    with at_0002.connect() as connection:
        assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1

    # The new tables hang on the instruments that were there before.
    fill_new_tables(at_0002)
    with pytest.raises(IntegrityError):
        write(at_0002, "DELETE FROM instruments WHERE id = 7")  # it has an alert
    write(at_0002, "DELETE FROM instruments WHERE id = 8")
    for table in ("price_series", "price_bars", "corporate_actions", "quotes_cache"):
        assert [row for row in rows(at_0002, table) if 8 in row[:2]] == [], table
        assert len(rows(at_0002, table)) == 1, table
    with pytest.raises(IntegrityError):
        write(
            at_0002,
            "INSERT INTO price_series VALUES (?)",
            (99, "1d", "2026-01-01", "fake", MOMENT),
        )


def test_the_unique_rules_have_their_full_names(at_0002: Engine) -> None:
    run_migrations(at_0002, REVISION)
    inspector = inspect(at_0002)

    assert [
        (u["name"], u["column_names"])
        for u in inspector.get_unique_constraints("corporate_actions")
    ] == [("uq_corporate_actions_instrument_type_ex_date", ["instrument_id", "type", "ex_date"])]
    assert [
        (u["name"], u["column_names"]) for u in inspector.get_unique_constraints("fx_rates")
    ] == [("uq_fx_rates_pair_kind_on_date", ["base", "quote", "kind", "on_date"])]


@pytest.mark.parametrize("start", ["0001", "0002"])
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


def test_a_failed_upgrade_changes_nothing(at_0002: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    before = table_sql(at_0002)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("stopped half-way")

    # Alembic records the new revision after the revision has run: every table exists by then.
    monkeypatch.setattr(
        "alembic.runtime.migration.HeadMaintainer.update_to_step", fail, raising=True
    )
    with pytest.raises(RuntimeError, match="stopped half-way"):
        run_migrations(at_0002, REVISION)
    monkeypatch.undo()

    assert version(at_0002) == "0002"
    assert table_sql(at_0002) == before
    assert old_rows(at_0002) == STORED

    run_migrations(at_0002, REVISION)
    assert version(at_0002) == REVISION
    assert old_rows(at_0002) == STORED


def test_downgrade_to_0002_keeps_the_earlier_rows(
    at_0002: Engine, tmp_path_factory: pytest.TempPathFactory
) -> None:
    before = table_sql(at_0002)
    run_migrations(at_0002, REVISION)
    fill_new_tables(at_0002)

    downgrade(at_0002, "0002")

    assert version(at_0002) == "0002"
    assert old_rows(at_0002) == STORED
    assert table_sql(at_0002) == before
    assert broken_references(at_0002) == []
    with pytest.raises(IntegrityError):
        write(at_0002, "DELETE FROM instruments WHERE id = 7")

    untouched = other_engine(tmp_path_factory)
    try:
        run_migrations(untouched, "0002")
        assert schema(at_0002) == schema(untouched)
    finally:
        untouched.dispose()

    # And up again: the tables come back, empty.
    run_migrations(at_0002, REVISION)
    assert version(at_0002) == REVISION
    assert old_rows(at_0002) == STORED
    for table in NEW_TABLES:
        assert rows(at_0002, table) == []


def test_downgrade_all_the_way_to_0001_from_a_database_with_data(at_0002: Engine) -> None:
    run_migrations(at_0002, REVISION)
    fill_new_tables(at_0002)

    downgrade(at_0002, "0001")

    assert version(at_0002) == "0001"
    assert rows(at_0002, "instruments") == [INSTRUMENT, SPARE[:-1]]
    assert rows(at_0002, "alerts") == [ALERT + ALERT_TIMES]
    assert set(inspect(at_0002).get_table_names()) == {*OLD_TABLES, "alembic_version"}
