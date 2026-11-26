import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from stocker.clock import SystemClock
from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.models import (
    Alert,
    Instrument,
    InstrumentSymbol,
    NotificationLog,
    PriceBar,
    Setting,
)
from stocker.db.models import Notifier as NotifierRow
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.types import Bar, BarSeries, InstrumentKind, Split, SymbolInfo
from stocker.main import create_app
from stocker.providers.fake import FakeNotifier, FakeProvider
from stocker.scheduler import jobs
from stocker.scheduler.jobs import (
    DAILY_COMPLETED_KEY,
    DAILY_STARTED_KEY,
    DailyRuns,
    FailureLog,
    check_and_deliver,
    daily_runs,
)
from stocker.scheduler.runner import (
    ALERT_JOB_ID,
    DAILY_JOB_ID,
    DELIVERY_JOB_ID,
    PURGE_JOB_ID,
    REPAIR_JOB_ID,
    AlreadyRunning,
    SchedulerLock,
    first_daily_run,
    start_scheduler,
    stop_scheduler,
)
from stocker.services.alert_dispatch import IN_APP_CHANNEL, Channel, enqueue
from stocker.services.calendars import OVERRIDE_FILE
from stocker.services.outbox import Due
from stocker.services.portfolios import create_portfolio
from stocker.services.splits import SPLIT_CAUSE
from stocker.services.trades import NewTrade, add_trade


def lock_is_free(data_dir: Path) -> bool:
    probe = SchedulerLock(data_dir)
    try:
        probe.acquire()
    except AlreadyRunning:
        return False
    probe.release()
    return True


def test_second_lock_is_refused(tmp_path: Path) -> None:
    a = SchedulerLock(tmp_path)
    a.acquire()
    with pytest.raises(AlreadyRunning):
        SchedulerLock(tmp_path).acquire()
    a.release()
    b = SchedulerLock(tmp_path)
    b.acquire()
    b.release()


def test_lock_lives_in_the_data_directory_and_creates_it(tmp_path: Path) -> None:
    data_dir = tmp_path / "not" / "there" / "yet"
    lock = SchedulerLock(data_dir)
    lock.acquire()
    assert (data_dir / "scheduler.lock").is_file()
    lock.release()


def test_release_twice_and_release_without_acquire_are_harmless(tmp_path: Path) -> None:
    lock = SchedulerLock(tmp_path)
    lock.release()
    lock.acquire()
    lock.release()
    lock.release()
    assert lock_is_free(tmp_path)


def test_refused_lock_leaves_the_holder_locked(tmp_path: Path) -> None:
    holder = SchedulerLock(tmp_path)
    holder.acquire()
    refused = SchedulerLock(tmp_path)
    with pytest.raises(AlreadyRunning):
        refused.acquire()
    refused.release()
    assert not lock_is_free(tmp_path)
    holder.release()


@pytest.fixture
def enabled(settings: Settings) -> Settings:
    # An hour between runs: no job comes due while a test is running.
    return settings.model_copy(update={"scheduler_enabled": True, "alert_interval_seconds": 3600})


async def test_scheduler_does_not_start_when_disabled(app: FastAPI, settings: Settings) -> None:
    assert settings.scheduler_enabled is False
    assert app.state.scheduler is None
    assert lock_is_free(settings.data_dir)


async def test_start_scheduler_schedules_the_alert_check(app: FastAPI, enabled: Settings) -> None:
    clock = SystemClock()
    before = clock.now()
    scheduler = start_scheduler(app.state, enabled, app.state.data, clock)
    try:
        assert scheduler.running
        assert app.state.scheduler is scheduler
        assert not lock_is_free(enabled.data_dir)
        job, repair, _delivery, _daily, purge = scheduler.get_jobs()
        assert job.id == ALERT_JOB_ID
        assert repair.id == REPAIR_JOB_ID
        assert purge.id == PURGE_JOB_ID
        assert purge.trigger.interval == timedelta(hours=1)
        assert (purge.max_instances, purge.coalesce) == (1, True)
        # Once, half a minute after the start, however busy the loop is at that moment.
        assert timedelta(seconds=30) <= repair.next_run_time - before <= timedelta(seconds=31)
        assert repair.trigger.get_next_fire_time(repair.next_run_time, repair.next_run_time) is None
        assert repair.misfire_grace_time is None
        assert job.trigger.interval == timedelta(seconds=3600)
        assert job.max_instances == 1
        assert job.coalesce is True
        assert timedelta(seconds=5) <= job.next_run_time - before <= timedelta(seconds=6)
    finally:
        await stop_scheduler(app.state)
    assert not scheduler.running
    assert app.state.scheduler is None
    assert lock_is_free(enabled.data_dir)


async def test_start_scheduler_refuses_when_another_instance_holds_the_lock(
    app: FastAPI, enabled: Settings
) -> None:
    holder = SchedulerLock(enabled.data_dir)
    holder.acquire()
    clock = SystemClock()
    with pytest.raises(AlreadyRunning):
        start_scheduler(app.state, enabled, app.state.data, clock)
    assert app.state.scheduler is None
    holder.release()


async def test_scheduled_job_checks_alerts_against_the_app_database(
    app: FastAPI, enabled: Settings, fake_provider: FakeProvider
) -> None:
    now = datetime.now(UTC)
    with app.state.session_factory.begin() as session:
        instrument = Instrument(
            kind="share",
            ticker="GOOD",
            name="Good plc",
            quote_currency="EUR",
            quote_unit_scale=1,
            created_at=now,
        )
        session.add(instrument)
        session.flush()
        session.add(InstrumentSymbol(instrument_id=instrument.id, provider="fake", symbol="GOOD"))
        session.add(
            Alert(
                user_id=1,
                instrument_id=instrument.id,
                direction="rises_to",
                threshold=Decimal("5"),
                original_threshold=Decimal("5"),
                created_at=now,
            )
        )
    clock = SystemClock()
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    scheduler = start_scheduler(app.state, enabled, app.state.data, clock)
    try:
        await scheduler.get_job(ALERT_JOB_ID).func()
    finally:
        await stop_scheduler(app.state)

    with app.state.session_factory() as session:
        assert session.scalars(select(Alert.status)).all() == ["fired"]
        assert session.scalars(select(NotificationLog.channel)).all() == ["in_app"]


async def test_scheduled_job_sends_what_fired_through_the_layers_own_notifiers(
    app: FastAPI,
    enabled: Settings,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    with app.state.session_factory.begin() as session:
        instrument = Instrument(
            kind="share",
            ticker="GOOD",
            name="Good plc",
            quote_currency="EUR",
            quote_unit_scale=1,
            created_at=now,
        )
        session.add(instrument)
        session.flush()
        session.add(InstrumentSymbol(instrument_id=instrument.id, provider="fake", symbol="GOOD"))
        session.add(
            Alert(
                user_id=1,
                instrument_id=instrument.id,
                direction="rises_to",
                threshold=Decimal("5"),
                original_threshold=Decimal("5"),
                created_at=now,
            )
        )
        # Never unsealed here: the layer's own lookup is stood in for.
        saved = NotifierRow(user_id=1, kind="apprise", name="phone", address_sealed="sealed")
        session.add(saved)
        session.flush()
        saved_id = saved.id
    phone = FakeNotifier(channel="phone")
    asked: list[int | None] = []

    def notifier_for(self: DataLayer, due: Due) -> FakeNotifier:
        asked.append(due.notifier_id)
        return phone

    monkeypatch.setattr(DataLayer, "notifier_for", notifier_for)
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    scheduler = start_scheduler(app.state, enabled, app.state.data, SystemClock())
    try:
        await scheduler.get_job(ALERT_JOB_ID).func()
    finally:
        await stop_scheduler(app.state)

    assert asked == [saved_id]
    assert [title for title, _body, _url in phone.sent] == ["Good plc reached €10.00"]
    with app.state.session_factory() as session:
        rows = session.scalars(select(NotificationLog).order_by(NotificationLog.id)).all()
        assert [(row.channel, row.delivered) for row in rows] == [
            ("in_app", True),
            ("phone", True),
        ]


async def test_scheduled_job_fetches_a_stocks_splits_before_it_fires_an_alert_on_it(
    app: FastAPI, enabled: Settings, fake_provider: FakeProvider
) -> None:
    now = datetime.now(UTC)
    with app.state.session_factory.begin() as session:
        instrument = Instrument(
            kind="share",
            ticker="ZZZT",
            name="Made-up plc",
            quote_currency="EUR",
            quote_unit_scale=1,
            created_at=now,
        )
        session.add(instrument)
        session.flush()
        session.add(InstrumentSymbol(instrument_id=instrument.id, provider="fake", symbol="ZZZT"))
        session.add(
            Alert(
                user_id=1,
                instrument_id=instrument.id,
                direction="falls_to",
                threshold=Decimal("300"),
                original_threshold=Decimal("300"),
                created_at=now - timedelta(days=8),
            )
        )
    # A 3 for 1 split takes effect today: the price is a third of yesterday's close.
    fake_provider.set_splits(
        "ZZZT", [Split(ex_date=now.date(), ratio_from=1, ratio_to=3, source="fake")]
    )
    fake_provider.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("885"))
    scheduler = start_scheduler(app.state, enabled, app.state.data, SystemClock())
    try:
        await scheduler.get_job(ALERT_JOB_ID).func()
    finally:
        await stop_scheduler(app.state)

    with app.state.session_factory() as session:
        alert = session.scalars(select(Alert)).one()
        assert (alert.threshold, alert.original_threshold, alert.status) == (
            Decimal("100"),
            Decimal("300"),
            "active",
        )
        # Nothing fired. What the log holds is the notice that the split moved the target.
        assert [row.cause for row in session.scalars(select(NotificationLog))] == [SPLIT_CAUSE]


