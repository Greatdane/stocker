import traceback
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, create_engine, delete, func, insert, inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, StatementError
from sqlalchemy.orm import Session

from stocker.config import Settings
from stocker.db.base import Base
from stocker.db.models import (
    Alert,
    CorporateAction,
    DashboardPin,
    FundamentalsRow,
    Instrument,
    InstrumentSymbol,
    NotificationLog,
    Notifier,
    Portfolio,
    ProviderSetting,
    Setting,
    User,
)
from stocker.db.session import ensure_local_user, make_engine, run_migrations

NOW = datetime(2026, 3, 2, 9, 30, tzinfo=UTC)


def _instrument(session: Session, **overrides: Any) -> Instrument:
    values: dict[str, Any] = {
        "kind": "share",
        "mic": "XETR",
        "ticker": "VOW3",
        "name": "Volkswagen AG Vz.",
        "quote_currency": "EUR",
        "quote_unit_scale": 1,
        "created_at": NOW,
    }
    instrument = Instrument(**(values | overrides))
    session.add(instrument)
    session.flush()
    return instrument


def _alert(session: Session, instrument: Instrument, **overrides: Any) -> Alert:
    values: dict[str, Any] = {
        "user_id": ensure_local_user(session).id,
        "instrument_id": instrument.id,
        "direction": "rises_to",
        "threshold": Decimal("76.00"),
        "original_threshold": Decimal("76.00"),
        "created_at": NOW,
    }
    alert = Alert(**(values | overrides))
    session.add(alert)
    session.flush()
    return alert


def _log(session: Session, alert: Alert, **overrides: Any) -> NotificationLog:
    values: dict[str, Any] = {
        "alert_id": alert.id,
        "sent_at": NOW,
        "cause": "fired",
        "price": Decimal("76.02"),
        "channel": "apprise",
        "title": "VOW3 rose to 76.02",
        "body": "Threshold 76.00",
        "delivered": True,
    }
    log = NotificationLog(**(values | overrides))
    session.add(log)
    session.flush()
    return log


# --- engine and migrations ---------------------------------------------------------------


def test_engine_uses_a_file_in_the_data_dir_and_creates_the_dir(
    settings: Settings, engine: Engine
) -> None:
    with engine.connect():
        pass
    assert (settings.data_dir / "stocker.db").is_file()


def test_engine_enforces_foreign_keys_and_uses_wal(engine: Engine) -> None:
    with engine.connect() as connection:
        assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
        assert connection.execute(text("PRAGMA journal_mode")).scalar_one() == "wal"


def test_migration_creates_all_tables(engine: Engine) -> None:
    run_migrations(engine)
    assert {
        "users",
        "instruments",
        "instrument_symbols",
        "alerts",
        "notifiers",
        "notification_log",
        "settings",
        "price_series",
        "price_bars",
        "corporate_actions",
        "fx_rates",
        "quotes_cache",
        "provider_settings",
        "provider_health",
        "portfolios",
        "transactions",
        "dividends",
        "watchlists",
        "watchlist_items",
        "dashboard_pins",
        "fundamentals",
        "sessions",
        "api_tokens",
    } <= set(inspect(engine).get_table_names())


def test_running_migrations_twice_is_harmless(engine: Engine) -> None:
    run_migrations(engine)
    run_migrations(engine)
    with engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).all() == [
            ("0008",)
        ]


def test_migrations_do_not_depend_on_the_working_directory(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    run_migrations(engine)
    assert "alerts" in inspect(engine).get_table_names()


def test_migration_and_models_agree_according_to_alembic(engine: Engine) -> None:
    run_migrations(engine)
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={"compare_type": True, "compare_server_default": True}
        )
        assert compare_metadata(context, Base.metadata) == []


