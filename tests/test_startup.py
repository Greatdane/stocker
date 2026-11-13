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
