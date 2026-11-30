import asyncio
import dataclasses
import logging
import sys
import threading
import types
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from stocker.config import Settings
from stocker.datalayer import build_data_layer
from stocker.db.models import (
    Alert,
    FundamentalsRow,
    Instrument,
    InstrumentSymbol,
    QuoteCache,
    User,
)
from stocker.db.session import (
    ensure_local_user,
    make_engine,
    make_session_factory,
    run_migrations,
)
from stocker.main import _read_calendars, create_app
from stocker.providers.fake import FakeProvider, fake_spec
from stocker.services import pins
from stocker.services.calendars import CalendarService, ExchangeStatus


async def test_startup_migrates_and_creates_the_local_user(
    app: FastAPI, settings: Settings
) -> None:
    assert (settings.data_dir / "stocker.db").is_file()
    assert "alerts" in inspect(app.state.engine).get_table_names()
    with app.state.session_factory() as session:
        assert [user.id for user in session.scalars(select(User))] == [1]


async def test_starting_twice_on_the_same_data_keeps_one_user(settings: Settings) -> None:
    for _ in range(2):
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            with app.state.session_factory() as session:
                assert [user.id for user in session.scalars(select(User))] == [1]


async def test_startup_loads_the_exchange_table(app: FastAPI) -> None:
    exchange = app.state.exchanges.get("XLON")
    assert exchange is not None and exchange.currency == "GBP"


def test_creating_the_app_touches_nothing_on_disk(settings: Settings) -> None:
    create_app(settings)
    assert not settings.data_dir.exists()