def _schema(engine: Engine) -> dict[str, Any]:
    """Everything reflection can tell about the application's tables, in a comparable form."""
    inspector = inspect(engine)
    schema: dict[str, Any] = {}
    for table in sorted(set(inspector.get_table_names()) - {"alembic_version"}):
        schema[table] = {
            "columns": [
                (c["name"], str(c["type"]), c["nullable"], c["default"])
                for c in inspector.get_columns(table)
            ],
            "primary_key": inspector.get_pk_constraint(table),
            "foreign_keys": sorted(
                (
                    fk["name"],
                    fk["constrained_columns"],
                    fk["referred_table"],
                    fk["referred_columns"],
                    sorted(fk["options"].items()),
                )
                for fk in inspector.get_foreign_keys(table)
            ),
            "unique": sorted(
                (u["name"], u["column_names"]) for u in inspector.get_unique_constraints(table)
            ),
            "checks": sorted(
                (c["name"], c["sqltext"]) for c in inspector.get_check_constraints(table)
            ),
            "indexes": sorted(
                (i["name"], i["column_names"], i["unique"]) for i in inspector.get_indexes(table)
            ),
        }
    return schema


def test_migration_builds_exactly_the_schema_the_models_describe(engine: Engine) -> None:
    """Alembic's comparison ignores CHECK constraints; reflection sees them."""
    run_migrations(engine)
    from_models = create_engine("sqlite://")
    Base.metadata.create_all(from_models)
    try:
        migrated, modelled = _schema(engine), _schema(from_models)
    finally:
        from_models.dispose()

    assert set(migrated) == set(Base.metadata.tables)
    for table in modelled:
        assert migrated[table] == modelled[table], table


# --- the local user ----------------------------------------------------------------------


# Made up, and unlike anything else in an error message.
SECRET_IN_A_ROW = "made-up-secret-in-a-row"


def test_a_failed_statement_does_not_show_the_values_it_carried(session: Session) -> None:
    """A stored API key or address must not come back out in an error's text."""
    key_row = {"provider": "made_up", "api_key_sealed": f"plain:{SECRET_IN_A_ROW}"}
    session.execute(insert(ProviderSetting).values(**key_row, options={}, updated_at=NOW))
    with pytest.raises(IntegrityError) as twice:
        session.execute(insert(ProviderSetting).values(**key_row, options={}, updated_at=NOW))
    session.rollback()

    # No such user: the foreign key refuses the row.
    session.add(
        Notifier(user_id=987, kind="apprise", name="made up", address_sealed=SECRET_IN_A_ROW)
    )
    with pytest.raises(IntegrityError) as no_user:
        session.flush()
    session.rollback()

    with pytest.raises(DBAPIError) as no_table:
        session.execute(
            text("INSERT INTO no_such_table VALUES (:value)"), {"value": SECRET_IN_A_ROW}
        )

    for caught in (twice, no_user, no_table):
        assert SECRET_IN_A_ROW not in str(caught.value)
        assert SECRET_IN_A_ROW not in repr(caught.value)
        assert SECRET_IN_A_ROW not in "".join(traceback.format_exception(caught.value))
        # The statement is still named, so the failure can be understood.
        assert "INSERT INTO" in str(caught.value)


def test_ensure_local_user_is_idempotent(session: Session) -> None:
    first = ensure_local_user(session)
    second = ensure_local_user(session)
    session.commit()

    assert first is second
    assert first.id == 1
    assert session.scalar(select(func.count()).select_from(User)) == 1


# --- alerts ------------------------------------------------------------------------------


def test_alert_defaults(session: Session) -> None:
    alert = _alert(session, _instrument(session))
    session.commit()
    session.refresh(alert)

    assert alert.status == "active" and alert.after_fire == "spend"
    assert alert.kind == "price"
    assert alert.rearm_margin_pct == Decimal("2")
    assert alert.cooldown_minutes == 60
    assert alert.note == ""
    assert alert.last_fired_at is None
    assert alert.threshold == Decimal("76.00") and isinstance(alert.threshold, Decimal)
    assert alert.armed is True and alert.target_known is True
    assert alert.follow_pct is None and alert.portfolio_id is None


def test_an_alert_stored_without_its_typed_day_takes_its_creation_day(session: Session) -> None:
    earlier = datetime(2026, 2, 27, 16, 5, tzinfo=UTC)
    instrument = _instrument(session)
    alert = _alert(session, instrument)
    other = _alert(session, instrument, created_at=earlier)
    # One whose target was typed again later says so, and is believed.
    edited = _alert(session, instrument, created_at=earlier, target_typed_at=NOW)
    session.commit()

    assert alert.target_typed_at == alert.created_at == NOW
    assert other.target_typed_at == other.created_at == earlier
    assert (edited.created_at, edited.target_typed_at) == (earlier, NOW)
    assert alert.target_typed_at.tzinfo is UTC


