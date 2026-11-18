"""Revision 0004 on a database that already holds instruments, alerts and fetched data.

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
from test_migration_0003 import NEW_TABLES as TABLES_OF_0003
from test_migration_0003 import OLD_TABLES as TABLES_OF_0002
from test_models import _schema as schema

from stocker.db.base import Base
from stocker.db.session import run_migrations

REVISION = "0004"

NEW_TABLES = ["dividends", "portfolios", "transactions", "watchlist_items", "watchlists"]
OLD_TABLES = sorted([*TABLES_OF_0002, *TABLES_OF_0003])

PORTFOLIO = (4, 1, "Made-up broker", "fifo", "", 0, MOMENT)
TRADE = (
    None,
    1,
    4,
    8,
    "buy",
    "2026-01-05",
    "0.000000000000000001",
    "12.50",
    "0",
    "GBP",
    "GBP",
    None,
    None,
    "",
    MOMENT,
)
DIVIDEND = (
    None,
    4,
    8,
    "2026-02-20",
    None,
    "GBP",
    "0.10",
    "3",
    "0.30",
    "0",
    "GBP",
    "0.30",
    "auto",
    "estimated",
    None,
    MOMENT,
    MOMENT,
)


def old_rows(engine: Engine) -> dict[str, list[tuple[Any, ...]]]:
    return {table: rows(engine, table) for table in OLD_TABLES}


def with_the_new_column(stored: dict[str, list[tuple[Any, ...]]]) -> dict[str, Any]:
    """The same rows, each alert with its new column, which is empty."""
    return stored | {"alerts": [(*row, None) for row in stored["alerts"]]}


@pytest.fixture
def at_0003(engine: Engine) -> Engine:
    """A database at revision 0003 with a row in every table it has."""
    run_migrations(engine, "0003")
    write(engine, "INSERT INTO users VALUES (1, 'local')")
    write(engine, "INSERT INTO instruments VALUES (?)", INSTRUMENT_0002)
    write(engine, "INSERT INTO instruments VALUES (?)", SPARE)
    write(engine, "INSERT INTO instrument_symbols VALUES (?)", SYMBOL_0002)
    write(engine, "INSERT INTO alerts VALUES (?)", ALERT + ALERT_TIMES)
    write(engine, "INSERT INTO notification_log VALUES (?)", STORED["notification_log"][0])
    write(engine, "INSERT INTO notifiers VALUES (?)", STORED["notifiers"][0])
    write(engine, "INSERT INTO settings VALUES (?)", STORED["settings"][0])
    fill_new_tables(engine)
    for table in OLD_TABLES:
        assert rows(engine, table) != [], table
    return engine


def fill_portfolio_and_watchlist(engine: Engine) -> None:
    """A portfolio and a watchlist with nothing in either."""
    write(engine, "INSERT INTO portfolios VALUES (?)", PORTFOLIO)
    write(engine, "INSERT INTO watchlists VALUES (?)", (6, 1, "Made-up list", 0, MOMENT))


def test_upgrade_adds_five_tables_and_one_column_and_changes_no_stored_row(
    at_0003: Engine,
) -> None:
    assert version(at_0003) == "0003"
    stored = old_rows(at_0003)
    before = table_sql(at_0003)
    columns_before = [c["name"] for c in inspect(at_0003).get_columns("alerts")]

    run_migrations(at_0003, REVISION)

    assert version(at_0003) == REVISION
    assert old_rows(at_0003) == with_the_new_column(stored)
    # No table but alerts was rebuilt or altered, and alerts only gained a column.
    after = table_sql(at_0003)
    assert {name: sql for name, sql in after.items() if name in before and name != "alerts"} == {
        name: sql for name, sql in before.items() if name != "alerts"
    }
    assert [c["name"] for c in inspect(at_0003).get_columns("alerts")] == [
        *columns_before,
        "split_adjusted_through",
    ]
    assert sorted(set(inspect(at_0003).get_table_names()) - set(OLD_TABLES)) == [
        "alembic_version",
        *NEW_TABLES,
    ]
    for table in NEW_TABLES:
        assert rows(at_0003, table) == []


def test_an_alert_stored_before_has_no_split_adjusted_through(at_0003: Engine) -> None:
    run_migrations(at_0003, REVISION)

    with at_0003.connect() as connection:
        found = connection.execute(text("SELECT id, split_adjusted_through FROM alerts")).all()
    assert [tuple(row) for row in found] == [(3, None)]
    column = next(
        c for c in inspect(at_0003).get_columns("alerts") if c["name"] == "split_adjusted_through"
    )
    assert column["nullable"] is True and column["default"] is None


def test_models_and_migrations_agree(engine: Engine) -> None:
    run_migrations(engine)

    assert version(engine) == REVISION
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={"compare_type": True, "compare_server_default": True}
        )
        assert compare_metadata(context, Base.metadata) == []
    assert set(NEW_TABLES) <= set(Base.metadata.tables)


def test_no_reference_is_broken(at_0003: Engine) -> None:
    run_migrations(at_0003, REVISION)

    assert foreign_keys(at_0003, "alerts") == [
        ("fk_alerts_instrument_id_instruments", ["instrument_id"], "instruments", "RESTRICT"),
        ("fk_alerts_user_id_users", ["user_id"], "users", None),
    ]
    assert foreign_keys(at_0003, "portfolios") == [
        ("fk_portfolios_user_id_users", ["user_id"], "users", None)
    ]
    assert foreign_keys(at_0003, "transactions") == [
        (
            "fk_transactions_instrument_id_instruments",
            ["instrument_id"],
            "instruments",
            "RESTRICT",
        ),
        ("fk_transactions_portfolio_id_portfolios", ["portfolio_id"], "portfolios", "CASCADE"),
        ("fk_transactions_user_id_users", ["user_id"], "users", None),
    ]
    assert foreign_keys(at_0003, "dividends") == [
        ("fk_dividends_instrument_id_instruments", ["instrument_id"], "instruments", "RESTRICT"),
        ("fk_dividends_portfolio_id_portfolios", ["portfolio_id"], "portfolios", "CASCADE"),
    ]
    assert foreign_keys(at_0003, "watchlists") == [
        ("fk_watchlists_user_id_users", ["user_id"], "users", None)
    ]
    assert foreign_keys(at_0003, "watchlist_items") == [
        (
            "fk_watchlist_items_instrument_id_instruments",
            ["instrument_id"],
            "instruments",
            "CASCADE",
        ),
        ("fk_watchlist_items_watchlist_id_watchlists", ["watchlist_id"], "watchlists", "CASCADE"),
    ]
    assert broken_references(at_0003) == []
    with at_0003.connect() as connection:
        assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1

    # The new tables hang on the user and the instruments that were there before.
    fill_portfolio_and_watchlist(at_0003)
    write(at_0003, "INSERT INTO transactions VALUES (?)", TRADE)
    write(at_0003, "INSERT INTO dividends VALUES (?)", DIVIDEND)
    assert broken_references(at_0003) == []
    with pytest.raises(IntegrityError):
        write(at_0003, "DELETE FROM instruments WHERE id = 8")  # it has a trade
    with pytest.raises(IntegrityError):
        write(at_0003, "INSERT INTO transactions VALUES (?)", (*TRADE[:3], 99, *TRADE[4:]))
    with pytest.raises(IntegrityError):
        write(at_0003, "INSERT INTO portfolios VALUES (?)", (5, 99, "No such user", *PORTFOLIO[3:]))


def test_the_rules_have_their_full_names(at_0003: Engine) -> None:
    run_migrations(at_0003, REVISION)
    inspector = inspect(at_0003)

    def unique(table: str) -> list[tuple[Any, ...]]:
        return [(u["name"], u["column_names"]) for u in inspector.get_unique_constraints(table)]

    def checks(table: str) -> list[tuple[Any, ...]]:
        return sorted((c["name"], c["sqltext"]) for c in inspector.get_check_constraints(table))

    assert unique("portfolios") == [("uq_portfolios_user_name", ["user_id", "name"])]
    assert unique("watchlists") == [("uq_watchlists_user_name", ["user_id", "name"])]
    assert unique("dividends") == [
        ("uq_dividends_portfolio_instrument_ex_date", ["portfolio_id", "instrument_id", "ex_date"])
    ]
    assert [
        (i["name"], i["column_names"], i["unique"]) for i in inspector.get_indexes("transactions")
    ] == [
        ("ix_transactions_portfolio_instrument", ["portfolio_id", "instrument_id", "trade_date"], 0)
    ]
    assert checks("portfolios") == [
        ("ck_portfolios_cost_method", "cost_method IN ('fifo', 'average')")
    ]
    assert checks("transactions") == [
        (
            "ck_transactions_one_of_total_or_rate",
            "NOT (paid_total IS NOT NULL AND fx_rate IS NOT NULL)",
        ),
        ("ck_transactions_side", "side IN ('buy', 'sell', 'received')"),
    ]
    assert checks("dividends") == [
        ("ck_dividends_source", "source IN ('auto', 'manual')"),
        ("ck_dividends_status", "status IN ('estimated', 'confirmed', 'ignored')"),
        ("ck_dividends_unit_check", "unit_check IN ('ok', 'too_small', 'too_large')"),
    ]


def test_there_is_no_cost_method_override(at_0003: Engine) -> None:
    run_migrations(at_0003, REVISION)

    assert "cost_method_override" not in {
        c["name"] for c in inspect(at_0003).get_columns("transactions")
    }


@pytest.mark.parametrize("start", ["0001", "0002", "0003"])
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


def test_a_failed_upgrade_changes_nothing(at_0003: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    stored = old_rows(at_0003)
    before = table_sql(at_0003)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("stopped half-way")

    # Alembic records the new revision after the revision has run: every table exists by then.
    monkeypatch.setattr(
        "alembic.runtime.migration.HeadMaintainer.update_to_step", fail, raising=True
    )
    with pytest.raises(RuntimeError, match="stopped half-way"):
        run_migrations(at_0003, REVISION)
    monkeypatch.undo()

    assert version(at_0003) == "0003"
    assert table_sql(at_0003) == before
    assert old_rows(at_0003) == stored

    run_migrations(at_0003, REVISION)
    assert version(at_0003) == REVISION
    assert old_rows(at_0003) == with_the_new_column(stored)


def test_downgrade_restores_0003_when_no_trade_is_stored(
    at_0003: Engine, tmp_path_factory: pytest.TempPathFactory
) -> None:
    stored = old_rows(at_0003)
    run_migrations(at_0003, REVISION)
    # A portfolio and a watchlist with nothing in them do not hold the downgrade back.
    fill_portfolio_and_watchlist(at_0003)

    downgrade(at_0003, "0003")

    assert version(at_0003) == "0003"
    assert old_rows(at_0003) == stored
    assert sorted(inspect(at_0003).get_table_names()) == sorted([*OLD_TABLES, "alembic_version"])
    assert broken_references(at_0003) == []
    with pytest.raises(IntegrityError):
        write(at_0003, "DELETE FROM instruments WHERE id = 7")  # it still has its alert

    untouched = other_engine(tmp_path_factory)
    try:
        run_migrations(untouched, "0003")
        assert schema(at_0003) == schema(untouched)
        assert table_sql(at_0003).keys() == table_sql(untouched).keys()
    finally:
        untouched.dispose()

    # And up again: the tables come back empty, and so does the column.
    run_migrations(at_0003, REVISION)
    assert version(at_0003) == REVISION
    assert old_rows(at_0003) == with_the_new_column(stored)
    for table in NEW_TABLES:
        assert rows(at_0003, table) == []


WATCHLIST_ITEM = (6, 8, 0, "Watch the results", MOMENT)


@pytest.mark.parametrize(
    ("statement", "values", "table", "named"),
    [
        ("INSERT INTO transactions VALUES (?)", TRADE, "transactions", "1 trade"),
        ("INSERT INTO dividends VALUES (?)", DIVIDEND, "dividends", "1 dividend"),
        (
            "INSERT INTO watchlist_items VALUES (?)",
            WATCHLIST_ITEM,
            "watchlist_items",
            "1 watchlist item",
        ),
        (
            "UPDATE alerts SET split_adjusted_through = '2026-01-01'",
            (),
            "alerts",
            "1 alert",
        ),
    ],
)
def test_downgrade_is_refused_while_a_trade_is_stored(
    at_0003: Engine, statement: str, values: tuple[Any, ...], table: str, named: str
) -> None:
    """And while anything else is stored that the user could not get back.

    An alert whose target a split has been worked into: without the column, the
    next upgrade would work the same split in again.
    """
    run_migrations(at_0003, REVISION)
    fill_portfolio_and_watchlist(at_0003)
    write(at_0003, statement, values)
    before = table_sql(at_0003)
    stored = old_rows(at_0003)
    held = {name: rows(at_0003, name) for name in NEW_TABLES}

    with pytest.raises(RuntimeError, match=named):
        downgrade(at_0003, "0003")

    assert version(at_0003) == REVISION
    assert table_sql(at_0003) == before
    assert old_rows(at_0003) == stored
    assert {name: rows(at_0003, name) for name in NEW_TABLES} == held
    assert len(rows(at_0003, table)) == 1
    if table == "alerts":
        assert stored["alerts"][0][-1] == "2026-01-01"


def test_a_refused_downgrade_names_everything_that_holds_it_back(at_0003: Engine) -> None:
    run_migrations(at_0003, REVISION)
    fill_portfolio_and_watchlist(at_0003)
    write(at_0003, "INSERT INTO transactions VALUES (?)", TRADE)
    write(at_0003, "INSERT INTO dividends VALUES (?)", DIVIDEND)
    write(at_0003, "INSERT INTO watchlist_items VALUES (?)", WATCHLIST_ITEM)
    write(at_0003, "UPDATE alerts SET split_adjusted_through = '2026-01-01'")

    with pytest.raises(RuntimeError) as refused:
        downgrade(at_0003, "0003")

    for named in ("1 trade", "1 dividend", "1 watchlist item", "1 alert"):
        assert named in str(refused.value)
    assert version(at_0003) == REVISION


def test_downgrade_all_the_way_to_0001_once_the_trades_are_gone(at_0003: Engine) -> None:
    run_migrations(at_0003, REVISION)
    fill_portfolio_and_watchlist(at_0003)
    write(at_0003, "INSERT INTO transactions VALUES (?)", TRADE)
    write(at_0003, "DELETE FROM portfolios WHERE id = 4")  # and its trade with it
    assert rows(at_0003, "transactions") == []

    downgrade(at_0003, "0001")

    assert version(at_0003) == "0001"
    assert rows(at_0003, "alerts") == [ALERT + ALERT_TIMES]
    assert set(inspect(at_0003).get_table_names()) == {*TABLES_OF_0002, "alembic_version"}
