import logging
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
