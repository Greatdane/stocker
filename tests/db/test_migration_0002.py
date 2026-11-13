"""Revision 0002 on a database that already holds a user's instruments and alerts.

The rows are written with plain SQL, as revision 0001 stored them, so the test
keeps meaning the same thing as the models move on. Every value is made up.

Every upgrade here stops at this revision, so the tests keep saying what this
revision does as later ones are added.
"""

from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError, OperationalError
from test_models import _schema as schema

from stocker.config import Settings
from stocker.db import session as session_module
from stocker.db.session import (
    MIGRATIONS_DIR,
    MigrationError,
    make_engine,
    run_migrations,
    schema_change,
)

REVISION = "0002"
MOMENT = "2026-01-02 15:00:00.000000"

INSTRUMENT = (7, "share", None, "VOW3.DE", "Made-up AG", "EUR", 1, None, MOMENT)
SYMBOL = (7, "yfinance", "VOW3.DE")
ALERT = (3, 1, 7, "price", "rises_to", "76", "76", "spend", "2", 60, "active", "Sell half")
ALERT_TIMES = (MOMENT, None)
LOG = (5, 3, MOMENT, "target_reached", "76.40", "in_app", "Made-up AG reached 76.40", "It rose.")
LOG_REST = (1, None, None)


def write(engine: Engine, statement: str, values: tuple[Any, ...] = ()) -> None:
    names = {f"v{n}": value for n, value in enumerate(values)}
    placeholders = ", ".join(f":{name}" for name in names)
    with engine.begin() as connection:
        connection.execute(text(statement.replace("?", placeholders)), names)


def rows(engine: Engine, table: str) -> list[tuple[Any, ...]]:
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(text(f"SELECT * FROM {table}"))]


def version(engine: Engine) -> str:
    with engine.connect() as connection:
        found: str = connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()
        return found


def foreign_keys(engine: Engine, table: str) -> list[tuple[Any, ...]]:
    return sorted(
        (
            fk["name"],
            fk["constrained_columns"],
            fk["referred_table"],
            fk["options"].get("ondelete"),
        )
        for fk in inspect(engine).get_foreign_keys(table)
    )


def broken_references(engine: Engine) -> list[tuple[Any, ...]]:
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(text("PRAGMA foreign_key_check"))]


def table_sql(engine: Engine) -> dict[str, str]:
    """How SQLite says each table and index is built, word for word."""
    with engine.connect() as connection:
        found = connection.execute(
            text("SELECT name, sql FROM sqlite_master WHERE name != 'alembic_version'")
        )
        return {name: sql for name, sql in found}


def other_engine(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    """An engine on a second, empty data directory."""
    return make_engine(Settings(data_dir=tmp_path_factory.mktemp("other"), provider="fake"))


def downgrade(engine: Engine, revision: str) -> None:
    config = Config()
    config.set_main_option("script_location", MIGRATIONS_DIR.as_posix())
    with schema_change(engine) as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, revision)


@pytest.fixture
def plan_1(engine: Engine) -> Engine:
    """A database at revision 0001 with an instrument, its alert and a notification."""
    run_migrations(engine, "0001")
    write(engine, "INSERT INTO users VALUES (1, 'local')")
    write(engine, "INSERT INTO instruments VALUES (?)", INSTRUMENT)
    write(engine, "INSERT INTO instrument_symbols VALUES (?)", SYMBOL)
    write(engine, "INSERT INTO alerts VALUES (?)", ALERT + ALERT_TIMES)
    write(engine, "INSERT INTO notification_log VALUES (?)", LOG + LOG_REST)
    return engine


def test_upgrade_from_0001_keeps_rows_and_their_alerts(plan_1: Engine) -> None:
    assert version(plan_1) == "0001"

    run_migrations(plan_1, REVISION)

    assert version(plan_1) == "0002"
    # The new columns come last and are empty: the identity is not known yet.
    assert rows(plan_1, "instruments") == [(*INSTRUMENT, None)]
    assert rows(plan_1, "instrument_symbols") == [(*SYMBOL, None)]
    assert rows(plan_1, "alerts") == [ALERT + ALERT_TIMES]
    assert rows(plan_1, "notification_log") == [LOG + LOG_REST]
    assert rows(plan_1, "users") == [(1, "local")]


def test_upgrade_from_0001_keeps_the_foreign_keys_whole(plan_1: Engine) -> None:
    run_migrations(plan_1, REVISION)

    assert foreign_keys(plan_1, "alerts") == [
        ("fk_alerts_instrument_id_instruments", ["instrument_id"], "instruments", "RESTRICT"),
        ("fk_alerts_user_id_users", ["user_id"], "users", None),
    ]
    assert foreign_keys(plan_1, "instrument_symbols") == [
        (
            "fk_instrument_symbols_instrument_id_instruments",
            ["instrument_id"],
            "instruments",
            "CASCADE",
        )
    ]
    assert foreign_keys(plan_1, "notification_log") == [
        ("fk_notification_log_alert_id_alerts", ["alert_id"], "alerts", "SET NULL")
    ]
    assert broken_references(plan_1) == []
    assert "_alembic_tmp_instruments" not in inspect(plan_1).get_table_names()

    # And they are enforced, on the rows that were there before.
    with pytest.raises(IntegrityError):
        write(plan_1, "DELETE FROM instruments WHERE id = 7")
    with pytest.raises(IntegrityError):
        write(plan_1, "UPDATE alerts SET instrument_id = 99 WHERE id = 3")
    write(plan_1, "DELETE FROM alerts WHERE id = 3")
    assert rows(plan_1, "notification_log") == [(LOG[0], None, *LOG[2:], *LOG_REST)]
    write(plan_1, "DELETE FROM instruments WHERE id = 7")
    assert rows(plan_1, "instrument_symbols") == []


def test_an_upgraded_database_is_built_like_a_new_one(
    plan_1: Engine, tmp_path_factory: pytest.TempPathFactory
) -> None:
    run_migrations(plan_1, REVISION)
    fresh = other_engine(tmp_path_factory)
    try:
        run_migrations(fresh, REVISION)
        assert schema(plan_1) == schema(fresh)
    finally:
        fresh.dispose()


def test_upgrade_gives_the_new_rules(plan_1: Engine) -> None:
    run_migrations(plan_1, REVISION)

    write(plan_1, "UPDATE instruments SET quote_unit_scale = 1000, canonical_id = 'XETR:VOW3'")
    with pytest.raises(IntegrityError):
        write(plan_1, "UPDATE instruments SET quote_unit_scale = 0")
    second = (8, *INSTRUMENT[1:], "XETR:VOW3")
    with pytest.raises(IntegrityError):
        write(plan_1, "INSERT INTO instruments VALUES (?)", second)
    # Any number of instruments may be waiting for an identity.
    write(plan_1, "INSERT INTO instruments VALUES (?)", (8, *INSTRUMENT[1:], None))
    write(plan_1, "INSERT INTO instruments VALUES (?)", (9, *INSTRUMENT[1:], None))


def test_migrating_leaves_foreign_keys_enforced_on_every_connection(plan_1: Engine) -> None:
    run_migrations(plan_1, REVISION)
    with plan_1.connect() as first, plan_1.connect() as second:
        assert first.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
        assert second.execute(text("PRAGMA foreign_keys")).scalar_one() == 1


