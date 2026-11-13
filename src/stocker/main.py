"""The FastAPI application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from stocker.config import Settings
from stocker.db.session import ensure_local_user, make_engine, make_session_factory, run_migrations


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
            yield
        finally:
            engine.dispose()

    app = FastAPI(title="Stocker", lifespan=lifespan)
    app.state.settings = settings

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
