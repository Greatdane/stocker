"""Running the alert check on a timer, in at most one process per data directory."""

import asyncio
import fcntl
import logging
from datetime import UTC, timedelta
from pathlib import Path
from typing import IO

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from starlette.datastructures import State

from stocker.clock import Clock
from stocker.config import Settings
from stocker.data_dir import create_private_file, ensure_data_dir
from stocker.datalayer import DataLayer
from stocker.domain.types import SymbolInfo
from stocker.scheduler.jobs import FailureLog, check_alerts_once
from stocker.services.instruments import repair_identities

logger = logging.getLogger(__name__)

LOCK_FILE = "scheduler.lock"
ALERT_JOB_ID = "check_alerts"
# How long after start the first check runs.
FIRST_RUN_DELAY = timedelta(seconds=5)
REPAIR_JOB_ID = "repair_identities"
# How long after start the instruments stored without an identity are given one.
REPAIR_DELAY = timedelta(seconds=30)
PURGE_JOB_ID = "purge_quotes"
# How often the stored quotes that may be kept for a day at most are looked through.
PURGE_INTERVAL = timedelta(hours=1)


class AlreadyRunning(Exception):
    """Another scheduler holds the lock on this data directory."""


class SchedulerLock:
    """An exclusive lock on ``data_dir/scheduler.lock``, held until released or the process ends."""

    def __init__(self, data_dir: Path) -> None:
        self._path = data_dir / LOCK_FILE
        self._file: IO[str] | None = None

    def acquire(self) -> None:
        """Take the lock, or raise ``AlreadyRunning`` if anyone, in any process, holds it."""
        ensure_data_dir(self._path.parent)
        create_private_file(self._path)
        file = self._path.open("a")
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            file.close()
            raise AlreadyRunning("the scheduler lock is already held") from None
        self._file = file

    def release(self) -> None:
        """Give the lock up. Does nothing if this object does not hold it."""
        if self._file is None:
            return
        fcntl.flock(self._file, fcntl.LOCK_UN)
        self._file.close()
        self._file = None


def start_scheduler(
    app_state: State, settings: Settings, data: DataLayer, clock: Clock
) -> AsyncIOScheduler:
    """Take the scheduler lock and start checking alerts on a timer.

    Also gives the instruments stored without an identity theirs, once, shortly
    after the start: in the background, so a provider that cannot be reached
    delays nothing, and the next start tries again. And, every hour, deletes the
    stored quotes whose provider allows them to be kept for a day at most.

    Must be called with the event loop running. Raises ``AlreadyRunning``,
    starting nothing, if another instance holds the lock. The scheduler and
    its lock are kept on ``app_state`` for ``stop_scheduler``.
    """
    lock = SchedulerLock(settings.data_dir)
    lock.acquire()

    # Lives as long as the scheduled job, so a failure that lasts is logged once, not every run.
    failure_log = FailureLog()

    async def check_alerts() -> None:
        result = await check_alerts_once(
            app_state.session_factory,
            data.quotes,
            settings,
            clock,
            failure_log=failure_log,
            guard=data.split_guard,
        )
        logger.info(
            "Alert check: %d checked, %d fired, %d could not be checked",
            result.checked,
            result.fired,
            result.failures,
        )

    async def describe(provider_id: str, symbol: str) -> SymbolInfo:
        # Only the provider the symbol is stored under is asked: the symbol is its own.
        return await data.router.describe(symbol, provider_id)

    async def repair() -> None:
        result = await repair_identities(app_state.session_factory, describe, data.exchanges)
        if result.repaired or result.failed:
            logger.info(
                "Instrument identities: %d resolved, %d left for the next start",
                result.repaired,
                result.failed,
            )

    async def purge() -> None:
        deleted = await data.quotes.purge_expired()
        if deleted:
            logger.info("Stored quotes: %d deleted, kept as long as their source allows", deleted)

    try:
        scheduler = AsyncIOScheduler(timezone=UTC)
        scheduler.add_job(
            check_alerts,
            IntervalTrigger(seconds=settings.alert_interval_seconds, timezone=UTC),
            id=ALERT_JOB_ID,
            max_instances=1,
            coalesce=True,
            next_run_time=clock.now() + FIRST_RUN_DELAY,
        )
        scheduler.add_job(
            repair,
            DateTrigger(run_date=clock.now() + REPAIR_DELAY, timezone=UTC),
            id=REPAIR_JOB_ID,
            # It runs once: late is better than not at all.
            misfire_grace_time=None,
        )
        scheduler.add_job(
            purge,
            IntervalTrigger(seconds=PURGE_INTERVAL.total_seconds(), timezone=UTC),
            id=PURGE_JOB_ID,
            max_instances=1,
            coalesce=True,
        )
        scheduler.start()
    except BaseException:
        lock.release()
        raise
    app_state.scheduler = scheduler
    app_state.scheduler_lock = lock
    return scheduler


async def stop_scheduler(app_state: State) -> None:
    """Stop the scheduler started by ``start_scheduler`` and release its lock.

    Does nothing if none is running. A check that is in progress is cancelled.
    """
    scheduler = app_state.scheduler
    if scheduler is None:
        return
    scheduler.shutdown(wait=False)
    # AsyncIOScheduler only asks the loop to stop it; give the loop that turn.
    await asyncio.sleep(0)
    app_state.scheduler_lock.release()
    app_state.scheduler = None
    app_state.scheduler_lock = None