def test_a_failed_upgrade_changes_nothing(plan_1: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    before = table_sql(plan_1)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("stopped half-way")

    # Alembic records the new revision after the revision has run: every table is rebuilt by then.
    monkeypatch.setattr(
        "alembic.runtime.migration.HeadMaintainer.update_to_step", fail, raising=True
    )
    with pytest.raises(RuntimeError, match="stopped half-way"):
        run_migrations(plan_1, REVISION)
    monkeypatch.undo()

    assert version(plan_1) == "0001"
    assert table_sql(plan_1) == before
    assert rows(plan_1, "instruments") == [INSTRUMENT]
    assert rows(plan_1, "alerts") == [ALERT + ALERT_TIMES]
    with plan_1.connect() as connection:
        assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1

    run_migrations(plan_1, REVISION)
    assert version(plan_1) == "0002"
    assert rows(plan_1, "instruments") == [(*INSTRUMENT, None)]


def test_a_reference_to_a_missing_row_stops_the_migration(plan_1: Engine) -> None:
    # Only a tool that does not enforce foreign keys can leave such a row behind.
    with plan_1.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.exec_driver_sql("INSERT INTO instrument_symbols VALUES (99, 'yfinance', 'ZZZT')")
        connection.commit()
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    before = table_sql(plan_1)

    with pytest.raises(MigrationError, match="instrument_symbols"):
        run_migrations(plan_1, REVISION)

    assert version(plan_1) == "0001"
    assert table_sql(plan_1) == before
    assert rows(plan_1, "instruments") == [INSTRUMENT]


def dangle(engine: Engine) -> None:
    """Leave a symbol that refers to no instrument, as only an outside tool can."""
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.exec_driver_sql(
            "INSERT INTO instrument_symbols (instrument_id, provider, symbol)"
            " VALUES (99, 'yfinance', 'ZZZT')"
        )
        connection.commit()
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")


def test_an_upgrade_from_0002_also_refuses_a_reference_to_a_missing_row(plan_1: Engine) -> None:
    run_migrations(plan_1, REVISION)
    dangle(plan_1)
    before = table_sql(plan_1)

    # The revisions after 0002 rebuild nothing, and the check runs all the same.
    with pytest.raises(MigrationError, match="instrument_symbols"):
        run_migrations(plan_1)

    assert version(plan_1) == "0002"
    assert table_sql(plan_1) == before


def test_a_database_that_needs_no_change_is_not_checked_or_written(
    plan_1: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_migrations(plan_1)
    head = version(plan_1)
    dangle(plan_1)

    def no_schema_change(_engine: Engine) -> None:
        raise AssertionError("nothing is pending, so nothing may be opened for change")

    monkeypatch.setattr("stocker.db.session.schema_change", no_schema_change)
    run_migrations(plan_1)
    run_migrations(plan_1, head)

    assert version(plan_1) == head
    assert len(broken_references(plan_1)) == 1


def test_a_database_that_needs_no_change_is_opened_while_another_process_writes(
    plan_1: Engine,
) -> None:
    run_migrations(plan_1)
    with plan_1.connect() as writer:
        # Another Stocker in the middle of a write: it holds the one write lock.
        writer.exec_driver_sql("BEGIN IMMEDIATE")
        writer.exec_driver_sql("UPDATE alerts SET note = 'being written'")
        run_migrations(plan_1)
        # What taking the write lock would have met.
        with plan_1.connect() as second, pytest.raises(OperationalError, match="locked"):
            second.exec_driver_sql("PRAGMA busy_timeout = 0")
            second.exec_driver_sql("BEGIN IMMEDIATE")
        writer.rollback()


def test_a_pending_upgrade_is_all_that_opens_the_database_for_change(
    plan_1: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    real = session_module.schema_change

    def counting(engine: Engine) -> Any:
        opened.append(version(engine))
        return real(engine)

    monkeypatch.setattr("stocker.db.session.schema_change", counting)
    run_migrations(plan_1, "0001")
    run_migrations(plan_1, REVISION)
    run_migrations(plan_1, REVISION)
    run_migrations(plan_1)
    run_migrations(plan_1)

    assert opened == ["0001", "0002"]


def test_downgrade_to_0001_keeps_rows_and_their_alerts(
    plan_1: Engine, tmp_path_factory: pytest.TempPathFactory
) -> None:
    run_migrations(plan_1, REVISION)
    write(plan_1, "UPDATE instruments SET canonical_id = 'XETR:VOW3'")
    write(plan_1, "UPDATE instrument_symbols SET exchange_code = 'GER'")

    downgrade(plan_1, "0001")

    assert version(plan_1) == "0001"
    assert rows(plan_1, "instruments") == [INSTRUMENT]
    assert rows(plan_1, "instrument_symbols") == [SYMBOL]
    assert rows(plan_1, "alerts") == [ALERT + ALERT_TIMES]
    assert rows(plan_1, "notification_log") == [LOG + LOG_REST]
    assert broken_references(plan_1) == []
    with pytest.raises(IntegrityError):
        write(plan_1, "DELETE FROM instruments WHERE id = 7")
    with pytest.raises(IntegrityError):
        write(plan_1, "UPDATE instruments SET quote_unit_scale = 1000")

    at_0001 = other_engine(tmp_path_factory)
    try:
        run_migrations(at_0001, "0001")
        assert schema(plan_1) == schema(at_0001)
    finally:
        at_0001.dispose()

    # And up again.
    run_migrations(plan_1, REVISION)
    assert rows(plan_1, "instruments") == [(*INSTRUMENT, None)]
    assert rows(plan_1, "alerts") == [ALERT + ALERT_TIMES]


def test_downgrade_refuses_a_scale_revision_0001_cannot_hold(plan_1: Engine) -> None:
    run_migrations(plan_1, REVISION)
    write(plan_1, "UPDATE instruments SET quote_unit_scale = 1000")
    before = table_sql(plan_1)

    with pytest.raises(RuntimeError, match="1000"):
        downgrade(plan_1, "0001")

    assert version(plan_1) == "0002"
    assert table_sql(plan_1) == before
    assert rows(plan_1, "instruments") == [(*INSTRUMENT[:6], 1000, *INSTRUMENT[7:], None)]
    assert rows(plan_1, "alerts") == [ALERT + ALERT_TIMES]