async def test_scheduled_job_works_out_a_followed_cost_before_it_judges_the_alert(
    app: FastAPI, enabled: Settings, fake_provider: FakeProvider
) -> None:
    # G16: 20 bought at 50 and 20 at 70 cost 60 a share, and 20% above that is 72. The
    # target stored is the 60 of before the second buy, which 61 would meet.
    now = datetime.now(UTC)
    with app.state.session_factory.begin() as session:
        instrument = Instrument(
            kind="share",
            ticker="ZZZE",
            name="Made-up plc",
            quote_currency="EUR",
            quote_unit_scale=1,
            created_at=now,
        )
        session.add(instrument)
        session.flush()
        session.add(InstrumentSymbol(instrument_id=instrument.id, provider="fake", symbol="ZZZE"))
        portfolio = create_portfolio(session, "Broker A", now=now)
        for price in ("50", "70"):
            add_trade(
                session,
                NewTrade(
                    portfolio_id=portfolio.id,
                    instrument_id=instrument.id,
                    side="buy",
                    trade_date=(now - timedelta(days=30)).date(),
                    quantity=Decimal(20),
                    price=Decimal(price),
                ),
                now=now,
                locale="en_GB",
            )
        session.add(
            Alert(
                user_id=1,
                instrument_id=instrument.id,
                kind="pct_cost",
                follow_pct=Decimal(20),
                direction="rises_to",
                threshold=Decimal("60"),
                original_threshold=Decimal("60"),
                created_at=now,
            )
        )
    fake_provider.set_quote("ZZZE", Decimal("61"), "EUR")
    scheduler = start_scheduler(app.state, enabled, app.state.data, SystemClock())
    try:
        await scheduler.get_job(ALERT_JOB_ID).func()
    finally:
        await stop_scheduler(app.state)

    with app.state.session_factory() as session:
        alert = session.scalars(select(Alert)).one()
        assert (alert.threshold, alert.status) == (Decimal("72"), "active")
        assert session.scalars(select(NotificationLog)).all() == []


