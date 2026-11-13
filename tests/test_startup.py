from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import inspect, select

from stocker.config import Settings
from stocker.db.models import User
from stocker.main import create_app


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


def test_creating_the_app_touches_nothing_on_disk(settings: Settings) -> None:
    create_app(settings)
    assert not settings.data_dir.exists()


async def test_pages_and_the_alert_check_share_one_provider(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[tuple[Any, Any]] = []

    def start_scheduler(app_state: Any, _settings: Settings, provider: Any, clock: Any) -> None:
        started.append((provider, clock))

    monkeypatch.setattr("stocker.main.start_scheduler", start_scheduler)
    app = create_app(settings.model_copy(update={"scheduler_enabled": True}))
    async with app.router.lifespan_context(app):
        assert started == [(app.state.provider, app.state.clock)]
        assert started[0][0] is app.state.provider