def test_an_alert_stored_with_neither_day_is_refused_as_before(session: Session) -> None:
    instrument = _instrument(session)
    with pytest.raises(IntegrityError):
        _alert(session, instrument, created_at=None)


def test_several_alerts_stored_at_once_each_take_their_own_creation_day(session: Session) -> None:
    instrument = _instrument(session)
    user = ensure_local_user(session)
    days = [datetime(2026, 2, day, 9, 30, tzinfo=UTC) for day in (3, 4, 5)]
    session.execute(
        insert(Alert),
        [
            {
                "user_id": user.id,
                "instrument_id": instrument.id,
                "direction": "rises_to",
                "threshold": Decimal(76),
                "original_threshold": Decimal(76),
                "created_at": day,
            }
            for day in days
        ],
    )

    found = session.scalars(select(Alert).order_by(Alert.id)).all()
    assert [alert.target_typed_at for alert in found] == days


def test_an_alert_of_each_new_kind_round_trips(session: Session) -> None:
    instrument = _instrument(session)
    user = ensure_local_user(session)
    portfolio = Portfolio(user_id=user.id, name="Made-up broker", created_at=NOW)
    session.add(portfolio)
    session.flush()
    move = _alert(
        session,
        instrument,
        kind="pct_day",
        direction="moves",
        threshold=Decimal(5),
        original_threshold=Decimal(5),
    )
    follow = _alert(
        session,
        instrument,
        kind="pct_cost",
        direction="falls_to",
        follow_pct=Decimal("12.5"),
        portfolio_id=portfolio.id,
        target_known=False,
        armed=False,
    )
    session.commit()
    session.expire_all()

    assert (move.kind, move.direction, move.follow_pct, move.portfolio_id) == (
        "pct_day",
        "moves",
        None,
        None,
    )
    assert follow.follow_pct == Decimal("12.5") and isinstance(follow.follow_pct, Decimal)
    assert (follow.portfolio_id, follow.target_known, follow.armed) == (portfolio.id, False, False)

    session.delete(portfolio)
    session.commit()
    assert [alert.id for alert in session.scalars(select(Alert))] == [move.id]


def test_alert_defaults_also_apply_to_rows_inserted_without_the_orm(session: Session) -> None:
    instrument = _instrument(session)
    user = ensure_local_user(session)
    session.execute(
        text(
            "INSERT INTO alerts (user_id, instrument_id, direction, threshold,"
            " original_threshold, created_at, target_typed_at)"
            " VALUES (:user, :instrument, 'falls_to', '70', '70', '2026-03-02 09:30:00.000000',"
            " '2026-03-02 09:30:00.000000')"
        ),
        {"user": user.id, "instrument": instrument.id},
    )

    alert = session.scalars(select(Alert)).one()

    assert (alert.kind, alert.status, alert.after_fire) == ("price", "active", "spend")
    assert alert.rearm_margin_pct == Decimal("2")
    assert alert.cooldown_minutes == 60
    assert alert.note == ""
    assert alert.created_at == NOW
    assert alert.armed is True and alert.target_known is True


def test_deleting_alert_keeps_its_log(session: Session) -> None:
    alert = _alert(session, _instrument(session))
    log = _log(session, alert)
    session.commit()

    session.delete(alert)
    session.commit()

    kept = session.scalars(select(NotificationLog)).one()
    assert kept.id == log.id
    assert kept.alert_id is None
    assert kept.price == Decimal("76.02")


def test_deleting_instrument_with_alerts_is_refused(session: Session) -> None:
    instrument = _instrument(session)
    _alert(session, instrument)
    session.commit()

    session.delete(instrument)
    with pytest.raises(IntegrityError):
        session.commit()


def test_deleting_instrument_without_alerts_removes_its_symbols(session: Session) -> None:
    instrument = _instrument(session)
    session.add(
        InstrumentSymbol(instrument_id=instrument.id, provider="yfinance", symbol="VOW3.DE")
    )
    session.commit()

    session.delete(instrument)
    session.commit()

    assert session.scalars(select(InstrumentSymbol)).all() == []


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("kind", "volume"),
        ("direction", "sideways"),
        ("after_fire", "explode"),
        ("status", "snoozed"),
        ("cooldown_minutes", -1),
    ],
)
def test_alert_refuses_values_outside_its_vocabulary(
    session: Session, column: str, value: object
) -> None:
    instrument = _instrument(session)
    with pytest.raises(IntegrityError):
        _alert(session, instrument, **{column: value})