async def test_the_scheduler_also_sends_on_its_own_timer(
    app: FastAPI,
    enabled: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A notice that waits, as a split's does after `stocker sync`: no alert check wrote it,
    # and none has to run for it to be sent.
    now = datetime.now(UTC)
    with app.state.session_factory.begin() as session:
        entry = NotificationLog(
            sent_at=now,
            cause=SPLIT_CAUSE,
            channel=IN_APP_CHANNEL,
            title="Made-up plc split 3 for 1",
            body="Your shares and targets were changed to match.",
            delivered=True,
        )
        session.add(entry)
        enqueue(session, entry, [Channel(None, "phone", "apprise")], {})
    phone = FakeNotifier(channel="phone")
    monkeypatch.setattr(DataLayer, "notifier_for", lambda self, due: phone)
    scheduler = start_scheduler(app.state, enabled, app.state.data, SystemClock())
    try:
        delivery = scheduler.get_job(DELIVERY_JOB_ID)
        assert delivery.trigger.interval == timedelta(seconds=60)
        assert (delivery.max_instances, delivery.coalesce) == (1, True)
        with caplog.at_level(logging.INFO, logger="stocker.scheduler.runner"):
            await delivery.func()
            # Nothing is waiting any more: nothing is sent, and nothing is said.
            await delivery.func()
    finally:
        await stop_scheduler(app.state)

    assert [title for title, _body, _url in phone.sent] == ["Made-up plc split 3 for 1"]
    with app.state.session_factory() as session:
        rows = session.scalars(select(NotificationLog).order_by(NotificationLog.id)).all()
        assert [(row.channel, row.delivered) for row in rows] == [
            ("in_app", True),
            ("phone", True),
        ]
    assert [r.getMessage() for r in caplog.records if r.name == "stocker.scheduler.runner"] == [
        "Notifications: 1 sent, 0 to be tried again, 0 given up"
    ]


async def test_a_check_that_fails_still_sends_what_is_waiting(
    app: FastAPI, enabled: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    with app.state.session_factory.begin() as session:
        entry = NotificationLog(
            sent_at=now,
            cause=SPLIT_CAUSE,
            channel=IN_APP_CHANNEL,
            title="Made-up plc split 3 for 1",
            body="Your shares and targets were changed to match.",
            delivered=True,
        )
        session.add(entry)
        enqueue(session, entry, [Channel(None, "phone", "apprise")], {})
    phone = FakeNotifier(channel="phone")
    monkeypatch.setattr(DataLayer, "notifier_for", lambda self, due: phone)

    def unreadable(*args: object) -> None:
        raise RuntimeError("the alerts could not be read")

    monkeypatch.setattr(jobs, "_load", unreadable)

    with pytest.raises(RuntimeError, match="could not be read"):
        await check_and_deliver(app.state.data, enabled, SystemClock(), failure_log=FailureLog())

    assert [title for title, _body, _url in phone.sent] == ["Made-up plc split 3 for 1"]


async def test_scheduled_job_fires_nothing_on_a_price_from_a_closed_exchange(
    settings: Settings, enabled: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    # The job asks the layer's own calendars. New York is shut on every day this test
    # can fall on, by the user's own file, and the source stamps its price "now".
    now = datetime.now(UTC)
    days = ", ".join(f'"{(now + timedelta(days=d)).date()}"' for d in (-1, 0, 1))
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / OVERRIDE_FILE).write_text(f"[XNYS]\nclosed = [{days}]\n", "utf-8")
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        with app.state.session_factory.begin() as session:
            for ticker, mic in (("ZZZN", "XNYS"), ("ZZZX", None)):
                instrument = Instrument(
                    kind="share",
                    mic=mic,
                    ticker=ticker,
                    name="Made-up plc",
                    quote_currency="USD",
                    quote_unit_scale=1,
                    created_at=now,
                )
                session.add(instrument)
                session.flush()
                session.add(
                    InstrumentSymbol(instrument_id=instrument.id, provider="fake", symbol=ticker)
                )
                session.add(
                    Alert(
                        user_id=1,
                        instrument_id=instrument.id,
                        direction="rises_to",
                        threshold=Decimal("400"),
                        original_threshold=Decimal("400"),
                        created_at=now,
                    )
                )
        for ticker in ("ZZZN", "ZZZX"):
            app.state.provider.set_quote(ticker, Decimal("412"), "USD")
        scheduler = start_scheduler(app.state, enabled, app.state.data, SystemClock())
        try:
            with caplog.at_level(logging.INFO, logger="stocker.scheduler.runner"):
                await scheduler.get_job(ALERT_JOB_ID).func()
        finally:
            await stop_scheduler(app.state)

        with app.state.session_factory() as session:
            # The one with no exchange fired. The one in New York did not, and is no failure.
            assert session.scalars(select(Alert.status).order_by(Alert.id)).all() == [
                "active",
                "fired",
            ]
    assert [r.getMessage() for r in caplog.records if r.name == "stocker.scheduler.runner"] == [
        "Alert check: 1 checked, 1 fired, 0 armed again, 0 could not be checked, "
        "1 with their exchange closed, 0 with no cost to follow"
    ]


async def test_app_runs_the_scheduler_while_it_is_up_and_releases_the_lock_after(
    enabled: Settings,
) -> None:
    app = create_app(enabled)
    async with app.router.lifespan_context(app):
        scheduler = app.state.scheduler
        assert scheduler.running
        assert [job.id for job in scheduler.get_jobs()] == [
            ALERT_JOB_ID,
            REPAIR_JOB_ID,
            DELIVERY_JOB_ID,
            DAILY_JOB_ID,
            PURGE_JOB_ID,
        ]
        assert not lock_is_free(enabled.data_dir)
    assert not scheduler.running
    assert lock_is_free(enabled.data_dir)


async def test_app_still_serves_when_another_instance_runs_the_scheduler(
    enabled: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    holder = SchedulerLock(enabled.data_dir)
    holder.acquire()
    app = create_app(enabled)
    async with app.router.lifespan_context(app):
        assert app.state.scheduler is None
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            assert (await client.get("/healthz")).status_code == 200
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "already" in errors[0].getMessage()
    assert not lock_is_free(enabled.data_dir)  # stopping the app did not take the holder's lock
    holder.release()


async def test_scheduled_job_logs_a_summary_and_each_lasting_failure_once(
    app: FastAPI, enabled: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    now = datetime.now(UTC)
    with app.state.session_factory.begin() as session:
        instrument = Instrument(
            kind="share",
            ticker="GONE",
            name="Gone plc",
            quote_currency="EUR",
            quote_unit_scale=1,
            created_at=now,
        )
        session.add(instrument)
        session.flush()
        session.add(InstrumentSymbol(instrument_id=instrument.id, provider="fake", symbol="GONE.L"))
        session.add(
            Alert(
                user_id=1,
                instrument_id=instrument.id,
                direction="rises_to",
                threshold=Decimal("5"),
                original_threshold=Decimal("5"),
                created_at=now,
            )
        )
    clock = SystemClock()
    scheduler = start_scheduler(app.state, enabled, app.state.data, clock)
    try:
        with caplog.at_level(logging.INFO):
            for _ in range(3):
                await scheduler.get_job(ALERT_JOB_ID).func()
    finally:
        await stop_scheduler(app.state)

    summaries = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and r.name == "stocker.scheduler.runner"
    ]
    assert (
        summaries
        == [
            "Alert check: 0 checked, 0 fired, 0 armed again, 1 could not be checked, "
            "0 with their exchange closed, 0 with no cost to follow"
        ]
        * 3
    )
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "GONE.L" in warnings[0] and "SymbolNotSupported" in warnings[0]


def _plan_1_instrument(app: FastAPI, symbol: str, kind: InstrumentKind = "share") -> None:
    """An instrument as Plan 1 stored it, with an alert that the price 10 fires."""
    now = datetime.now(UTC)
    with app.state.session_factory.begin() as session:
        instrument = Instrument(
            kind=kind,
            ticker=symbol,
            name="MADE-UP CO",
            quote_currency="EUR",
            quote_unit_scale=1,
            created_at=now,
        )
        session.add(instrument)
        session.flush()
        session.add(InstrumentSymbol(instrument_id=instrument.id, provider="fake", symbol=symbol))
        session.add(
            Alert(
                user_id=1,
                instrument_id=instrument.id,
                direction="rises_to",
                threshold=Decimal("5"),
                original_threshold=Decimal("5"),
                created_at=now,
            )
        )


def _described(symbol: str, kind: InstrumentKind = "share") -> SymbolInfo:
    return SymbolInfo(
        symbol=symbol,
        name="Made-up Company",
        kind=kind,
        currency="EUR",
        unit_scale=1,
        exchange_code="GER",
        base_asset=None,
        source="fake",
    )


async def test_repair_job_gives_plan_1_instruments_their_identity(
    app: FastAPI,
    enabled: Settings,
    fake_provider: FakeProvider,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A coin: the exchange table knows no exchange for the fake provider's shares.
    _plan_1_instrument(app, "ZZZ-EUR", "crypto")
    clock = SystemClock()
    provider = fake_provider
    provider.set_info("ZZZ-EUR", _described("ZZZ-EUR", "crypto"))
    scheduler = start_scheduler(app.state, enabled, app.state.data, clock)
    try:
        with caplog.at_level(logging.INFO, logger="stocker.scheduler.runner"):
            await scheduler.get_job(REPAIR_JOB_ID).func()
            await scheduler.get_job(REPAIR_JOB_ID).func()
    finally:
        await stop_scheduler(app.state)

    with app.state.session_factory() as session:
        instrument = session.scalars(select(Instrument)).one()
        symbol = session.scalars(select(InstrumentSymbol)).one()
    assert (instrument.canonical_id, instrument.name) == ("CRYPTO:ZZZ-EUR", "Made-up Company")
    assert (symbol.symbol, symbol.exchange_code) == ("ZZZ-EUR", "GER")
    # The second run had nothing to do: it asked nothing and said nothing.
    assert [call for call in provider.calls if call[0] == "describe"] == [
        ("describe", ("ZZZ-EUR",))
    ]
    assert [r.getMessage() for r in caplog.records] == [
        "Instrument identities: 1 resolved, 0 left for the next start"
    ]


async def test_alerts_are_checked_and_the_repair_waits_while_descriptions_are_not_to_be_had(
    app: FastAPI,
    enabled: Settings,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _plan_1_instrument(app, "ZZZT.DE")

    async def no_descriptions(symbol: str) -> SymbolInfo:
        raise ProviderUnavailable(symbol)

    clock = SystemClock()
    provider = fake_provider
    monkeypatch.setattr(provider, "describe", no_descriptions)
    provider.set_quote("ZZZT.DE", Decimal("10"), "EUR")
    scheduler = start_scheduler(app.state, enabled, app.state.data, clock)
    try:
        with caplog.at_level(logging.INFO, logger="stocker.scheduler.runner"):
            await scheduler.get_job(REPAIR_JOB_ID).func()
        await scheduler.get_job(ALERT_JOB_ID).func()
    finally:
        await stop_scheduler(app.state)

    with app.state.session_factory() as session:
        instrument = session.scalars(select(Instrument)).one()
        assert (instrument.canonical_id, instrument.ticker) == (None, "ZZZT.DE")
        assert session.scalars(select(Alert.status)).all() == ["fired"]
    assert [r.getMessage() for r in caplog.records if "identities" in r.getMessage()] == [
        "Instrument identities: 0 resolved, 1 left for the next start"
    ]


async def test_repair_job_asks_the_provider_only_about_its_own_symbols(
    app: FastAPI, enabled: Settings, fake_provider: FakeProvider
) -> None:
    _plan_1_instrument(app, "ZZZT.DE")
    with app.state.session_factory.begin() as session:
        session.scalars(select(InstrumentSymbol)).one().provider = "another"
    clock = SystemClock()
    provider = fake_provider
    provider.set_info("ZZZT.DE", _described("ZZZT.DE"))
    scheduler = start_scheduler(app.state, enabled, app.state.data, clock)
    try:
        await scheduler.get_job(REPAIR_JOB_ID).func()
    finally:
        await stop_scheduler(app.state)

    assert provider.calls == []
    with app.state.session_factory() as session:
        assert session.scalars(select(Instrument.canonical_id)).all() == [None]


async def test_scheduled_check_survives_a_fault_in_a_provider(
    app: FastAPI,
    enabled: Settings,
    fake_provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _plan_1_instrument(app, "ZZZT.DE")
    fake_provider.set_quote("ZZZT.DE", Decimal("10"), "EUR")
    real_get_quotes = fake_provider.get_quotes

    async def broken(requests: object) -> object:
        raise TypeError("a fault in the provider's own code")

    clock = SystemClock()
    scheduler = start_scheduler(app.state, enabled, app.state.data, clock)
    try:
        check = scheduler.get_job(ALERT_JOB_ID).func
        with caplog.at_level(logging.INFO):
            monkeypatch.setattr(fake_provider, "get_quotes", broken)
            await check()  # raises nothing
            monkeypatch.setattr(fake_provider, "get_quotes", real_get_quotes)
            await check()
    finally:
        await stop_scheduler(app.state)

    summaries = [r.getMessage() for r in caplog.records if r.name == "stocker.scheduler.runner"]
    assert summaries == [
        "Alert check: 0 checked, 0 fired, 0 armed again, 1 could not be checked, "
        "0 with their exchange closed, 0 with no cost to follow",
        "Alert check: 1 checked, 1 fired, 0 armed again, 0 could not be checked, "
        "0 with their exchange closed, 0 with no cost to follow",
    ]
    (warning,) = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "TypeError" in warning and "fault" not in warning


async def test_purge_job_deletes_what_may_not_be_kept_and_says_so_only_then(
    app: FastAPI,
    enabled: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    counts = iter([0, 3])

    async def purge_expired() -> int:
        return next(counts)

    monkeypatch.setattr(app.state.data.quotes, "purge_expired", purge_expired)
    scheduler = start_scheduler(app.state, enabled, app.state.data, SystemClock())
    try:
        with caplog.at_level(logging.INFO, logger="stocker.scheduler.runner"):
            await scheduler.get_job(PURGE_JOB_ID).func()
            assert caplog.records == []
            await scheduler.get_job(PURGE_JOB_ID).func()
    finally:
        await stop_scheduler(app.state)
    (line,) = [r.getMessage() for r in caplog.records]
    assert line.startswith("Stored quotes: 3 deleted")


async def test_purge_job_deletes_the_market_values_that_may_not_be_kept_too(
    app: FastAPI,
    enabled: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    counts = iter([0, 2])

    async def purge_expired() -> int:
        return next(counts)

    monkeypatch.setattr(app.state.data.fundamentals, "purge_expired", purge_expired)
    scheduler = start_scheduler(app.state, enabled, app.state.data, SystemClock())
    try:
        with caplog.at_level(logging.INFO, logger="stocker.scheduler.runner"):
            await scheduler.get_job(PURGE_JOB_ID).func()
            assert caplog.records == []
            await scheduler.get_job(PURGE_JOB_ID).func()
    finally:
        await stop_scheduler(app.state)
    (line,) = [r.getMessage() for r in caplog.records]
    assert line.startswith("Stored market values: 2 deleted")


@pytest.mark.parametrize("hours", [24, 6])
async def test_the_daily_job_is_scheduled_with_its_interval_from_settings(
    app: FastAPI, enabled: Settings, hours: int
) -> None:
    assert enabled.daily_sync_hours == 24
    enabled = enabled.model_copy(update={"daily_sync_hours": hours})
    clock = SystemClock()
    before = clock.now()
    scheduler = start_scheduler(app.state, enabled, app.state.data, clock)
    try:
        daily = scheduler.get_job(DAILY_JOB_ID)
        assert daily.trigger.interval == timedelta(hours=hours)
        assert (daily.max_instances, daily.coalesce) == (1, True)
        # Two minutes after the start: the alerts are checked first, and a restart
        # does not open with a burst of requests.
        assert (
            timedelta(minutes=2) <= daily.next_run_time - before <= timedelta(minutes=2, seconds=1)
        )
    finally:
        await stop_scheduler(app.state)


async def test_the_daily_job_syncs_splits_and_dividends_and_then_fills_the_history(
    app: FastAPI,
    enabled: Settings,
    fake_provider: FakeProvider,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime.now(UTC)
    with app.state.session_factory.begin() as session:
        instrument = Instrument(
            kind="share",
            ticker="ZZZT",
            name="Made-up plc",
            quote_currency="EUR",
            quote_unit_scale=1,
            created_at=now,
        )
        session.add(instrument)
        session.flush()
        session.add(InstrumentSymbol(instrument_id=instrument.id, provider="fake", symbol="ZZZT"))
        session.add(
            Alert(
                user_id=1,
                instrument_id=instrument.id,
                direction="falls_to",
                threshold=Decimal("300"),
                original_threshold=Decimal("300"),
                created_at=now - timedelta(days=8),
            )
        )
    fake_provider.set_splits(
        "ZZZT", [Split(ex_date=now.date(), ratio_from=1, ratio_to=3, source="fake")]
    )
    yesterday = datetime.combine(now.date() - timedelta(days=1), datetime.min.time(), UTC)
    price = Decimal("295")
    fake_provider.set_history(
        "ZZZT",
        BarSeries(
            symbol="ZZZT",
            interval="1d",
            currency="EUR",
            bars=(Bar(ts=yesterday, open=price, high=price, low=price, close=price, volume=1),),
            adjusted_through=now.date(),
            source="fake",
        ),
    )
    scheduler = start_scheduler(app.state, enabled, app.state.data, SystemClock())
    try:
        with caplog.at_level(logging.INFO, logger="stocker.scheduler.runner"):
            await scheduler.get_job(DAILY_JOB_ID).func()
    finally:
        await stop_scheduler(app.state)

    with app.state.session_factory() as session:
        assert session.scalars(select(Alert.threshold)).all() == [Decimal("100")]
        assert session.scalars(select(PriceBar.close)).all() == [price]
    # The splits first: a split that is new discards the history the second step fetches.
    asked = [method for method, _args in fake_provider.calls]
    assert asked.index("get_splits") < asked.index("get_history")
    assert [record.getMessage() for record in caplog.records] == [
        "Splits and dividends: 1 asked about, 1 new splits, 0 new dividends, "
        "1 alert targets changed, 0 dividend entries changed, 0 skipped, "
        "0 could not be fetched",
        "Price history: 1 up to date, 0 skipped, 0 could not be fetched",
    ]


async def test_the_daily_job_survives_a_provider_that_is_down(
    app: FastAPI,
    enabled: Settings,
    fake_provider: FakeProvider,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = datetime.now(UTC)
    with app.state.session_factory.begin() as session:
        instrument = Instrument(
            kind="share",
            ticker="ZZZT",
            name="Made-up plc",
            quote_currency="EUR",
            quote_unit_scale=1,
            created_at=now,
        )
        session.add(instrument)
        session.flush()
        session.add(InstrumentSymbol(instrument_id=instrument.id, provider="fake", symbol="ZZZT"))
        session.add(
            Alert(
                user_id=1,
                instrument_id=instrument.id,
                direction="falls_to",
                threshold=Decimal("300"),
                original_threshold=Decimal("300"),
                created_at=now,
            )
        )
    fake_provider.fail_all(ProviderUnavailable("down"))
    scheduler = start_scheduler(app.state, enabled, app.state.data, SystemClock())
    try:
        with caplog.at_level(logging.INFO, logger="stocker.scheduler"):
            await scheduler.get_job(DAILY_JOB_ID).func()
            await scheduler.get_job(DAILY_JOB_ID).func()
    finally:
        await stop_scheduler(app.state)

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and record.name == "stocker.scheduler.jobs"
    ]
    # Each said once, though the job ran twice.
    assert warnings == [
        "Splits and dividends of ZZZT: could not be fetched (ProviderUnavailable)",
        "Price history of ZZZT: not available (ProviderUnavailable)",
    ]


# --- when a start first runs the daily job ---------------------------------------------------

# The app starts at noon. Times are a fake clock's: nothing here waits.
START = datetime(2026, 3, 12, 12, 0, tzinfo=UTC)
A_DAY = timedelta(hours=24)


def ago(**how_long: float) -> datetime:
    return START - timedelta(**how_long)


def test_a_start_with_no_run_on_record_runs_the_daily_job_after_two_minutes() -> None:
    assert first_daily_run(START, DailyRuns(), A_DAY) == START + timedelta(minutes=2)


def test_a_restart_soon_after_a_run_waits_until_the_interval_is_up() -> None:
    runs = DailyRuns(started=ago(hours=3, minutes=5), completed=ago(hours=3))
    assert first_daily_run(START, runs, A_DAY) == START + timedelta(hours=21)
    # However often it is restarted: the wait is counted from the run, not from the start.
    later = START + timedelta(hours=1)
    assert first_daily_run(later, runs, A_DAY) == START + timedelta(hours=21)
    # And by the interval that is set.
    assert first_daily_run(START, runs, timedelta(hours=6)) == START + timedelta(hours=3)


def test_a_restart_after_the_interval_is_up_runs_after_two_minutes() -> None:
    runs = DailyRuns(started=ago(hours=30, minutes=5), completed=ago(hours=30))
    assert first_daily_run(START, runs, A_DAY) == START + timedelta(minutes=2)


def test_a_run_that_did_not_finish_is_retried_no_sooner_than_half_an_hour_after_its_start() -> None:
    # It never finished, and there was none before it.
    crashed = DailyRuns(started=ago(minutes=4), completed=None)
    assert first_daily_run(START, crashed, A_DAY) == START + timedelta(minutes=26)
    # It started after the last run that finished, a day and more before.
    crashed = DailyRuns(started=ago(minutes=4), completed=ago(hours=25))
    assert first_daily_run(START, crashed, A_DAY) == START + timedelta(minutes=26)
    # Half an hour and more since it started: the two minutes of any start.
    crashed = DailyRuns(started=ago(minutes=45), completed=None)
    assert first_daily_run(START, crashed, A_DAY) == START + timedelta(minutes=2)
    # A crash loop: each start finds a start a few minutes old, and none asks before
    # half an hour after the newest of them.
    looping = DailyRuns(started=ago(minutes=1), completed=ago(hours=40))
    assert first_daily_run(START, looping, A_DAY) == START + timedelta(minutes=29)


def test_a_run_cut_short_soon_after_one_that_finished_waits_for_the_interval() -> None:
    # A sync by hand finished an hour ago, and another was cut short just now.
    runs = DailyRuns(started=ago(minutes=4), completed=ago(hours=1))
    assert first_daily_run(START, runs, A_DAY) == START + timedelta(hours=23)


def test_a_run_on_record_in_the_future_is_left_out() -> None:
    # The clock was set back: when those runs were is not known.
    runs = DailyRuns(started=START + timedelta(hours=5), completed=START + timedelta(days=9))
    assert first_daily_run(START, runs, A_DAY) == START + timedelta(minutes=2)


async def test_the_app_starts_the_daily_job_an_interval_after_the_run_on_record(
    enabled: Settings,
) -> None:
    app = create_app(enabled)
    async with app.router.lifespan_context(app):
        # Nothing on record at the first start: two minutes.
        soon = app.state.scheduler.get_job(DAILY_JOB_ID).next_run_time - datetime.now(UTC)
        assert timedelta(minutes=1) < soon <= timedelta(minutes=2)
        completed = datetime.now(UTC) - timedelta(hours=3)
        with app.state.session_factory.begin() as session:
            for key in (DAILY_STARTED_KEY, DAILY_COMPLETED_KEY):
                session.add(Setting(user_id=1, key=key, value=completed.isoformat()))

    app = create_app(enabled)
    async with app.router.lifespan_context(app):
        daily = app.state.scheduler.get_job(DAILY_JOB_ID)
        assert daily.next_run_time == completed + timedelta(hours=24)
        assert daily.trigger.interval == timedelta(hours=24)


async def test_the_scheduled_daily_job_puts_its_run_on_record(
    app: FastAPI, enabled: Settings
) -> None:
    before = datetime.now(UTC)
    scheduler = start_scheduler(app.state, enabled, app.state.data, SystemClock())
    try:
        await scheduler.get_job(DAILY_JOB_ID).func()
    finally:
        await stop_scheduler(app.state)

    runs = daily_runs(app.state.session_factory)
    assert runs.started is not None and runs.completed is not None
    assert before <= runs.started <= runs.completed <= datetime.now(UTC)
