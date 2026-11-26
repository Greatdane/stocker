"""Running the alert check and the daily job on a timer, in at most one process per data
directory."""

import asyncio
import fcntl
import logging
from datetime import UTC, datetime, timedelta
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
from stocker.scheduler.jobs import DailyRuns, FailureLog, check_and_deliver, run_daily_once
from stocker.services.instruments import repair_identities
from stocker.services.outbox import deliver_due_once

logger = logging.getLogger(__name__)

LOCK_FILE = "scheduler.lock"
ALERT_JOB_ID = "check_alerts"
# How long after start the first check runs.
FIRST_RUN_DELAY = timedelta(seconds=5)
DELIVERY_JOB_ID = "deliver_notifications"
# How often what is waiting to be sent is sent, whether or not an alert check ran. A
# minute: the first new try at a notification that failed is due a minute after it,
# and one try takes no longer than ``Settings.notify_timeout_seconds``, which is less.
DELIVERY_INTERVAL = timedelta(seconds=60)
REPAIR_JOB_ID = "repair_identities"
# How long after start the instruments stored without an identity are given one.
REPAIR_DELAY = timedelta(seconds=30)
PURGE_JOB_ID = "purge_quotes"
# How often the stored quotes that may be kept for a day at most are looked through.
PURGE_INTERVAL = timedelta(hours=1)
DAILY_JOB_ID = "daily_data"
# How long after start the splits, dividends and price history are first brought up to
# date: after the first alert checks, so a start does not open with a burst of requests.
DAILY_FIRST_RUN_DELAY = timedelta(minutes=2)
# A daily run that started and never ran to its end is not tried again sooner than this
# after its start: an app that stops in the middle of each run does not ask without end.
DAILY_RETRY_DELAY = timedelta(minutes=30)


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


def first_daily_run(now: datetime, runs: DailyRuns, interval: timedelta) -> datetime:
    """When an app that starts at ``now`` first runs the daily job.

    ``DAILY_FIRST_RUN_DELAY`` after the start when no run is on record. Otherwise no
    sooner than that, and no sooner than one ``interval`` after the last run that ran
    to its end, by the scheduler or by hand: an app restarted often does not sync
    often. And when a run started within the last ``interval`` and did not run to its
    end, no sooner than ``DAILY_RETRY_DELAY`` after it started.

    A time on record that is later than ``now`` means the clock was set back: when
    that run was is unknown, and it is left out.
    """
    first = now + DAILY_FIRST_RUN_DELAY
    completed = runs.completed if runs.completed is not None and runs.completed <= now else None
    started = runs.started if runs.started is not None and runs.started <= now else None
    if completed is not None:
        first = max(first, completed + interval)
    unfinished = completed is None or (started is not None and completed < started)
    if started is not None and unfinished and now - started < interval:
        first = max(first, started + DAILY_RETRY_DELAY)
    return first


def start_scheduler(
    app_state: State,
    settings: Settings,
    data: DataLayer,
    clock: Clock,
    *,
    daily_runs: DailyRuns | None = None,
) -> AsyncIOScheduler:
    """Take the scheduler lock and start checking alerts on a timer.

    Each check also sends what is waiting to be sent. So does a job of its own, every
    ``DELIVERY_INTERVAL``: a notification that failed is tried again on time however
    long the check takes or however seldom it runs, and a notice no check wrote, a
    split's after the daily job, does not wait for one.

    Also gives the instruments stored without an identity theirs, once, shortly
    after the start: in the background, so a provider that cannot be reached
    delays nothing, and the next start tries again. And, every hour, deletes the
    stored quotes whose provider allows them to be kept for a day at most. And, every
    ``Settings.daily_sync_hours``, fetches the splits and dividends of everything that
    is held, watched, pinned or has an alert, and then brings its daily prices up to date.
    ``daily_runs`` is what is stored of that job's last runs (``jobs.daily_runs``, read
    by the caller, off the event loop): it decides when the first one is, see
    ``first_daily_run``. Without it the first is ``DAILY_FIRST_RUN_DELAY`` after the start.

    Must be called with the event loop running. Raises ``AlreadyRunning``,
    starting nothing, if another instance holds the lock. The scheduler and
    its lock are kept on ``app_state`` for ``stop_scheduler``.
    """
    lock = SchedulerLock(settings.data_dir)
    lock.acquire()

    # Lives as long as the scheduled job, so a failure that lasts is logged once, not every run.
    failure_log = FailureLog()

    async def check_alerts() -> None:
        result = await check_and_deliver(data, settings, clock, failure_log=failure_log)
        logger.info(
            "Alert check: %d checked, %d fired, %d armed again, %d could not be checked, "
            "%d with their exchange closed, %d with no cost to follow",
            result.checked,
            result.fired,
            result.armed,
            result.failures,
            result.closed,
            result.waiting,
        )

    async def deliver() -> None:
        # Never raises: what cannot be read or sent is logged there, and waits.
        sent = await deliver_due_once(
            data.session_factory, settings, clock, resolve=data.notifier_for
        )
        if sent.delivered or sent.failed or sent.given_up:
            logger.info(
                "Notifications: %d sent, %d to be tried again, %d given up",
                sent.delivered,
                sent.failed,
                sent.given_up,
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
        deleted = await data.fundamentals.purge_expired()
        if deleted:
            logger.info(
                "Stored market values: %d deleted, kept as long as their source allows", deleted
            )

    # Each step of the daily job has a log of its own: a run of one forgets what it did
    # not look at, and neither looks at what the alert check or the other step does.
    actions_log = FailureLog()
    history_log = FailureLog()

    async def daily() -> None:
        actions, filled = await run_daily_once(
            app_state.session_factory,
            data.splits,
            data.dividends,
            data.history,
            clock,
            actions_log=actions_log,
            history_log=history_log,
            follow=data.follow_targets,
        )
        logger.info(
            "Splits and dividends: %d asked about, %d new splits, %d new dividends, "
            "%d alert targets changed, %d dividend entries changed, %d skipped, "
            "%d could not be fetched",
            actions.instruments,
            actions.new_splits,
            actions.new_dividends,
            actions.alerts_rescaled,
            actions.entries_changed,
            actions.skipped,
            actions.failures,
        )
        logger.info(
            "Price history: %d up to date, %d skipped, %d could not be fetched",
            filled.instruments,
            filled.skipped,
            filled.failures,
        )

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
            deliver,
            IntervalTrigger(seconds=DELIVERY_INTERVAL.total_seconds(), timezone=UTC),
            id=DELIVERY_JOB_ID,
            # One at a time: a run that is still sending is not joined by another.
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            repair,
            DateTrigger(run_date=clock.now() + REPAIR_DELAY, timezone=UTC),
            id=REPAIR_JOB_ID,
            # It runs once: late is better than not at all.
            misfire_grace_time=None,
        )
        scheduler.add_job(
            daily,
            IntervalTrigger(hours=settings.daily_sync_hours, timezone=UTC),
            id=DAILY_JOB_ID,
            max_instances=1,
            coalesce=True,
            next_run_time=first_daily_run(
                clock.now(), daily_runs or DailyRuns(), timedelta(hours=settings.daily_sync_hours)
            ),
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