async def test_pages_and_the_alert_check_share_one_data_layer(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[tuple[Any, Any]] = []

    def start_scheduler(
        app_state: Any, _settings: Settings, data: Any, clock: Any, *, daily_runs: Any = None
    ) -> None:
        started.append((data, clock))

    monkeypatch.setattr("stocker.main.start_scheduler", start_scheduler)
    app = create_app(settings.model_copy(update={"scheduler_enabled": True}))
    async with app.router.lifespan_context(app):
        assert started == [(app.state.data, app.state.clock)]
        assert started[0][0] is app.state.data
        # What the pages reach for is part of that same layer.
        assert app.state.provider is app.state.data.fake
        assert app.state.exchanges is app.state.data.exchanges


async def test_stocker_logs_at_info_to_stderr_while_the_app_is_up(
    settings: Settings, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    log = logging.getLogger("stocker.scheduler.runner")
    stocker_log = logging.getLogger("stocker")
    handlers_before = list(stocker_log.handlers)
    root_handlers_before = list(logging.getLogger().handlers)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        assert stocker_log.getEffectiveLevel() == logging.INFO
        log.info("Alert check: a made-up summary")
        log.debug("a detail nobody asked for")
        # Nothing was done to the root logger.
        assert logging.getLogger().handlers == root_handlers_before
    assert stocker_log.handlers == handlers_before

    lines = capsys.readouterr().err.splitlines()
    (line,) = [line for line in lines if "made-up summary" in line]
    # A timestamp, the level and the logger come before the message.
    assert line.endswith("INFO stocker.scheduler.runner: Alert check: a made-up summary")
    assert line[:4].isdigit() and line[4] == "-"
    assert not any("nobody asked" in line for line in lines)
    # Records still reach the root logger, where pytest (and anyone else) can see them.
    assert "Alert check: a made-up summary" in caplog.text


async def test_starting_twice_does_not_log_everything_twice(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    for _ in range(2):
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            pass
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        logging.getLogger("stocker.main").warning("said once")
    assert capsys.readouterr().err.count("said once") == 1


async def test_starting_on_a_plan_1_database_keeps_its_instruments_and_alerts(
    settings: Settings,
) -> None:
    engine = make_engine(settings)
    try:
        run_migrations(engine, "0001")
        with engine.begin() as connection:
            for statement in (
                "INSERT INTO users VALUES (1, 'local')",
                "INSERT INTO instruments VALUES (7, 'share', NULL, 'ZZZT.DE', 'MADE-UP AG',"
                " 'EUR', 1, NULL, '2026-01-02 15:00:00.000000')",
                "INSERT INTO instrument_symbols VALUES (7, 'yfinance', 'ZZZT.DE')",
                "INSERT INTO alerts (id, user_id, instrument_id, direction, threshold,"
                " original_threshold, created_at)"
                " VALUES (3, 1, 7, 'rises_to', '76', '76', '2026-01-02 15:00:00.000000')",
            ):
                connection.execute(text(statement))
    finally:
        engine.dispose()

    app = create_app(settings)
    async with app.router.lifespan_context(app):
        with app.state.session_factory() as session:
            instrument = session.get_one(Instrument, 7)
            alert = session.get_one(Alert, 3)
            symbol = session.get_one(InstrumentSymbol, (7, "yfinance"))
            assert (instrument.ticker, instrument.canonical_id) == ("ZZZT.DE", None)
            assert (alert.instrument_id, alert.status) == (7, "active")
            assert (symbol.symbol, symbol.exchange_code) == ("ZZZT.DE", None)
            assert session.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
            assert session.execute(text("PRAGMA foreign_key_check")).all() == []


async def test_a_reference_to_a_missing_row_does_not_stop_an_up_to_date_database_starting(
    settings: Settings,
) -> None:
    engine = make_engine(settings)
    try:
        run_migrations(engine)
        with engine.connect() as connection:
            # Only a tool that does not enforce foreign keys can leave such a row behind.
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            connection.exec_driver_sql(
                "INSERT INTO instrument_symbols (instrument_id, provider, symbol)"
                " VALUES (99, 'yfinance', 'ZZZT')"
            )
            connection.commit()
    finally:
        engine.dispose()

    app = create_app(settings)
    async with app.router.lifespan_context(app):
        with app.state.session_factory() as session:
            assert [user.id for user in session.scalars(select(User))] == [1]
            assert len(session.execute(text("PRAGMA foreign_key_check")).all()) == 1


async def test_with_the_real_providers_the_pages_and_the_api_answer(settings: Settings) -> None:
    app = create_app(settings.model_copy(update={"provider": "yfinance"}))
    async with app.router.lifespan_context(app):
        assert app.state.data.fake is None
        assert app.state.provider is app.state.data.router
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            assert (await client.get("/api/v1/notifications")).json() == []
            assert (await client.get("/alerts")).status_code == 200


async def test_quotes_kept_too_long_are_deleted_at_start_without_the_scheduler(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A made-up source whose terms let its quotes be kept for a day at most.
    module = types.ModuleType("made_up_short_module")
    module.SPEC = dataclasses.replace(  # type: ignore[attr-defined]
        fake_spec(FakeProvider()), id="made_up_short", storage="cache_24h"
    )
    monkeypatch.setitem(sys.modules, module.__name__, module)

    def build(settings: Settings, clock: Any, session_factory: Any) -> Any:
        return build_data_layer(settings, clock, session_factory, modules=[module.__name__])

    monkeypatch.setattr("stocker.main.build_data_layer", build)
    settings = settings.model_copy(update={"provider": "yfinance"})
    assert settings.scheduler_enabled is False
    now = datetime.now(UTC)
    engine = make_engine(settings)
    try:
        run_migrations(engine)
        with Session(engine) as session, session.begin():
            for instrument_id, age in ((1, timedelta(hours=25)), (2, timedelta(hours=23))):
                session.add(
                    Instrument(
                        id=instrument_id,
                        kind="crypto",
                        ticker=f"ZZZ{instrument_id}-EUR",
                        name="Made-up Coin",
                        quote_currency="EUR",
                        quote_unit_scale=1,
                        created_at=now,
                    )
                )
                session.flush()
                session.add(
                    QuoteCache(
                        instrument_id=instrument_id,
                        price=Decimal("25000"),
                        currency="EUR",
                        as_of=now - age,
                        provider="made_up_short",
                        fetched_at=now - age,
                    )
                )
                session.add(
                    FundamentalsRow(
                        instrument_id=instrument_id,
                        market_cap=Decimal("1000000"),
                        market_cap_currency="EUR",
                        as_of=now - age,
                        provider="made_up_short",
                        fetched_at=now - age,
                    )
                )
    finally:
        engine.dispose()

    app = create_app(settings)
    with caplog.at_level(logging.INFO, logger="stocker.main"):
        async with app.router.lifespan_context(app):
            assert app.state.scheduler is None
            with app.state.session_factory() as session:
                assert session.scalars(select(QuoteCache.instrument_id)).all() == [2]
                # A market value is its source's data like a price, and goes the same way.
                assert session.scalars(select(FundamentalsRow.instrument_id)).all() == [2]
    assert [r.getMessage() for r in caplog.records] == [
        "Stored quotes: 1 deleted, kept as long as their source allows",
        "Stored market values: 1 deleted, kept as long as their source allows",
    ]


async def test_a_purge_that_fails_does_not_stop_the_start(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def purge_expired(self: object) -> int:
        raise OSError("disk says madeupmadeup5678")

    monkeypatch.setattr("stocker.services.quotes.QuoteService.purge_expired", purge_expired)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        assert app.state.data is not None
    (warning,) = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "OSError" in warning and "madeupmadeup5678" not in warning


async def test_a_purge_of_market_values_that_fails_does_not_stop_the_start(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def purge_expired(self: object) -> int:
        raise OSError("disk says madeupmadeup5678")

    monkeypatch.setattr(
        "stocker.services.fundamentals.FundamentalsService.purge_expired", purge_expired
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        assert app.state.data is not None
    (warning,) = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "market values" in warning
    assert "OSError" in warning and "madeupmadeup5678" not in warning


# --- the opening hours are read ahead of the first page ----------------------------------


def follow_some(settings: Settings) -> None:
    """Store a share in Munich with an alert, one in Hanover that is pinned, a coin that
    is pinned, and a share in Hamburg that nobody follows."""
    now = datetime.now(UTC)
    engine = make_engine(settings)
    try:
        run_migrations(engine)
        with Session(engine) as session, session.begin():
            ensure_local_user(session)
            rows = (("share", "XMUN"), ("share", "XHAN"), ("crypto", None), ("share", "XHAM"))
            for instrument_id, (kind, mic) in enumerate(rows, start=1):
                session.add(
                    Instrument(
                        id=instrument_id,
                        kind=kind,
                        mic=mic,
                        ticker=f"ZZZ{instrument_id}",
                        name="Made-up",
                        quote_currency="EUR",
                        quote_unit_scale=1,
                        created_at=now,
                    )
                )
            session.flush()
            session.add(
                Alert(
                    user_id=1,
                    instrument_id=1,
                    direction="rises_to",
                    threshold=Decimal("76"),
                    original_threshold=Decimal("76"),
                    status="paused",
                    note="",
                    created_at=now,
                )
            )
            pins.add_pin(session, 2)
            pins.add_pin(session, 3)
    finally:
        engine.dispose()


async def test_the_calendars_of_what_is_followed_are_read_in_the_background_at_start(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    follow_some(settings)
    asked: list[tuple[str, bool]] = []
    go_on = threading.Event()
    real_status = CalendarService.status

    def status(self: CalendarService, mic: str, at: datetime | None = None) -> ExchangeStatus:
        # As slow as a calendar's first reading can be: it waits to be let go.
        assert go_on.wait(timeout=10)
        asked.append((mic, threading.current_thread() is threading.main_thread()))
        return real_status(self, mic, at)

    monkeypatch.setattr(CalendarService, "status", status)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        # The start did not wait for it, and neither does a request.
        assert asked == []
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as c:
            assert (await c.get("/healthz")).status_code == 200
        assert asked == []
        go_on.set()
        # Stopping skips what is not yet read, so both are waited for before it.
        for _ in range(1000):
            if len(asked) == 2:
                break
            await asyncio.sleep(0.01)
    # Each followed exchange once, on a worker thread; no coin, and nothing unfollowed.
    assert sorted(asked) == [("XHAN", False), ("XMUN", False)]


FIVE_EXCHANGES = ("XHAM", "XHAN", "XLON", "XMUN", "XNYS")


def follow_five(settings: Settings) -> None:
    """Store a pinned share on each of five exchanges."""
    now = datetime.now(UTC)
    engine = make_engine(settings)
    try:
        run_migrations(engine)
        with Session(engine) as session, session.begin():
            ensure_local_user(session)
            for instrument_id, mic in enumerate(FIVE_EXCHANGES, start=1):
                session.add(
                    Instrument(
                        id=instrument_id,
                        kind="share",
                        mic=mic,
                        ticker=f"ZZZ{instrument_id}",
                        name="Made-up",
                        quote_currency="EUR",
                        quote_unit_scale=1,
                        created_at=now,
                    )
                )
            session.flush()
            for instrument_id in range(1, len(FIVE_EXCHANGES) + 1):
                pins.add_pin(session, instrument_id)
    finally:
        engine.dispose()


def test_the_warm_up_reads_no_further_exchange_once_told_to_stop(settings: Settings) -> None:
    follow_five(settings)
    stop = threading.Event()
    asked: list[str] = []

    class Calendars:
        def status(self, mic: str, at: datetime | None = None) -> None:
            asked.append(mic)
            # Told to stop while the first is being read: that one is finished.
            stop.set()

    engine = make_engine(settings)
    try:
        data: Any = types.SimpleNamespace(
            session_factory=make_session_factory(engine), calendars=Calendars()
        )
        _read_calendars(data, stop)
    finally:
        engine.dispose()

    # One of five, and the other four are skipped.
    assert asked == ["XHAM"]


def test_a_warm_up_told_to_stop_before_it_began_reads_nothing(settings: Settings) -> None:
    follow_five(settings)
    stop = threading.Event()
    stop.set()
    asked: list[str] = []

    class Calendars:
        def status(self, mic: str, at: datetime | None = None) -> None:
            asked.append(mic)

    engine = make_engine(settings)
    try:
        data: Any = types.SimpleNamespace(
            session_factory=make_session_factory(engine), calendars=Calendars()
        )
        _read_calendars(data, stop)
    finally:
        engine.dispose()

    assert asked == []


async def test_stopping_does_not_wait_for_calendars_nobody_will_read(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    follow_five(settings)
    asked: list[str] = []
    reading = threading.Event()
    stops: list[threading.Event] = []
    told: list[bool] = []

    def read_calendars(data: Any, stop: threading.Event) -> None:
        stops.append(stop)
        _read_calendars(data, stop)

    def status(self: CalendarService, mic: str, at: datetime | None = None) -> None:
        asked.append(mic)
        reading.set()
        # As slow as a calendar's first reading can be: it is still being read when
        # stocker is told to stop, and returns once the warm-up has been told too. What
        # the wait came to is kept: nothing raised on this thread reaches the test.
        told.append(stops[0].wait(timeout=3))

    monkeypatch.setattr("stocker.main._read_calendars", read_calendars)
    monkeypatch.setattr(CalendarService, "status", status)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        assert await asyncio.to_thread(reading.wait, 10)
        assert not stops[0].is_set()
    # The one being read was finished and the other four skipped. The stop came before
    # the wait for the reading: had it come after, the reading would have waited in
    # vain, each of the five in turn.
    assert told == [True]
    assert asked == ["XHAM"]


async def test_calendars_that_cannot_be_read_ahead_are_said_once_and_stop_nothing(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    follow_some(settings)
    asked = threading.Event()

    def status(self: CalendarService, mic: str, at: datetime | None = None) -> ExchangeStatus:
        asked.set()
        raise OSError("disk says madeupmadeup5678")

    monkeypatch.setattr(CalendarService, "status", status)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        assert app.state.data is not None
        # Stopping skips what is not yet read, so the reading is waited for before it.
        assert await asyncio.to_thread(asked.wait, 10)
    (warning,) = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "OSError" in warning and "madeupmadeup5678" not in warning
