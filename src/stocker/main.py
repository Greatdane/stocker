"""The FastAPI application factory."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from stocker.clock import SystemClock
from stocker.config import Settings
from stocker.db.session import ensure_local_user, make_engine, make_session_factory, run_migrations
from stocker.providers.market import make_provider
from stocker.scheduler.runner import AlreadyRunning, start_scheduler, stop_scheduler
from stocker.web.security import HostOriginMiddleware

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(settings)
        try:
            run_migrations(engine)
            session_factory = make_session_factory(engine)
            with session_factory.begin() as session:
                ensure_local_user(session)
            app.state.engine = engine
            app.state.session_factory = session_factory
            app.state.scheduler = None
            if settings.scheduler_enabled:
                clock = SystemClock()
                try:
                    start_scheduler(app.state, settings, make_provider(settings, clock), clock)
                except AlreadyRunning:
                    logger.error(
                        "Another Stocker is already checking alerts for this data directory. "
                        "This one serves pages but checks no alerts."
                    )
            try:
                yield
            finally:
                await stop_scheduler(app.state)
        finally:
            engine.dispose()

    app = FastAPI(title="Stocker", lifespan=lifespan)
    app.state.settings = settings
    app.add_middleware(HostOriginMiddleware, allowed_hosts=settings.allowed_hosts)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