def test_alert_needs_an_existing_instrument(session: Session) -> None:
    instrument = _instrument(session)
    with pytest.raises(IntegrityError):
        _alert(session, instrument, instrument_id=instrument.id + 1)


# --- instruments -------------------------------------------------------------------------


def test_one_symbol_per_provider(session: Session) -> None:
    first = _instrument(session)
    second = _instrument(session, ticker="VOW", name="Volkswagen AG St.")
    session.add(InstrumentSymbol(instrument_id=first.id, provider="yfinance", symbol="VOW3.DE"))
    session.commit()

    session.add(InstrumentSymbol(instrument_id=second.id, provider="yfinance", symbol="VOW3.DE"))
    with pytest.raises(IntegrityError):
        session.commit()


def test_one_instrument_has_one_symbol_per_provider(session: Session) -> None:
    instrument = _instrument(session)
    session.add(
        InstrumentSymbol(instrument_id=instrument.id, provider="yfinance", symbol="VOW3.DE")
    )
    session.commit()

    session.add(InstrumentSymbol(instrument_id=instrument.id, provider="yfinance", symbol="VOW3.F"))
    with pytest.raises(IntegrityError):
        session.commit()


def test_the_same_symbol_may_exist_at_two_providers(session: Session) -> None:
    instrument = _instrument(session)
    session.add_all(
        [
            InstrumentSymbol(instrument_id=instrument.id, provider="yfinance", symbol="VOW3.DE"),
            InstrumentSymbol(instrument_id=instrument.id, provider="fake", symbol="VOW3.DE"),
        ]
    )
    session.commit()

    assert session.scalar(select(func.count()).select_from(InstrumentSymbol)) == 2


def test_instrument_optional_columns(session: Session) -> None:
    fund = _instrument(session, kind="fund", mic=None, ticker="0P0000XYZ", quote_unit_scale=100)
    crypto = _instrument(session, kind="crypto", mic=None, ticker="BTC", base_asset="BTC")
    session.commit()

    assert (fund.mic, fund.base_asset, fund.quote_unit_scale) == (None, None, 100)
    assert crypto.base_asset == "BTC"


@pytest.mark.parametrize(
    ("column", "value"), [("kind", "bond"), ("quote_unit_scale", 0), ("quote_unit_scale", -100)]
)
def test_instrument_refuses_values_outside_its_vocabulary(
    session: Session, column: str, value: object
) -> None:
    with pytest.raises(IntegrityError):
        _instrument(session, **{column: value})


@pytest.mark.parametrize("scale", [1, 100, 1000])
def test_instrument_accepts_any_whole_number_of_quoted_units(session: Session, scale: int) -> None:
    instrument = _instrument(session, quote_unit_scale=scale)
    session.commit()
    session.refresh(instrument)

    assert instrument.quote_unit_scale == scale


def test_one_instrument_per_canonical_id(session: Session) -> None:
    _instrument(session, canonical_id="XETR:VOW3")
    session.commit()

    with pytest.raises(IntegrityError):
        _instrument(session, name="Volkswagen again", canonical_id="XETR:VOW3")


def test_many_instruments_may_be_waiting_for_a_canonical_id(session: Session) -> None:
    first = _instrument(session)
    second = _instrument(session, ticker="VOW")
    session.commit()

    assert first.canonical_id is None and second.canonical_id is None


def test_a_symbol_keeps_the_exchange_code_its_provider_gave(session: Session) -> None:
    instrument = _instrument(session)
    session.add_all(
        [
            InstrumentSymbol(
                instrument_id=instrument.id,
                provider="yfinance",
                symbol="VOW3.DE",
                exchange_code="GER",
            ),
            InstrumentSymbol(instrument_id=instrument.id, provider="fake", symbol="VOW3.DE"),
        ]
    )
    session.commit()
    session.expire_all()

    assert session.get_one(InstrumentSymbol, (instrument.id, "yfinance")).exchange_code == "GER"
    assert session.get_one(InstrumentSymbol, (instrument.id, "fake")).exchange_code is None


# --- timestamps --------------------------------------------------------------------------


