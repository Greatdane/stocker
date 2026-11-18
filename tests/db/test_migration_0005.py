"""Revision 0005 on a database that already holds notifications, trades and watchlists.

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
    ALERT,
    ALERT_TIMES,
    LOG,
    LOG_REST,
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
from test_migration_0003 import (
    INSTRUMENT_0002,
    SPARE,
    STORED,
    SYMBOL_0002,
    fill_new_tables,
)
from test_migration_0004 import DIVIDEND, TRADE, WATCHLIST_ITEM, fill_portfolio_and_watchlist
from test_migration_0004 import NEW_TABLES as TABLES_OF_0004
from test_migration_0004 import OLD_TABLES as TABLES_BEFORE_0004
from test_models import _schema as schema

from stocker.db.base import Base
from stocker.db.session import run_migrations

REVISION = "0005"

NEW_TABLES = ["dashboard_pins"]
OLD_TABLES = sorted([*TABLES_BEFORE_0004, *TABLES_OF_0004])

# A second notification, sent through a notifier, that failed and was read: every
# column of the table that can be empty is filled in one row or the other.
FAILED_LOG = (
    6,
    None,
    MOMENT,
    "target_reached",
    "0.000000000000000001",
    "Phone",
    "Made-up AG reached 76.40",
    "It rose.",
    0,
    "TimeoutError: timed out",
    MOMENT,
)
# What only this revision can hold: a notification that is not about a price.
NO_PRICE_LOG = (9, None, MOMENT, "split_applied", None, "in_app", "A split", "Two for one.", 1)
NO_PRICE_REST = (None, None)


def old_rows(engine: Engine) -> dict[str, list[tuple[Any, ...]]]:
    return {table: rows(engine, table) for table in OLD_TABLES}


def price_column(engine: Engine) -> dict[str, Any]:
    return next(c for c in inspect(engine).get_columns("notification_log") if c["name"] == "price")


@pytest.fixture
def at_0004(engine: Engine) -> Engine:
    """A database at revision 0004 with a row in every table it has."""
    run_migrations(engine, "0004")
    write(engine, "INSERT INTO users VALUES (1, 'local')")
    write(engine, "INSERT INTO instruments VALUES (?)", INSTRUMENT_0002)
    write(engine, "INSERT INTO instruments VALUES (?)", SPARE)
    write(engine, "INSERT INTO instrument_symbols VALUES (?)", SYMBOL_0002)
    # The alert as revision 0004 stores it: its last column says no split is worked in.
    write(engine, "INSERT INTO alerts VALUES (?)", (*ALERT, *ALERT_TIMES, None))
    write(engine, "INSERT INTO notification_log VALUES (?)", LOG + LOG_REST)
    write(engine, "INSERT INTO notification_log VALUES (?)", FAILED_LOG)
    write(engine, "INSERT INTO notifiers VALUES (?)", STORED["notifiers"][0])
    write(engine, "INSERT INTO settings VALUES (?)", STORED["settings"][0])
    fill_new_tables(engine)
    fill_portfolio_and_watchlist(engine)
    write(engine, "INSERT INTO transactions VALUES (?)", TRADE)
    write(engine, "INSERT INTO dividends VALUES (?)", DIVIDEND)
    write(engine, "INSERT INTO watchlist_items VALUES (?)", WATCHLIST_ITEM)
    for table in OLD_TABLES:
        assert rows(engine, table) != [], table
    return engine


def test_revision_0005_upgrades_a_database_with_notifications_and_keeps_them(
    at_0004: Engine,
) -> None:
    assert version(at_0004) == "0004"
    stored = old_rows(at_0004)
    assert stored["notification_log"] == [LOG + LOG_REST, FAILED_LOG]
    before = table_sql(at_0004)
    columns_before = [c["name"] for c in inspect(at_0004).get_columns("notification_log")]
    assert price_column(at_0004)["nullable"] is False

    run_migrations(at_0004, REVISION)

    assert version(at_0004) == REVISION
    # Every stored row of every table is as it was, the notifications among them:
    # same ids, same columns in the same order, same values.
    assert old_rows(at_0004) == stored
    assert [c["name"] for c in inspect(at_0004).get_columns("notification_log")] == columns_before
    assert price_column(at_0004)["nullable"] is True
    # No table but notification_log was rebuilt or altered.
    after = table_sql(at_0004)
    assert {
        name: sql for name, sql in after.items() if name in before and name != "notification_log"
    } == {name: sql for name, sql in before.items() if name != "notification_log"}
    assert sorted(set(inspect(at_0004).get_table_names()) - set(OLD_TABLES)) == [
        "alembic_version",
        *NEW_TABLES,
    ]
    assert rows(at_0004, "dashboard_pins") == []


def test_a_notification_can_be_stored_without_a_price_only_after_the_upgrade(
    at_0004: Engine,
) -> None:
    with pytest.raises(IntegrityError):
        write(at_0004, "INSERT INTO notification_log VALUES (?)", NO_PRICE_LOG + NO_PRICE_REST)

    run_migrations(at_0004, REVISION)

    write(at_0004, "INSERT INTO notification_log VALUES (?)", NO_PRICE_LOG + NO_PRICE_REST)
    assert rows(at_0004, "notification_log")[-1] == NO_PRICE_LOG + NO_PRICE_REST
    # The next id is past the stored ones: the rebuilt table did not start again at 1.
    write(
        at_0004,
        "INSERT INTO notification_log (sent_at, cause, channel, title, body, delivered) VALUES (?)",
        (MOMENT, "split_applied", "in_app", "Another", "Three for one.", 1),
    )
    assert rows(at_0004, "notification_log")[-1][0] == 10


def test_models_and_migrations_agree(engine: Engine) -> None:
    run_migrations(engine)

    assert version(engine) == REVISION
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={"compare_type": True, "compare_server_default": True}
        )
        assert compare_metadata(context, Base.metadata) == []
    assert set(NEW_TABLES) <= set(Base.metadata.tables)


def test_no_reference_is_broken(at_0004: Engine) -> None:
    run_migrations(at_0004, REVISION)

    # The rebuilt table still hangs on its alert, and still outlives it.
    assert foreign_keys(at_0004, "notification_log") == [
        ("fk_notification_log_alert_id_alerts", ["alert_id"], "alerts", "SET NULL")
    ]
    assert inspect(at_0004).get_pk_constraint("notification_log") == {
        "constrained_columns": ["id"],
        "name": "pk_notification_log",
    }
    assert foreign_keys(at_0004, "dashboard_pins") == [
        (
            "fk_dashboard_pins_instrument_id_instruments",
            ["instrument_id"],
            "instruments",
            "CASCADE",
        ),
        ("fk_dashboard_pins_user_id_users", ["user_id"], "users", None),
    ]
    assert inspect(at_0004).get_pk_constraint("dashboard_pins") == {
        "constrained_columns": ["user_id", "instrument_id"],
        "name": "pk_dashboard_pins",
    }
    assert broken_references(at_0004) == []
    with at_0004.connect() as connection:
        assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1

    with pytest.raises(IntegrityError):
        write(at_0004, "INSERT INTO dashboard_pins VALUES (?)", (1, 99, 0))  # no such instrument
    with pytest.raises(IntegrityError):
        write(at_0004, "INSERT INTO dashboard_pins VALUES (?)", (99, 8, 0))  # no such user
    write(at_0004, "INSERT INTO dashboard_pins VALUES (?)", (1, 8, 0))
    with pytest.raises(IntegrityError):
        write(at_0004, "INSERT INTO dashboard_pins VALUES (?)", (1, 8, 1))  # pinned already
    # The place in the order is 0 unless told.
    write(at_0004, "INSERT INTO dashboard_pins (user_id, instrument_id) VALUES (?)", (1, 7))
    assert rows(at_0004, "dashboard_pins") == [(1, 8, 0), (1, 7, 0)]

    # Deleting the alert leaves its notification, with no alert, as before the rebuild.
    write(at_0004, "DELETE FROM alerts WHERE id = 3")
    assert [row[:2] for row in rows(at_0004, "notification_log")] == [(5, None), (6, None)]


def test_the_pin_of_a_deleted_instrument_goes_with_it(engine: Engine) -> None:
    run_migrations(engine, REVISION)
    write(engine, "INSERT INTO users VALUES (1, 'local')")
    for instrument_id, ticker in ((7, "ZZZA"), (8, "ZZZB")):
        write(
            engine,
            "INSERT INTO instruments VALUES (?)",
            (instrument_id, "share", None, ticker, "Made-up plc", "GBP", 1, None, MOMENT, None),
        )
        write(engine, "INSERT INTO dashboard_pins VALUES (?)", (1, instrument_id, instrument_id))

    write(engine, "DELETE FROM instruments WHERE id = 8")

    assert rows(engine, "dashboard_pins") == [(1, 7, 7)]


@pytest.mark.parametrize("start", ["0001", "0002", "0003", "0004"])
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


def test_a_failed_upgrade_changes_nothing(at_0004: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    stored = old_rows(at_0004)
    before = table_sql(at_0004)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("stopped half-way")

    # Alembic records the new revision after the revision has run: the table is rebuilt by then.
    monkeypatch.setattr(
        "alembic.runtime.migration.HeadMaintainer.update_to_step", fail, raising=True
    )
    with pytest.raises(RuntimeError, match="stopped half-way"):
        run_migrations(at_0004, REVISION)
    monkeypatch.undo()

    assert version(at_0004) == "0004"
    assert table_sql(at_0004) == before
    assert old_rows(at_0004) == stored

    run_migrations(at_0004, REVISION)
    assert version(at_0004) == REVISION
    assert old_rows(at_0004) == stored


def test_downgrade_restores_0004_and_keeps_every_notification(
    at_0004: Engine, tmp_path_factory: pytest.TempPathFactory
) -> None:
    stored = old_rows(at_0004)
    run_migrations(at_0004, REVISION)
    # A pin does not hold the downgrade back: it is only a place on the dashboard.
    write(at_0004, "INSERT INTO dashboard_pins VALUES (?)", (1, 8, 0))

    downgrade(at_0004, "0004")

    assert version(at_0004) == "0004"
    assert old_rows(at_0004) == stored
    assert sorted(inspect(at_0004).get_table_names()) == sorted([*OLD_TABLES, "alembic_version"])
    assert price_column(at_0004)["nullable"] is False
    assert broken_references(at_0004) == []
    assert foreign_keys(at_0004, "notification_log") == [
        ("fk_notification_log_alert_id_alerts", ["alert_id"], "alerts", "SET NULL")
    ]

    untouched = other_engine(tmp_path_factory)
    try:
        run_migrations(untouched, "0004")
        assert schema(at_0004) == schema(untouched)
        assert table_sql(at_0004).keys() == table_sql(untouched).keys()
    finally:
        untouched.dispose()

    # And up again: the table comes back empty, and the notifications are still there.
    run_migrations(at_0004, REVISION)
    assert version(at_0004) == REVISION
    assert old_rows(at_0004) == stored
    assert rows(at_0004, "dashboard_pins") == []


def test_downgrade_is_refused_while_a_notification_has_no_price(at_0004: Engine) -> None:
    run_migrations(at_0004, REVISION)
    write(at_0004, "INSERT INTO notification_log VALUES (?)", NO_PRICE_LOG + NO_PRICE_REST)
    write(at_0004, "INSERT INTO dashboard_pins VALUES (?)", (1, 8, 0))
    before = table_sql(at_0004)
    stored = old_rows(at_0004)

    with pytest.raises(RuntimeError, match="1 notification"):
        downgrade(at_0004, "0004")

    assert version(at_0004) == REVISION
    assert table_sql(at_0004) == before
    assert old_rows(at_0004) == stored
    assert rows(at_0004, "dashboard_pins") == [(1, 8, 0)]
    assert price_column(at_0004)["nullable"] is True

    # Once it is deleted the downgrade goes through.
    write(at_0004, "DELETE FROM notification_log WHERE id = 9")
    downgrade(at_0004, "0004")
    assert version(at_0004) == "0004"
    assert rows(at_0004, "notification_log") == [LOG + LOG_REST, FAILED_LOG]
