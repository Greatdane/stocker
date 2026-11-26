"""Revision 0007 on a database that already holds alerts, notifications and splits.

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
from test_migration_0005 import FAILED_LOG, fill_at_0004
from test_migration_0006 import NEW_TABLES as TABLES_OF_0006
from test_migration_0006 import OLD_TABLES as TABLES_BEFORE_0006
from test_models import _schema as schema

from stocker.db.base import Base
from stocker.db.session import run_migrations

REVISION = "0007"

OLD_TABLES = sorted([*TABLES_BEFORE_0006, *TABLES_OF_0006])
# The tables this revision adds columns to. Every other table is left as it was.
CHANGED = ("alerts", "notification_log", "corporate_actions")

LATER = "2026-02-03 10:00:00.000000"
DETECTED_LATER = "2026-02-04 08:00:00.000000"

# The alert of the earlier revisions as revision 0006 stores it, and a second one, made
# later, that keeps alerting, was paused and has had a split worked into its target.
FIRST_ALERT = (*ALERT, *ALERT_TIMES, None)
SECOND_ALERT = (
    4,
    1,
    8,
    "price",
    "falls_to",
    "0.000000000000000001",
    "0.000000000000000003",
    "keep",
    "3.5",
    30,
    "paused",
    "",
    LATER,
    LATER,
    "2026-02-01",
)
# A push that failed, about the first alert: its stock is known through that alert.
FAILED_ABOUT_AN_ALERT = (
    7,
    3,
    LATER,
    "target_reached",
    "76.40",
    "Phone",
    "Made-up AG reached 76.40",
    "It rose.",
    0,
    "TimeoutError: timed out",
    None,
)
# A split found later than the others, and a dividend.
LATE_SPLIT = (11, 8, "split", "2026-02-02", 1, 3, None, None, "fake", "ignored", DETECTED_LATER)
DIVIDEND_ACTION = (
    12,
    8,
    "dividend",
    "2026-02-02",
    None,
    None,
    "0.25",
    "GBP",
    "fake",
    "applied",
    MOMENT,
)

# What each new column holds on a row that was stored before this revision.
#   alerts: target_typed_at (its created_at), armed, follow_pct, portfolio_id, target_known
#   notification_log: instrument_id, target, notifier_id, attempts, next_attempt_at, payload
ALERT_COLUMNS = ["target_typed_at", "armed", "follow_pct", "portfolio_id", "target_known"]
LOG_COLUMNS = ["instrument_id", "target", "notifier_id", "attempts", "next_attempt_at", "payload"]


def old_rows(engine: Engine) -> dict[str, list[tuple[Any, ...]]]:
    return {table: rows(engine, table) for table in OLD_TABLES}


def unchanged(stored: dict[str, list[tuple[Any, ...]]]) -> dict[str, list[tuple[Any, ...]]]:
    return {table: found for table, found in stored.items() if table not in CHANGED}


def columns(engine: Engine, table: str) -> list[str]:
    return [c["name"] for c in inspect(engine).get_columns(table)]


def checks(engine: Engine, table: str) -> list[tuple[Any, ...]]:
    return sorted((c["name"], c["sqltext"]) for c in inspect(engine).get_check_constraints(table))


def insert(engine: Engine, table: str, **values: Any) -> None:
    names = ", ".join(values)
    write(engine, f"INSERT INTO {table} ({names}) VALUES (?)", tuple(values.values()))


def alert(**overrides: Any) -> dict[str, Any]:
    """An alert as revision 0007 stores it, with only what has no default."""
    return {
        "user_id": 1,
        "instrument_id": 7,
        "kind": "price",
        "direction": "rises_to",
        "threshold": "76",
        "original_threshold": "76",
        "created_at": MOMENT,
        "target_typed_at": MOMENT,
    } | overrides


def fill_at_0006(engine: Engine) -> None:
    """Bring an empty database to revision 0006 and put a row in every table it has."""
    fill_at_0004(engine)
    run_migrations(engine, "0006")
    write(engine, "INSERT INTO dashboard_pins VALUES (?)", (1, 8, 0))
    write(
        engine,
        "INSERT INTO fundamentals VALUES (?)",
        (8, "1000000", "GBP", "12.5", MOMENT, "made_up", MOMENT),
    )
    write(engine, "INSERT INTO alerts VALUES (?)", SECOND_ALERT)
    write(engine, "INSERT INTO notification_log VALUES (?)", FAILED_ABOUT_AN_ALERT)
    write(engine, "INSERT INTO corporate_actions VALUES (?)", LATE_SPLIT)
    write(engine, "INSERT INTO corporate_actions VALUES (?)", DIVIDEND_ACTION)
    for table in OLD_TABLES:
        assert rows(engine, table) != [], table


@pytest.fixture
def at_0006(engine: Engine) -> Engine:
    """A database at revision 0006 with a row in every table it has."""
    fill_at_0006(engine)
    return engine


# --- what the upgrade does to what is stored -----------------------------------------------


def test_every_alert_keeps_its_values_and_its_typed_day_is_the_day_it_was_made(
    at_0006: Engine,
) -> None:
    assert version(at_0006) == "0006"
    stored = old_rows(at_0006)
    assert stored["alerts"] == [FIRST_ALERT, SECOND_ALERT]
    before = table_sql(at_0006)
    columns_before = columns(at_0006, "alerts")

    run_migrations(at_0006, REVISION)

    assert version(at_0006) == REVISION
    assert columns(at_0006, "alerts") == [*columns_before, *ALERT_COLUMNS]
    # Same ids, same columns in the same order, same values: kind, target, target as
    # typed, note and all. Then the day the target was typed, which is the day the
    # alert was made; armed; following nothing; and its target known.
    assert rows(at_0006, "alerts") == [
        (*FIRST_ALERT, MOMENT, 1, None, None, 1),
        (*SECOND_ALERT, LATER, 1, None, None, 1),
    ]
    # No other table lost or gained a row, and none but the three was rebuilt or altered.
    assert unchanged(old_rows(at_0006)) == unchanged(stored)
    after = table_sql(at_0006)
    assert {name: sql for name, sql in after.items() if name not in CHANGED} == {
        name: sql for name, sql in before.items() if name not in CHANGED
    } | {"ix_notification_log_due": after["ix_notification_log_due"]}
    assert sorted(inspect(at_0006).get_table_names()) == sorted([*OLD_TABLES, "alembic_version"])


def test_an_old_notification_is_not_sent_again(at_0006: Engine) -> None:
    stored = rows(at_0006, "notification_log")
    assert stored == [LOG + LOG_REST, FAILED_LOG, FAILED_ABOUT_AN_ALERT]
    columns_before = columns(at_0006, "notification_log")

    run_migrations(at_0006, REVISION)

    assert columns(at_0006, "notification_log") == [*columns_before, *LOG_COLUMNS]
    # One written into the app was never sent anywhere: no try. One sent to a channel
    # was tried once, whether it arrived or not. None has a time to be tried again.
    assert rows(at_0006, "notification_log") == [
        (*LOG, *LOG_REST, 7, None, None, 0, None, None),
        (*FAILED_LOG, None, None, None, 1, None, None),
        (*FAILED_ABOUT_AN_ALERT, 7, None, None, 1, None, None),
    ]
    with at_0006.connect() as connection:
        failed = connection.execute(
            text(
                "SELECT delivered, channel, attempts, next_attempt_at FROM notification_log"
                " WHERE id = 6"
            )
        ).one()
        due = connection.execute(
            text("SELECT count(*) FROM notification_log WHERE next_attempt_at IS NOT NULL")
        ).scalar_one()
    assert tuple(failed) == (0, "Phone", 1, None)
    assert due == 0


def test_a_notification_learns_its_stock_from_its_alert(at_0006: Engine) -> None:
    run_migrations(at_0006, REVISION)

    with at_0006.connect() as connection:
        found = connection.execute(
            text("SELECT id, alert_id, instrument_id FROM notification_log ORDER BY id")
        ).all()
    # The one whose alert was deleted long ago has no stock to learn.
    assert [tuple(row) for row in found] == [(5, 3, 7), (6, None, None), (7, 3, 7)]

    # And it keeps it when the alert goes, which is what the column is for.
    write(at_0006, "DELETE FROM alerts WHERE id = 3")
    with at_0006.connect() as connection:
        found = connection.execute(
            text("SELECT id, alert_id, instrument_id FROM notification_log ORDER BY id")
        ).all()
    assert [tuple(row) for row in found] == [(5, None, 7), (6, None, None), (7, None, 7)]


def test_no_stored_split_is_announced_again(at_0006: Engine) -> None:
    stored = rows(at_0006, "corporate_actions")
    assert [row[2] for row in stored] == ["split", "split", "split", "dividend"]
    columns_before = columns(at_0006, "corporate_actions")

    run_migrations(at_0006, REVISION)

    assert columns(at_0006, "corporate_actions") == [*columns_before, "announced_at"]
    after = rows(at_0006, "corporate_actions")
    # Every split, applied or ignored, was announced when it was found. A dividend is
    # never announced.
    assert after == [
        (*stored[0], MOMENT),
        (*stored[1], MOMENT),
        (*LATE_SPLIT, DETECTED_LATER),
        (*DIVIDEND_ACTION, None),
    ]
    # One found after the upgrade waits for its notice.
    write(
        at_0006,
        "INSERT INTO corporate_actions (instrument_id, type, ex_date, ratio_from, ratio_to,"
        " source, detected_at) VALUES (?)",
        (7, "split", "2026-03-04", 1, 3, "fake", MOMENT),
    )
    assert rows(at_0006, "corporate_actions")[-1][-1] is None


# --- what the new tables hold and refuse ---------------------------------------------------


def test_each_new_kind_can_be_stored_after_the_upgrade(at_0006: Engine) -> None:
    for values in (
        alert(kind="pct_day", direction="moves", threshold="5", original_threshold="5"),
        alert(kind="pct_cost", direction="rises_to", follow_pct="20", portfolio_id=4),
    ):
        with pytest.raises(IntegrityError):
            insert(at_0006, "alerts", **{k: v for k, v in values.items() if k in OLD_ALERT_COLUMNS})

    run_migrations(at_0006, REVISION)

    insert(
        at_0006,
        "alerts",
        id=20,
        **alert(kind="pct_day", direction="moves", threshold="5", original_threshold="5"),
    )
    insert(
        at_0006,
        "alerts",
        id=21,
        **alert(kind="pct_cost", direction="rises_to", follow_pct="20", portfolio_id=4),
    )
    insert(
        at_0006, "alerts", id=22, **alert(kind="pct_cost", direction="falls_to", follow_pct="10")
    )
    # Armed, and its target known, unless told.
    assert [row[-5:] for row in rows(at_0006, "alerts")[-3:]] == [
        (MOMENT, 1, None, None, 1),
        (MOMENT, 1, "20", 4, 1),
        (MOMENT, 1, "10", None, 1),
    ]
    # A firing that waits to be sent, with all it has to say.
    insert(
        at_0006,
        "notification_log",
        id=30,
        alert_id=21,
        sent_at=MOMENT,
        cause="target_reached",
        price="60.5",
        channel="Hook",
        title="Made-up AG",
        body="It rose.",
        delivered=0,
        instrument_id=7,
        target="60",
        notifier_id=2,
        next_attempt_at=LATER,
        payload='{"link": "/stock/7"}',
    )
    assert rows(at_0006, "notification_log")[-1][-6:] == (
        7,
        "60",
        2,
        0,
        LATER,
        '{"link": "/stock/7"}',
    )


OLD_ALERT_COLUMNS = (
    "user_id",
    "instrument_id",
    "kind",
    "direction",
    "threshold",
    "original_threshold",
    "created_at",
)


@pytest.mark.parametrize(
    "wrong",
    [
        # A day's move goes either way, and nothing else does.
        {"kind": "pct_day", "direction": "rises_to"},
        {"kind": "pct_day", "direction": "falls_to"},
        {"kind": "price", "direction": "moves"},
        {"kind": "pct_cost", "direction": "moves", "follow_pct": "20"},
        # Following the cost needs how far from it, and nothing else has one.
        {"kind": "pct_cost"},
        {"kind": "price", "follow_pct": "20"},
        {"kind": "pct_day", "direction": "moves", "follow_pct": "20"},
        # Only an alert that follows a cost can belong to a portfolio.
        {"kind": "price", "portfolio_id": 4},
        {"kind": "pct_day", "direction": "moves", "portfolio_id": 4},
        # Above nothing: written every way a decimal can say it.
        {"kind": "pct_cost", "follow_pct": "0"},
        {"kind": "pct_cost", "follow_pct": "0.0"},
        {"kind": "pct_cost", "follow_pct": "0.000000"},
        {"kind": "pct_cost", "follow_pct": "-5"},
        {"kind": "pct_cost", "follow_pct": "-0.5"},
        # Outside the vocabularies.
        {"kind": "volume"},
        {"direction": "sideways"},
        # Its portfolio has to exist.
        {"kind": "pct_cost", "follow_pct": "20", "portfolio_id": 99},
    ],
)
def test_the_shape_of_each_kind_is_enforced(at_0006: Engine, wrong: dict[str, Any]) -> None:
    run_migrations(at_0006, REVISION)
    stored = rows(at_0006, "alerts")

    with pytest.raises(IntegrityError):
        insert(at_0006, "alerts", **alert(**wrong))

    assert rows(at_0006, "alerts") == stored


@pytest.mark.parametrize("follow_pct", ["20", "0.5", "0.000001", "150"])
def test_any_distance_above_nothing_can_be_followed(at_0006: Engine, follow_pct: str) -> None:
    run_migrations(at_0006, REVISION)

    insert(at_0006, "alerts", id=20, **alert(kind="pct_cost", follow_pct=follow_pct))

    assert rows(at_0006, "alerts")[-1][-3] == follow_pct


def test_the_rules_have_their_full_names(at_0006: Engine) -> None:
    run_migrations(at_0006, REVISION)

    assert checks(at_0006, "alerts") == [
        ("ck_alerts_after_fire", "after_fire IN ('spend', 'keep')"),
        ("ck_alerts_cooldown_minutes", "cooldown_minutes >= 0"),
        ("ck_alerts_direction", "direction IN ('rises_to', 'falls_to', 'moves')"),
        ("ck_alerts_kind", "kind IN ('price', 'pct_day', 'pct_cost')"),
        (
            "ck_alerts_shape",
            "(kind = 'pct_day') = (direction = 'moves')"
            " AND (kind = 'pct_cost') = (follow_pct IS NOT NULL)"
            " AND (portfolio_id IS NULL OR kind = 'pct_cost')"
            " AND (follow_pct IS NULL OR CAST(follow_pct AS REAL) > 0)",
        ),
        ("ck_alerts_status", "status IN ('active', 'paused', 'fired')"),
    ]
    assert [
        (i["name"], i["column_names"], i["unique"])
        for i in inspect(at_0006).get_indexes("notification_log")
    ] == [("ix_notification_log_due", ["next_attempt_at"], 0)]
    for table, column in (
        ("alerts", "target_typed_at"),
        ("alerts", "armed"),
        ("alerts", "target_known"),
        ("notification_log", "attempts"),
    ):
        found = next(c for c in inspect(at_0006).get_columns(table) if c["name"] == column)
        assert found["nullable"] is False, (table, column)


def test_no_reference_is_broken(at_0006: Engine) -> None:
    run_migrations(at_0006, REVISION)

    assert foreign_keys(at_0006, "alerts") == [
        ("fk_alerts_instrument_id_instruments", ["instrument_id"], "instruments", "RESTRICT"),
        ("fk_alerts_portfolio_id_portfolios", ["portfolio_id"], "portfolios", "CASCADE"),
        ("fk_alerts_user_id_users", ["user_id"], "users", None),
    ]
    assert foreign_keys(at_0006, "notification_log") == [
        ("fk_notification_log_alert_id_alerts", ["alert_id"], "alerts", "SET NULL"),
        (
            "fk_notification_log_instrument_id_instruments",
            ["instrument_id"],
            "instruments",
            "SET NULL",
        ),
        ("fk_notification_log_notifier_id_notifiers", ["notifier_id"], "notifiers", "SET NULL"),
    ]
    for table in ("alerts", "notification_log"):
        assert inspect(at_0006).get_pk_constraint(table) == {
            "constrained_columns": ["id"],
            "name": f"pk_{table}",
        }
    assert broken_references(at_0006) == []
    with at_0006.connect() as connection:
        assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1

    log = {
        "sent_at": MOMENT,
        "cause": "target_reached",
        "channel": "Phone",
        "title": "A title",
        "body": "A body",
        "delivered": 0,
    }
    with pytest.raises(IntegrityError):
        insert(at_0006, "notification_log", **log, instrument_id=99)  # no such instrument
    with pytest.raises(IntegrityError):
        insert(at_0006, "notification_log", **log, notifier_id=99)  # no such channel
    insert(at_0006, "notification_log", id=30, **log, instrument_id=8, notifier_id=2)
    # The next id is past the stored ones: neither rebuilt table started again at 1.
    insert(at_0006, "notification_log", **log)
    assert rows(at_0006, "notification_log")[-1][0] == 31
    insert(at_0006, "alerts", **alert())
    assert rows(at_0006, "alerts")[-1][0] == 5

    # A notification outlives the channel it went through, as it outlives its alert.
    write(at_0006, "DELETE FROM notifiers WHERE id = 2")
    assert rows(at_0006, "notification_log")[-2][-6:] == (8, None, None, 0, None, None)
    # An instrument that has an alert still cannot be deleted.
    with pytest.raises(IntegrityError):
        write(at_0006, "DELETE FROM instruments WHERE id = 7")


def test_a_notification_outlives_its_stock(engine: Engine) -> None:
    run_migrations(engine, REVISION)
    write(
        engine,
        "INSERT INTO instruments VALUES (?)",
        (8, "share", None, "ZZZB", "Made-up plc", "GBP", 1, None, MOMENT, None),
    )
    insert(
        engine,
        "notification_log",
        id=30,
        sent_at=MOMENT,
        cause="split_applied",
        channel="in_app",
        title="A split",
        body="Two for one.",
        delivered=1,
        instrument_id=8,
    )

    write(engine, "DELETE FROM instruments WHERE id = 8")

    assert [(row[0], row[11]) for row in rows(engine, "notification_log")] == [(30, None)]


def test_deleting_a_portfolio_deletes_the_alerts_that_follow_it(at_0006: Engine) -> None:
    run_migrations(at_0006, REVISION)
    write(
        at_0006, "INSERT INTO portfolios VALUES (?)", (5, 1, "Another broker", "fifo", "", 0, LATER)
    )
    insert(at_0006, "alerts", id=20, **alert(kind="pct_cost", follow_pct="20", portfolio_id=4))
    insert(at_0006, "alerts", id=21, **alert(kind="pct_cost", follow_pct="20", portfolio_id=5))
    insert(at_0006, "alerts", id=22, **alert(kind="pct_cost", follow_pct="20"))
    insert(
        at_0006,
        "notification_log",
        id=30,
        alert_id=20,
        sent_at=MOMENT,
        cause="target_reached",
        channel="in_app",
        title="A title",
        body="A body",
        delivered=1,
        instrument_id=7,
    )

    write(at_0006, "DELETE FROM portfolios WHERE id = 4")

    # The one that followed it is gone. The one that follows another, the one that
    # follows them all and the price alerts stay.
    assert [row[0] for row in rows(at_0006, "alerts")] == [3, 4, 21, 22]
    # What it said when it fired is still in the log, and still says which stock.
    assert [(row[0], row[1], row[11]) for row in rows(at_0006, "notification_log")][-1] == (
        30,
        None,
        7,
    )
    assert broken_references(at_0006) == []


# --- the revision as a whole ---------------------------------------------------------------


def test_models_and_migrations_agree(engine: Engine) -> None:
    run_migrations(engine)

    assert version(engine) == REVISION
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={"compare_type": True, "compare_server_default": True}
        )
        assert compare_metadata(context, Base.metadata) == []
    for table, names in (("alerts", ALERT_COLUMNS), ("notification_log", LOG_COLUMNS)):
        assert [c.name for c in Base.metadata.tables[table].columns][-len(names) :] == names
    assert [c.name for c in Base.metadata.tables["corporate_actions"].columns][-1] == "announced_at"


@pytest.mark.parametrize("start", ["0001", "0002", "0003", "0004", "0005", "0006"])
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


def test_a_failed_upgrade_changes_nothing(at_0006: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    stored = old_rows(at_0006)
    before = table_sql(at_0006)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("stopped half-way")

    # Alembic records the new revision after the revision has run: the tables are rebuilt
    # and their rows rewritten by then.
    monkeypatch.setattr(
        "alembic.runtime.migration.HeadMaintainer.update_to_step", fail, raising=True
    )
    with pytest.raises(RuntimeError, match="stopped half-way"):
        run_migrations(at_0006, REVISION)
    monkeypatch.undo()

    assert version(at_0006) == "0006"
    assert table_sql(at_0006) == before
    assert old_rows(at_0006) == stored

    run_migrations(at_0006, REVISION)
    assert version(at_0006) == REVISION
    assert unchanged(old_rows(at_0006)) == unchanged(stored)


# --- going back ----------------------------------------------------------------------------


def test_downgrade_keeps_every_price_alert_and_notification(
    at_0006: Engine, tmp_path_factory: pytest.TempPathFactory
) -> None:
    stored = old_rows(at_0006)
    run_migrations(at_0006, REVISION)
    # What only this revision holds does not hold the downgrade back: a firing that
    # waits to be sent again, with the stock it is about and what it was judged against.
    insert(
        at_0006,
        "notification_log",
        id=30,
        alert_id=3,
        sent_at=LATER,
        cause="target_reached",
        price="76.40",
        channel="Phone",
        title="Made-up AG reached 76.40",
        body="It rose.",
        delivered=0,
        error="TimeoutError: timed out",
        instrument_id=7,
        target="76",
        notifier_id=2,
        attempts=2,
        next_attempt_at=LATER,
        payload='{"link": "/stock/7"}',
    )
    waiting = (
        30,
        3,
        LATER,
        "target_reached",
        "76.40",
        "Phone",
        "Made-up AG reached 76.40",
        "It rose.",
        0,
        "TimeoutError: timed out",
        None,
    )

    downgrade(at_0006, "0006")

    assert version(at_0006) == "0006"
    # Every row as revision 0006 had it, and the newer notification as 0006 can hold it:
    # one that failed.
    assert old_rows(at_0006) == stored | {
        "notification_log": [*stored["notification_log"], waiting]
    }
    assert sorted(inspect(at_0006).get_table_names()) == sorted([*OLD_TABLES, "alembic_version"])
    assert broken_references(at_0006) == []
    assert foreign_keys(at_0006, "notification_log") == [
        ("fk_notification_log_alert_id_alerts", ["alert_id"], "alerts", "SET NULL")
    ]
    assert checks(at_0006, "alerts")[2:4] == [
        ("ck_alerts_direction", "direction IN ('rises_to', 'falls_to')"),
        ("ck_alerts_kind", "kind IN ('price')"),
    ]

    untouched = other_engine(tmp_path_factory)
    try:
        run_migrations(untouched, "0006")
        assert schema(at_0006) == schema(untouched)
        assert table_sql(at_0006).keys() == table_sql(untouched).keys()
    finally:
        untouched.dispose()

    # And up again: the newer notification is now an old one, and is not sent again.
    write(at_0006, "DELETE FROM notification_log WHERE id = 30")
    run_migrations(at_0006, REVISION)
    assert version(at_0006) == REVISION
    assert rows(at_0006, "alerts") == [
        (*FIRST_ALERT, MOMENT, 1, None, None, 1),
        (*SECOND_ALERT, LATER, 1, None, None, 1),
    ]
    assert unchanged(old_rows(at_0006)) == unchanged(stored)


def test_downgrade_is_refused_while_a_percent_alert_is_stored(at_0006: Engine) -> None:
    run_migrations(at_0006, REVISION)
    insert(
        at_0006,
        "alerts",
        id=20,
        **alert(kind="pct_day", direction="moves", threshold="5", original_threshold="5"),
    )
    insert(at_0006, "alerts", id=21, **alert(kind="pct_cost", follow_pct="20", portfolio_id=4))
    # What the downgrade would otherwise rewrite: a target typed after the alert was
    # made, and an alert that fired and waits to arm again.
    write(at_0006, f"UPDATE alerts SET target_typed_at = '{LATER}', armed = 0 WHERE id = 3")
    before = table_sql(at_0006)
    stored = old_rows(at_0006)

    with pytest.raises(RuntimeError, match="2 alert"):
        downgrade(at_0006, "0006")

    assert version(at_0006) == REVISION
    assert table_sql(at_0006) == before
    assert old_rows(at_0006) == stored

    # One left is still one too many.
    write(at_0006, "DELETE FROM alerts WHERE id = 20")
    with pytest.raises(RuntimeError, match="1 alert"):
        downgrade(at_0006, "0006")
    assert old_rows(at_0006) == stored | {"alerts": stored["alerts"][:2] + stored["alerts"][3:]}

    # Once they are deleted the downgrade goes through.
    write(at_0006, "DELETE FROM alerts WHERE id = 21")
    downgrade(at_0006, "0006")
    assert version(at_0006) == "0006"
    assert [row[0] for row in rows(at_0006, "alerts")] == [3, 4]


def test_downgrade_keeps_an_edited_target_from_being_scaled_by_an_older_split(
    at_0006: Engine,
) -> None:
    """G9. Revision 0006's code counts every split after ``created_at`` into a target."""
    run_migrations(at_0006, REVISION)
    # Made on 2 January; its target typed anew, as 120, on 3 February, after a split.
    write(
        at_0006,
        "UPDATE alerts SET threshold = '120', original_threshold = '120',"
        f" target_typed_at = '{LATER}', split_adjusted_through = NULL WHERE id = 3",
    )

    downgrade(at_0006, "0006")

    # The day it was made is now the day its target was typed, so no older split is
    # worked into 120. The alert that was never edited is as it was.
    assert rows(at_0006, "alerts") == [
        (*FIRST_ALERT[:5], "120", "120", *FIRST_ALERT[7:12], LATER, None, None),
        SECOND_ALERT,
    ]


