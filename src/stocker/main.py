"""The FastAPI application factory."""

import asyncio
import logging
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import SystemClock
from stocker.config import Settings
from stocker.datalayer import DataLayer, build_data_layer
from stocker.db.session import ensure_local_user, make_engine, make_session_factory, run_migrations
from stocker.i18n import make_jinja_env
from stocker.scheduler.jobs import daily_runs
from stocker.scheduler.runner import AlreadyRunning, start_scheduler, stop_scheduler
from stocker.services import access, backup
from stocker.services.instruments import exchanges_of, followed_instrument_ids
from stocker.web import (
    routes_access,
    routes_alerts,
    routes_api,
    routes_chrome,
    routes_dashboard,
    routes_data,
    routes_holdings,
    routes_import,
    routes_notifications,
    routes_search,
    routes_settings,
    routes_setup,
    routes_sources,
    routes_stock,
    routes_trades,
    routes_watchlists,
)
from stocker.web.access import AccessMiddleware, Tries
from stocker.web.pages import STATIC_DIR
from stocker.web.results import Results
from stocker.web.security import HostOriginMiddleware, refused_unread

logger = logging.getLogger(__name__)

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


@contextmanager
def stocker_logging() -> Iterator[None]:
    """Write what ``stocker.*`` logs at INFO and above to stderr, with the time, while inside.

    Only the ``stocker`` logger is touched. Its records still travel on to the
    root logger, so whatever else listens there keeps hearing them.
    """
    log = logging.getLogger("stocker")
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    level_before = log.level
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        yield
    finally:
        log.removeHandler(handler)
        log.setLevel(level_before)


async def _purge_quotes(data: DataLayer) -> None:
    """Delete the stored quotes and market values that may not be kept any longer.
    Never stops the start."""
    for what, purge in (
        ("quotes", data.quotes.purge_expired),
        ("market values", data.fundamentals.purge_expired),
    ):
        try:
            deleted = await purge()
        except Exception as error:
            # Only the class: a database error's text repeats the statement it could not run.
            logger.warning("Stored %s could not be looked through (%s)", what, type(error).__name__)
            continue
        if deleted:
            logger.info("Stored %s: %d deleted, kept as long as their source allows", what, deleted)


def _read_calendars(data: DataLayer, stop: threading.Event) -> None:
    """Ask for the state of every followed exchange, so that its calendar has been read.

    For a worker thread: it reads the database, and reading a calendar takes seconds.
    ``stop`` is looked at before each exchange: once it is set, the exchange being read
    is finished and the rest are skipped, since nobody is left to read them.
    """
    if stop.is_set():
        return
    with data.session_factory() as session:
        mics = exchanges_of(session, followed_instrument_ids(session))
    for mic in sorted(mics):
        if stop.is_set():
            return
        data.calendars.status(mic)


async def _warm_calendars(data: DataLayer, stop: threading.Event) -> None:
    """Read the calendars of what is followed ahead of the first page that shows them.

    Runs beside the application: nothing waits for it but the shutdown, which sets
    ``stop`` first and so waits for one calendar at most. A page that comes first reads
    what it needs itself. Never stops anything.
    """
    try:
        await asyncio.to_thread(_read_calendars, data, stop)
    except Exception as error:
        # Only the class, as for the stored quotes.
        logger.warning(
            "The opening hours could not be read ahead of the first page (%s)",
            type(error).__name__,
        )


