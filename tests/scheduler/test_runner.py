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
from stocker.db.models import Alert, Instrument, InstrumentSymbol, NotificationLog
from stocker.main import create_app
from stocker.providers.fake import FakeProvider
from stocker.scheduler.runner import (
    ALERT_JOB_ID,
    AlreadyRunning,
    SchedulerLock,
    start_scheduler,
    stop_scheduler,
)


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
    scheduler = start_scheduler(app.state, enabled, FakeProvider(clock), clock)
    try:
        assert scheduler.running
        assert app.state.scheduler is scheduler
        assert not lock_is_free(enabled.data_dir)
        (job,) = scheduler.get_jobs()
        assert job.id == ALERT_JOB_ID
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
        start_scheduler(app.state, enabled, FakeProvider(clock), clock)
    assert app.state.scheduler is None
    holder.release()


async def test_scheduled_job_checks_alerts_against_the_app_database(
    app: FastAPI, enabled: Settings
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
    provider = FakeProvider(clock)
    provider.set_quote("GOOD", Decimal("10"), "EUR")
    scheduler = start_scheduler(app.state, enabled, provider, clock)
    try:
        await scheduler.get_job(ALERT_JOB_ID).func()
    finally:
        await stop_scheduler(app.state)

    with app.state.session_factory() as session:
        assert session.scalars(select(Alert.status)).all() == ["fired"]
        assert session.scalars(select(NotificationLog.channel)).all() == ["in_app"]


async def test_app_runs_the_scheduler_while_it_is_up_and_releases_the_lock_after(
    enabled: Settings,
) -> None:
    app = create_app(enabled)
    async with app.router.lifespan_context(app):
        scheduler = app.state.scheduler
        assert scheduler.running
        assert [job.id for job in scheduler.get_jobs()] == [ALERT_JOB_ID]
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
    scheduler = start_scheduler(app.state, enabled, FakeProvider(clock), clock)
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
    assert summaries == ["Alert check: 0 checked, 0 fired, 1 could not be checked"] * 3
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "GONE.L" in warnings[0] and "SymbolNotSupported" in warnings[0]