def test_downgrade_spends_an_alert_that_waits_to_arm_again(at_0006: Engine) -> None:
    """Revision 0006 spends every alert that fires: one left active would fire at once,
    and one left paused would as soon as it was resumed."""
    run_migrations(at_0006, REVISION)
    insert(at_0006, "alerts", id=20, **alert(after_fire="keep", armed=0, last_fired_at=LATER))
    insert(at_0006, "alerts", id=21, **alert(after_fire="keep", armed=1, last_fired_at=LATER))
    # Paused while it waited: spent too, since resuming it would fire it at once.
    insert(at_0006, "alerts", id=22, **alert(after_fire="keep", armed=0, status="paused"))
    # Paused and armed: it had not fired, and stays paused.
    insert(at_0006, "alerts", id=23, **alert(after_fire="keep", armed=1, status="paused"))

    downgrade(at_0006, "0006")

    assert [(row[0], row[10]) for row in rows(at_0006, "alerts")] == [
        (3, "active"),
        (4, "paused"),
        (20, "fired"),
        (21, "active"),
        (22, "fired"),
        (23, "paused"),
    ]


def test_a_failed_downgrade_changes_nothing(
    at_0006: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_migrations(at_0006, REVISION)
    write(at_0006, f"UPDATE alerts SET target_typed_at = '{LATER}', armed = 0 WHERE id = 3")
    stored = old_rows(at_0006)
    before = table_sql(at_0006)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("stopped half-way")

    monkeypatch.setattr(
        "alembic.runtime.migration.HeadMaintainer.update_to_step", fail, raising=True
    )
    with pytest.raises(RuntimeError, match="stopped half-way"):
        downgrade(at_0006, "0006")
    monkeypatch.undo()

    assert version(at_0006) == REVISION
    assert table_sql(at_0006) == before
    assert old_rows(at_0006) == stored