def _settle_password(
    session_factory: sessionmaker[Session], settings: Settings, now: datetime
) -> bool:
    """Bring the stored password into line with the environment's. True when there is one.

    For a worker thread: it writes, holding the write lock from the start, and hashing
    a password takes a moment. Raises ``AccessError`` for a password or a hash that is
    refused, having changed nothing.
    """
    with session_factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        password_set = access.settle_password(session, settings, now)
        session.commit()
    return password_set


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        with stocker_logging():
            engine = make_engine(settings)
            try:
                run_migrations(engine)
                session_factory = make_session_factory(engine)
                with session_factory.begin() as session:
                    ensure_local_user(session)
                app.state.engine = engine
                app.state.session_factory = session_factory
                app.state.scheduler = None
                # A backup that was being made or sent when stocker last stopped: what
                # is left of it may hold secrets, and nobody is waiting for it.
                await asyncio.to_thread(backup.clear_scratch, settings.data_dir)
                # One clock and one data layer, shared by the pages and the alert check.
                clock = SystemClock()
                # A file of trades that was sent and never brought in, a day ago or more.
                await asyncio.to_thread(routes_import.clear_stale, settings.data_dir, clock.now())
                app.state.clock = clock
                # Whether there is a password, which the gate waits to be told: until
                # this line it lets nobody in. A password that is refused stops the start.
                password_set = await asyncio.to_thread(
                    _settle_password, session_factory, settings, clock.now()
                )
                app.state.password_set = password_set
                app.state.jinja.globals["password_set"] = password_set
                data = build_data_layer(settings, clock, session_factory)
                try:
                    app.state.data = data
                    app.state.exchanges = data.exchanges
                    # The fake provider when that is what runs, for a test or a
                    # demonstration to load with prices; otherwise the router.
                    app.state.provider = data.router if data.fake is None else data.fake
                    # Whether or not this instance runs the scheduler: the pages store
                    # quotes too, and some may be kept for a day at most.
                    await _purge_quotes(data)
                    if settings.scheduler_enabled:
                        # When the daily job last ran, so that a restart soon after
                        # does not ask for everything again.
                        last_runs = await asyncio.to_thread(daily_runs, session_factory)
                        try:
                            start_scheduler(app.state, settings, data, clock, daily_runs=last_runs)
                        except AlreadyRunning:
                            logger.error(
                                "Another Stocker is already checking alerts for this data "
                                "directory. This one serves pages but checks no alerts."
                            )
                    # The first reading of a calendar takes seconds: it is done now, on a
                    # worker thread, and no request waits for it.
                    stop_warming = threading.Event()
                    warming = asyncio.create_task(_warm_calendars(data, stop_warming))
                    try:
                        yield
                    finally:
                        # Told first, so the calendar being read is the last one read.
                        stop_warming.set()
                        await stop_scheduler(app.state)
                        # Let the thread finish before what it reads from is closed.
                        await warming
                finally:
                    await data.aclose()
            finally:
                engine.dispose()

    # No generated API pages: FastAPI's load their scripts from a public CDN into this origin.
    app = FastAPI(
        title="Stocker", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.settings = settings
    app.state.jinja = make_jinja_env(settings)
    # The wrong passwords lately typed, by address. Kept while this process runs.
    app.state.tries = Tries()
    # What the last imports did, for the pages that say so. Kept while this process runs.
    app.state.results = Results()
    # Held while a CSV file is brought in, so that the same form sent twice is answered
    # the second time once the first is done: with what it brought in.
    app.state.bringing_in = asyncio.Lock()
    # A request FastAPI cannot read is answered without what it sent: its own answer
    # would repeat a body or a file's name, and either may be a secret.
    app.add_exception_handler(RequestValidationError, refused_unread)
    # Starlette puts each middleware it is given outside those before it, so the last
    # added runs first: the host and origin checks, then the gate. A request the gate
    # refuses has passed both, and leaves with the security headers.
    app.add_middleware(AccessMiddleware, state=app.state)
    app.add_middleware(HostOriginMiddleware, allowed_hosts=settings.allowed_hosts)
    # Before any router: everything under /static/ is this mount's to answer, which is
    # why the gate can leave the whole prefix open.
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(routes_access.router)
    app.include_router(routes_alerts.router)
    app.include_router(routes_notifications.router)
    app.include_router(routes_api.router)
    app.include_router(routes_chrome.router)
    app.include_router(routes_dashboard.router)
    app.include_router(routes_data.router)
    app.include_router(routes_holdings.router)
    app.include_router(routes_import.router)
    app.include_router(routes_search.router)
    app.include_router(routes_settings.router)
    app.include_router(routes_setup.router)
    app.include_router(routes_sources.router)
    app.include_router(routes_stock.router)
    app.include_router(routes_trades.router)
    app.include_router(routes_watchlists.router)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
