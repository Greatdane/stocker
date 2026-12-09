"""What every page route needs: rendering a template, telling HTMX from a plain request,
and one way to write to the database."""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BeforeValidator
from sqlalchemy import text
from sqlalchemy.orm import Session

from stocker.datalayer import DataLayer

STATIC_DIR = Path(__file__).parent / "static"

# The number of a row as an address holds it: the digits 0 to 9, and no more of them
# than the database has numbers for.
_PATH_NUMBER = re.compile(r"[0-9]{1,18}")


def _plain_digits(written: object) -> object:
    """``written`` if it is a number in plain digits. Raises ``ValueError`` otherwise,
    which answers the request with a 422, as for what is no number at all."""
    if isinstance(written, str) and _PATH_NUMBER.fullmatch(written) is None:
        raise ValueError("not a number in plain digits")
    return written


# The type of a number in the path of a route. An ``int`` alone is read as Python reads
# one: with an underline between digits (1_0 for 10), a sign, and spaces round it.
PathNumber = Annotated[int, BeforeValidator(_plain_digits)]
# The type of a number after the question mark of an address: the same rule, so that
# ?portfolio=1_0 is no more portfolio 10 than /holdings/1_0 is.
QueryNumber = PathNumber


def is_htmx(request: Request) -> bool:
    """Whether HTMX sent the request, and so wants a part of a page, not a whole one."""
    return request.headers.get("HX-Request") == "true"


def render(request: Request, template: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    html = request.app.state.jinja.get_template(template).render(**context)
    return HTMLResponse(html, status_code=status_code)


def see_other(path: str) -> RedirectResponse:
    """Send the browser to ``path`` with a GET, after a form was handled."""
    return RedirectResponse(path, status_code=303)


def stock_url(instrument_id: int) -> str:
    """Where a stored instrument's own page is."""
    return f"/stocks/{instrument_id}"


def watchlist_url(watchlist_id: int) -> str:
    """Where the page of one watchlist is, in the list's own order."""
    return f"/watchlists?list={watchlist_id}"


def items_url(watchlist_id: int) -> str:
    """Where a stock is sent to be put on a watchlist."""
    return f"/watchlists/{watchlist_id}/items"


def locale_of(request: Request) -> str:
    """The locale every figure, date and time on the pages is written in."""
    locale: str = request.app.state.settings.locale
    return locale


def data_of(request: Request) -> DataLayer:
    """The application's one data layer: its services and its providers."""
    data: DataLayer = request.app.state.data
    return data


@contextmanager
def writing(request: Request) -> Iterator[Session]:
    """A session that already holds the database's write lock, for a create, edit or delete.

    The transaction opens with ``BEGIN IMMEDIATE``, so what is read inside cannot have
    been changed by another writer before it is written back. It is committed on
    leaving, before any response is rendered, and rolled back when an exception leaves.

    Taking the lock waits while another writer holds it, and SQLite runs on the calling
    thread. So use this only where blocking is allowed: in a plain ``def`` route, which
    FastAPI runs in its thread pool, or inside a plain function passed to
    ``asyncio.to_thread``. Never call it directly in an ``async def`` route: the wait
    would hold up every other request. A route that must also await a service awaits
    first, then does all of its writing in one ``asyncio.to_thread`` call.
    """
    with request.app.state.session_factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise
