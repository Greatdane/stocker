from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.db.session import make_engine, make_session_factory, run_migrations
from stocker.main import create_app
from stocker.providers.fake import FakeProvider


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data", provider="fake", scheduler_enabled=False)


@pytest.fixture
def engine(settings: Settings) -> Iterator[Engine]:
    """An engine on the temporary data directory. The database starts empty."""
    engine = make_engine(settings)
    yield engine
    engine.dispose()


@pytest.fixture
def session_factory(engine: Engine) -> sessionmaker[Session]:
    run_migrations(engine)
    return make_session_factory(engine)


@pytest.fixture
def session(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    with session_factory() as session:
        yield session


@pytest.fixture
async def app(settings: Settings) -> AsyncIterator[FastAPI]:
    """The application, started: migrations have run and ``app.state`` is populated."""
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        yield app


@pytest.fixture
def fake_provider(app: FastAPI) -> FakeProvider:
    """The provider the running application uses, for a test to load with symbols and prices."""
    provider = app.state.provider
    assert isinstance(provider, FakeProvider)
    return provider


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as c:
        yield c