def test_timestamps_come_back_timezone_aware_in_utc(session: Session) -> None:
    berlin_morning = datetime(2026, 3, 2, 10, 30, tzinfo=timezone(timedelta(hours=1)))
    instrument = _instrument(session, created_at=berlin_morning)
    session.commit()
    session.expire_all()

    assert instrument.created_at == NOW
    assert instrument.created_at.utcoffset() == timedelta(0)


def test_naive_timestamp_is_refused(session: Session) -> None:
    session.add(
        Instrument(
            kind="share",
            ticker="VOW3",
            name="Volkswagen AG Vz.",
            quote_currency="EUR",
            quote_unit_scale=1,
            created_at=datetime(2026, 3, 2, 9, 30),
        )
    )
    with pytest.raises(StatementError) as raised:
        session.flush()
    assert isinstance(raised.value.orig, ValueError)


def test_created_at_has_no_hidden_default(session: Session) -> None:
    session.add(
        Instrument(
            kind="share", ticker="VOW3", name="Volkswagen", quote_currency="EUR", quote_unit_scale=1
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()


# --- notifiers, log, settings ------------------------------------------------------------


def test_notifier_is_enabled_by_default(session: Session) -> None:
    notifier = Notifier(
        user_id=ensure_local_user(session).id,
        kind="apprise",
        name="Phone",
        address_sealed="sealed-token",
    )
    session.add(notifier)
    session.commit()
    session.refresh(notifier)

    assert notifier.enabled is True


def test_notifier_refuses_an_unknown_kind(session: Session) -> None:
    session.add(
        Notifier(
            user_id=ensure_local_user(session).id, kind="pigeon", name="Phone", address_sealed="x"
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()


def test_notification_log_roundtrip(session: Session) -> None:
    alert = _alert(session, _instrument(session))
    log = _log(session, alert, delivered=False, error="timed out", price=Decimal("0.00000433"))
    session.commit()
    session.refresh(log)

    assert log.alert_id == alert.id
    assert log.sent_at == NOW
    assert log.price == Decimal("0.00000433")
    assert log.delivered is False
    assert log.error == "timed out"
    assert log.read_at is None


def test_a_notification_needs_no_price(session: Session) -> None:
    # One that is not about a price: no alert, and no price either.
    log = NotificationLog(
        sent_at=NOW,
        cause="split_applied",
        channel="in_app",
        title="A split",
        body="Two for one.",
        delivered=True,
    )
    session.add(log)
    session.commit()
    session.refresh(log)

    assert log.price is None and log.alert_id is None
    # Nothing to send, and nothing more known about it.
    assert (log.attempts, log.next_attempt_at) == (0, None)
    assert (log.instrument_id, log.target, log.notifier_id, log.payload) == (None, None, None, None)


def test_a_notification_waiting_to_be_sent_round_trips(session: Session) -> None:
    instrument = _instrument(session)
    alert = _alert(session, instrument)
    notifier = Notifier(
        user_id=ensure_local_user(session).id, kind="webhook", name="Hook", address_sealed="x"
    )
    session.add(notifier)
    session.flush()
    later = NOW + timedelta(minutes=5)
    log = _log(
        session,
        alert,
        delivered=False,
        channel="Hook",
        instrument_id=instrument.id,
        target=Decimal("76.000000000000000001"),
        notifier_id=notifier.id,
        attempts=2,
        next_attempt_at=later,
        payload={"link": "/stock/1", "price": "76.02"},
    )
    session.commit()
    session.expire_all()

    assert log.target == Decimal("76.000000000000000001") and isinstance(log.target, Decimal)
    assert (log.attempts, log.next_attempt_at) == (2, later)
    assert log.payload == {"link": "/stock/1", "price": "76.02"}

    # It outlives its channel and its alert, and still says which stock it was about.
    session.delete(notifier)
    session.delete(alert)
    session.commit()
    assert (log.notifier_id, log.alert_id, log.instrument_id) == (None, None, instrument.id)


def test_a_split_is_not_announced_until_it_is_said_to_be(session: Session) -> None:
    instrument = _instrument(session)
    split = CorporateAction(
        instrument_id=instrument.id,
        type="split",
        ex_date=NOW.date(),
        ratio_from=1,
        ratio_to=3,
        source="fake",
        detected_at=NOW,
    )
    session.add(split)
    session.commit()
    assert split.announced_at is None

    split.announced_at = NOW + timedelta(minutes=1)
    session.commit()
    session.expire_all()
    assert split.announced_at == NOW + timedelta(minutes=1)


def test_a_pin_is_one_per_user_and_instrument_and_goes_with_its_instrument(
    session: Session,
) -> None:
    ensure_local_user(session)
    first, second = _instrument(session), _instrument(session, ticker="ZZZP")
    session.add(DashboardPin(user_id=1, instrument_id=first.id))
    session.add(DashboardPin(user_id=1, instrument_id=second.id, sort_order=1))
    session.commit()
    # The place in the order is 0 unless told, with the ORM and without it.
    assert session.get_one(DashboardPin, (1, first.id)).sort_order == 0
    session.execute(delete(DashboardPin).where(DashboardPin.instrument_id == first.id))
    session.execute(insert(DashboardPin).values(user_id=1, instrument_id=first.id))
    session.commit()
    assert session.get_one(DashboardPin, (1, first.id)).sort_order == 0

    with pytest.raises(IntegrityError):
        session.execute(insert(DashboardPin).values(user_id=1, instrument_id=first.id))
    session.rollback()
    with pytest.raises(IntegrityError):
        session.execute(insert(DashboardPin).values(user_id=1, instrument_id=999))
    session.rollback()
    with pytest.raises(IntegrityError):
        session.execute(insert(DashboardPin).values(user_id=999, instrument_id=second.id))
    session.rollback()

    session.delete(second)
    session.commit()
    assert [pin.instrument_id for pin in session.scalars(select(DashboardPin))] == [first.id]


def test_fundamentals_are_one_row_an_instrument_and_go_with_it(session: Session) -> None:
    first, second = _instrument(session), _instrument(session, ticker="ZZZP")
    session.add(
        FundamentalsRow(
            instrument_id=first.id,
            market_cap=Decimal("38190000000.000000000000000001"),
            market_cap_currency="EUR",
            trailing_pe=Decimal("32.31"),
            as_of=NOW,
            provider="made_up",
            fetched_at=NOW + timedelta(seconds=1),
        )
    )
    # An answer with nothing in it is still a row.
    session.add(
        FundamentalsRow(instrument_id=second.id, as_of=NOW, provider="made_up", fetched_at=NOW)
    )
    session.commit()
    session.expire_all()

    row = session.get_one(FundamentalsRow, first.id)
    assert (row.market_cap, row.market_cap_currency, row.trailing_pe) == (
        Decimal("38190000000.000000000000000001"),
        "EUR",
        Decimal("32.31"),
    )
    assert (row.as_of, row.fetched_at, row.provider) == (NOW, NOW + timedelta(seconds=1), "made_up")
    empty = session.get_one(FundamentalsRow, second.id)
    assert (empty.market_cap, empty.market_cap_currency, empty.trailing_pe) == (None, None, None)

    with pytest.raises(IntegrityError):
        session.execute(
            insert(FundamentalsRow).values(
                instrument_id=first.id, as_of=NOW, provider="other", fetched_at=NOW
            )
        )
    session.rollback()
    with pytest.raises(IntegrityError):
        session.execute(
            insert(FundamentalsRow).values(
                instrument_id=999, as_of=NOW, provider="made_up", fetched_at=NOW
            )
        )
    session.rollback()

    session.delete(second)
    session.commit()
    assert [r.instrument_id for r in session.scalars(select(FundamentalsRow))] == [first.id]


def test_setting_holds_json_under_user_and_key(session: Session) -> None:
    user = ensure_local_user(session)
    session.add(Setting(user_id=user.id, key="quiet_hours", value={"from": "22:00", "to": "07:00"}))
    session.commit()
    session.expire_all()

    assert session.get(Setting, (user.id, "quiet_hours")).value == {"from": "22:00", "to": "07:00"}  # type: ignore[union-attr]

    session.add(Setting(user_id=user.id, key="quiet_hours", value=None))
    with pytest.raises(IntegrityError):
        session.commit()


def test_two_engines_on_one_data_dir_see_the_same_data(
    settings: Settings, session: Session
) -> None:
    ensure_local_user(session)
    session.commit()

    other = make_engine(settings)
    try:
        with other.connect() as connection:
            assert connection.execute(text("SELECT id FROM users")).all() == [(1,)]
    finally:
        other.dispose()
