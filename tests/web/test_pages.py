import sqlite3

import pytest
from fastapi import FastAPI, Request
from sqlalchemy.orm import Session, sessionmaker

from stocker.services import user_settings
from stocker.web.pages import data_of, locale_of, writing


def request_to(app: FastAPI) -> Request:
    return Request({"type": "http", "app": app, "method": "POST", "path": "/", "headers": []})


def test_writing_commits_on_leaving_and_not_on_an_error(
    app: FastAPI, db: sessionmaker[Session]
) -> None:
    request = request_to(app)
    with writing(request) as session:
        user_settings.set_theme(session, "dark")
    with db() as session:
        assert user_settings.theme(session) == "dark"

    with pytest.raises(RuntimeError, match="half way"), writing(request) as session:
        user_settings.set_theme(session, "system")
        raise RuntimeError("half way")
    with db() as session:
        assert user_settings.theme(session) == "dark"


def test_writing_holds_the_write_lock_before_anything_is_read(app: FastAPI) -> None:
    path = app.state.engine.url.database
    with writing(request_to(app)):
        other = sqlite3.connect(path, timeout=0, isolation_level=None)
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
        finally:
            other.close()
    # And lets go of it on leaving.
    other = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.execute("ROLLBACK")
    finally:
        other.close()


def test_writing_says_where_it_may_be_used() -> None:
    doc = writing.__doc__ or ""
    assert "asyncio.to_thread" in doc
    assert "async def" in doc


def test_a_route_reads_the_locale_and_the_data_layer_off_the_request(app: FastAPI) -> None:
    request = request_to(app)
    assert locale_of(request) == app.state.settings.locale
    assert data_of(request) is app.state.data
