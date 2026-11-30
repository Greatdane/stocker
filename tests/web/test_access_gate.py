"""The gate: who may pass, for every path, once a password is set.

Signing in has no page here: a session is begun with ``access.start_session`` and its
value put into the cookie by hand. The days and times of the session that runs out
are the plan's worked numbers (H4).
"""

import asyncio
import logging
import re
import threading
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy.orm import Session, sessionmaker
from starlette.applications import Starlette
from starlette.datastructures import State
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import Message, Receive, Scope, Send
from test_security import SECURITY_HEADERS, every_route

from stocker.config import Settings
from stocker.db.models import Alert, ApiToken
from stocker.main import create_app
from stocker.services import access
from stocker.web.access import (
    ACCESS_KEY,
    API_PREFIX,
    OPEN_PATHS,
    OPEN_PREFIXES,
    AccessMiddleware,
    _sign_in_address_for,
    how,
)

# What the owner chose, as the environment gives it. Any eight characters would do.
PLAIN = "correct horse"
HTMX = {"HX-Request": "true"}
# Something typed into a form, that no answer of the gate may repeat.
SAMPLE_VALUE = "typed-into-a-form-0123456789"
# A token as one is written, that was never made.
NEVER_MADE = "stk_" + "A" * 43
# H4: a session begun then, for 30 days, is good until a second before this time on 3 April.
BEGUN = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)
LAST_GOOD = datetime(2026, 4, 3, 14, 39, 59, tzinfo=UTC)
RUN_OUT = datetime(2026, 4, 3, 14, 40, tzinfo=UTC)


class At:
    """A clock a test sets."""

    def __init__(self, at: datetime) -> None:
        self.at = at

    def now(self) -> datetime:
        return self.at


def browser(app: FastAPI) -> AsyncClient:
    """A client that behaves like a browser on the same site, and follows nothing."""
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Origin": "http://localhost"},
    )


@pytest.fixture
async def locked_app(settings: Settings) -> AsyncIterator[FastAPI]:
    """The application with a password set, started."""
    app = create_app(settings.model_copy(update={"password": PLAIN}))
    async with app.router.lifespan_context(app):
        yield app


@pytest.fixture
async def locked(locked_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with browser(locked_app) as c:
        yield c


@pytest.fixture
async def visitor(locked_app: FastAPI) -> AsyncIterator[AsyncClient]:
    """A browser at ``http://testserver``, not signed in."""
    async with AsyncClient(
        transport=ASGITransport(app=locked_app),
        base_url="http://testserver",
        headers={"Origin": "http://testserver"},
    ) as c:
        yield c


@pytest.fixture
def db(locked_app: FastAPI) -> sessionmaker[Session]:
    """The locked application's session factory: what ``add_alert`` then writes through."""
    factory: sessionmaker[Session] = locked_app.state.session_factory
    return factory


def sign_in(app: FastAPI, days: int = 30) -> dict[str, str]:
    """Begin a session as signing in will, and return the header a browser then sends."""
    with app.state.session_factory.begin() as session:
        value = access.start_session(session, app.state.clock.now(), days)
    return {"Cookie": f"{access.SESSION_COOKIE}={value}"}


def make_token(app: FastAPI, name: str = "A script") -> tuple[int, str]:
    with app.state.session_factory.begin() as session:
        row, shown = access.create_token(session, name, app.state.clock.now())
    return row.id, shown


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def last_used(app: FastAPI, token_id: int) -> datetime | None:
    with app.state.session_factory() as session:
        return session.get_one(ApiToken, token_id).last_used_at


def tell_how(app: FastAPI) -> None:
    """Two routes that answer with the gate's mark, one a page's and one the API's."""

    async def told(request: Request) -> dict[str, str]:
        return {"how": how(request), "mark": str(request.scope.get(ACCESS_KEY))}

    app.add_api_route("/how", told)
    app.add_api_route("/api/v1/how", told)


# --- no password ----------------------------------------------------------------------------


async def test_with_no_password_every_page_opens_as_before(
    client: AsyncClient, app: FastAPI
) -> None:
    assert app.state.password_set is False
    assert app.state.jinja.globals["password_set"] is False
    tell_how(app)
    for path in ("/", "/holdings", "/alerts", "/api/v1/notifications", "/healthz"):
        r = await client.get(path)
        assert r.status_code == 200, path
    r = await client.post("/notifications/read", headers=HTMX)
    assert r.status_code == 200
    for path in ("/how", "/api/v1/how"):
        assert (await client.get(path)).json() == {"how": "open", "mark": "open"}


async def test_with_no_password_nothing_is_looked_up(
    client: AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("nothing is asked when no password is set")

    monkeypatch.setattr(access, "session_good", never)
    monkeypatch.setattr(access, "find_token", never)
    headers = {"Cookie": f"{access.SESSION_COOKIE}={'v' * 43}", **bearer(NEVER_MADE)}
    assert (await client.get("/api/v1/notifications", headers=headers)).status_code == 200


# --- what is open ---------------------------------------------------------------------------


def test_what_is_open_is_what_was_decided() -> None:
    assert frozenset({"/healthz", "/login", "/chrome/look.css"}) == OPEN_PATHS
    assert OPEN_PREFIXES == ("/static/",)
    assert API_PREFIX == "/api/"
    assert ACCESS_KEY == "stocker.access"


# A file of /static that is in the repository: app.css is built, and a fresh clone has none.
@pytest.mark.parametrize(
    "path", ["/healthz", "/login", "/static/vendor/htmx.min.js", "/chrome/look.css"]
)
async def test_what_is_open_without_signing_in(locked: AsyncClient, path: str) -> None:
    r = await locked.get(path)
    assert r.status_code == 200


async def test_the_sign_in_page_is_told_who_is_signed_in_already(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    """The one open path the gate looks a session up for: the page, which is the
    application's to answer and not the gate's, sends someone signed in on."""
    assert (await locked.get("/login")).status_code == 200
    # Refused by the page, for the password it was not sent: the gate let it through.
    assert (await locked.post("/login")).status_code == 401
    r = await locked.get("/login", headers=sign_in(locked_app))
    assert r.status_code == 303 and r.headers["location"] == "/"
    # A cookie that is no session's is nobody's.
    stale = {"Cookie": f"{access.SESSION_COOKIE}=never-begun"}
    assert (await locked.get("/login", headers=stale)).status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "/static",
        "/staticx/css/app.css",
        "/login/",
        "/login/x",
        "/loginx",
        "/healthz/",
        "/healthz/x",
        "/chrome/look.css/",
        "/chrome/look.cssx",
        "/chrome",
        "/Healthz",
        "/STATIC/css/app.css",
    ],
)
async def test_what_only_looks_open_is_not(locked: AsyncClient, path: str) -> None:
    r = await locked.get(path)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/login?next=")


async def raw_get(
    app: FastAPI, path: str, headers: dict[str, str] | None = None
) -> tuple[int, bytes]:
    """Ask the application for ``path`` exactly as written: no client tidies it first."""
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"localhost"),
            *((k.lower().encode(), v.encode()) for k, v in (headers or {}).items()),
        ],
        "server": ("localhost", 80),
        "client": ("127.0.0.1", 50000),
    }
    await app(scope, receive, send)
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return sent[0]["status"], body


@pytest.mark.parametrize("path", ["/static/../holdings", "/static/css/../../holdings"])
async def test_a_path_that_climbs_out_of_static_is_not_opened(
    locked: AsyncClient, locked_app: FastAPI, path: str
) -> None:
    holdings = await locked.get("/holdings", headers=sign_in(locked_app))
    assert holdings.status_code == 200 and b"<html" in holdings.content
    status, body = await raw_get(locked_app, path)
    assert not 200 <= status < 300
    assert b"<html" not in body
    # Nor for someone signed in: under /static/ only files are served.
    status, body = await raw_get(locked_app, path, sign_in(locked_app))
    assert status == 404 and b"<html" not in body


# --- a page ---------------------------------------------------------------------------------


async def test_a_page_without_a_session_goes_to_sign_in_and_back(locked: AsyncClient) -> None:
    r = await locked.get("/holdings?by=currency")
    assert r.status_code == 303
    assert r.headers["location"] == "/login?next=%2Fholdings%3Fby%3Dcurrency"


async def test_the_first_page_goes_to_sign_in_with_nowhere_to_go_back_to(
    locked: AsyncClient,
) -> None:
    r = await locked.get("/")
    assert r.status_code == 303
    assert r.headers["location"] == "/login"


async def test_a_page_with_a_session_opens(locked: AsyncClient, locked_app: FastAPI) -> None:
    tell_how(locked_app)
    signed_in = sign_in(locked_app)
    for path in ("/", "/holdings?by=currency", "/alerts"):
        assert (await locked.get(path, headers=signed_in)).status_code == 200, path
    assert (await locked.get("/how", headers=signed_in)).json() == {
        "how": "session",
        "mark": "session",
    }


@pytest.mark.parametrize(
    "value",
    ["", "v" * 43, "v" * 42, "v" * 4000, "stocker", '"quoted"', "a=b; c"],
)
async def test_a_cookie_that_is_no_session_opens_nothing(locked: AsyncClient, value: str) -> None:
    r = await locked.get("/holdings", headers={"Cookie": f"{access.SESSION_COOKIE}={value}"})
    assert r.status_code == 303


async def test_an_address_too_long_to_go_back_to_is_not_carried(locked: AsyncClient) -> None:
    r = await locked.get("/holdings?by=" + "c" * 3000)
    assert r.status_code == 303
    assert r.headers["location"] == "/login"


async def test_where_to_go_back_to_is_carried_as_it_was_asked_for(locked: AsyncClient) -> None:
    r = await locked.get("/stocks/1?range=1y&note=a%20b%26c")
    assert r.headers["location"] == "/login?next=%2Fstocks%2F1%3Frange%3D1y%26note%3Da%2520b%2526c"


async def test_an_htmx_request_without_a_session_is_sent_to_sign_in(locked: AsyncClient) -> None:
    """Review Focus 3: a sign-in that ran out while a form was open."""
    r = await locked.post("/notifications/read", headers=HTMX)
    assert r.status_code == 401
    assert r.headers["HX-Redirect"] == "/login"
    assert "location" not in r.headers


async def test_an_htmx_get_without_a_session_is_not_sent_a_page(locked: AsyncClient) -> None:
    """A 303 would be followed, and the sign-in page swapped into the bell."""
    r = await locked.get("/notifications/bell", headers=HTMX)
    assert r.status_code == 401
    assert r.headers["HX-Redirect"] == "/login"
    assert "location" not in r.headers
    assert "<" not in r.text


# --- signed out in the middle of something --------------------------------------------------

# Where the person was, as a browser reports it, that is no page of this site. Review
# Focus 5: none of these is ever where signing in goes.
NOT_A_PAGE_HERE = [
    "http://evil.example/x",
    "//evil.example",
    "/\\evil.example",
    "javascript:alert(1)",
    "",
    None,
    # Ruling 205: the name before the @ is not the host, and a second / starts one.
    "http://testserver@evil.example/x",
    "http://testserver//evil.example",
    "http://someone@testserver/x",
    "http://testserver.evil.example/x",
    "http://evil.example/http://testserver/x",
    "http://testserver:81/x",
    "ftp://testserver/x",
    "data:text/html,x",
    "watchlists?list=2",
    "http://testserver/a\\b",
    "http://testserver/x?to=//evil.example",
    # The first page is where signing in goes anyway.
    "http://testserver/",
    "http://testserver",
    "http://testserver/alerts?" + "a" * 2000,
]


def was_at(header: str, was: str | None) -> dict[str, str]:
    return {} if was is None else {header: was}


async def test_an_htmx_request_without_a_session_is_sent_to_sign_in_and_back(
    visitor: AsyncClient,
) -> None:
    """W-2: the bell asks once a minute, and finds the sign-in has run out on a watchlist."""
    was = {"HX-Current-URL": "http://testserver/watchlists?list=2"}
    for method, path in (("GET", "/notifications/bell"), ("POST", "/notifications/read")):
        r = await visitor.request(method, path, headers={**HTMX, **was})
        assert r.status_code == 401, method
        assert r.headers["HX-Redirect"] == "/login?next=%2Fwatchlists%3Flist%3D2", method
        assert "location" not in r.headers and "<" not in r.text


@pytest.mark.parametrize("was", NOT_A_PAGE_HERE)
async def test_where_the_person_was_is_only_ever_a_path_here(
    visitor: AsyncClient, was: str | None
) -> None:
    r = await visitor.get("/notifications/bell", headers={**HTMX, **was_at("HX-Current-URL", was)})
    assert r.status_code == 401
    assert r.headers["HX-Redirect"] == "/login"
    r = await visitor.post("/import", headers=was_at("Referer", was))
    assert r.status_code == 401
    assert re.findall(r'href="([^"]*)"', r.text.split("<body>", 1)[1]) == ["/login"]


async def test_where_the_person_was_said_twice_is_neither(visitor: AsyncClient) -> None:
    twice = [("HX-Current-URL", "http://testserver/alerts"), ("HX-Current-URL", "//evil.example")]
    r = await visitor.get("/notifications/bell", headers=[("HX-Request", "true"), *twice])
    assert r.headers["HX-Redirect"] == "/login"
    twice = [("Referer", "http://testserver/alerts"), ("Referer", "http://testserver/holdings")]
    r = await visitor.post("/import", headers=twice)
    assert re.findall(r'href="([^"]*)"', r.text.split("<body>", 1)[1]) == ["/login"]


@pytest.mark.parametrize(
    ("address", "host", "sent_to"),
    [
        (
            "http://testserver/watchlists?list=2",
            "testserver",
            "/login?next=%2Fwatchlists%3Flist%3D2",
        ),
        ("/watchlists?list=2", "testserver", "/login?next=%2Fwatchlists%3Flist%3D2"),
        # The host is one whatever its case, and the part after # is no part of the page.
        ("HTTP://TestServer/a?b=1#c", "testserver", "/login?next=%2Fa%3Fb%3D1"),
        ("http://testserver/a", "TESTSERVER", "/login?next=%2Fa"),
        ("/a#c", "testserver", "/login?next=%2Fa"),
        ("https://stocks.home.arpa/alerts", "stocks.home.arpa", "/login?next=%2Falerts"),
        ("http://localhost:8765/alerts", "localhost:8765", "/login?next=%2Falerts"),
        ("http://[::1]:8765/alerts", "[::1]:8765", "/login?next=%2Falerts"),
        ("http://testserver/a%20b?c=d%26e", "testserver", "/login?next=%2Fa%2520b%3Fc%3Dd%2526e"),
        # A colon with no port after it names no port.
        ("http://localhost:/alerts", "localhost", "/login?next=%2Falerts"),
        # Another port is another site.
        ("http://localhost:8765/alerts", "localhost", "/login"),
        ("http://localhost/alerts", "localhost:8765", "/login"),
        ("http://localhost:port/alerts", "localhost:port", "/login"),
        # What cannot be read as an address at all.
        ("http://[::1/alerts", "[::1", "/login"),
        ("http:///alerts", "", "/login"),
        ("/alerts", "", "/login?next=%2Falerts"),
        # What a browser drops from an address before it reads it.
        ("/\t/evil.example", "testserver", "/login"),
        ("http://testserver/\t/evil.example", "testserver", "/login"),
        ("java\tscript:alert(1)", "testserver", "/login"),
        (" /alerts", "testserver", "/login"),
        ("/alerts\r\nSet-Cookie: a=b", "testserver", "/login"),
        ("/" + "a" * 1999, "testserver", "/login?next=%2F" + "a" * 1999),
        ("/" + "a" * 2000, "testserver", "/login"),
    ],
)
def test_where_signing_in_goes_back_to(address: str, host: str, sent_to: str) -> None:
    assert _sign_in_address_for(address, host) == sent_to


async def test_a_plain_post_without_a_session_gets_a_page_with_a_way_to_sign_in(
    visitor: AsyncClient,
) -> None:
    """W-3: "Bring in 4 trades", pressed after the sign-in ran out."""
    r = await visitor.post("/import", headers={"Referer": "http://testserver/import?portfolio=2"})
    assert r.status_code == 401
    assert r.headers["content-type"] == "text/html; charset=utf-8"
    assert "location" not in r.headers and "HX-Redirect" not in r.headers
    for name, value in SECURITY_HEADERS.items():
        assert r.headers.get_list(name) == [value], name
    assert "You are not signed in to Stocker. Sign in, then try again." in r.text
    link = re.search(r'<a class="btn" href="([^"]*)">\s*Sign in\s*</a>', r.text)
    assert link is not None
    assert link[1] == "/login?next=%2Fimport%3Fportfolio%3D2"
    # A page of its own, like the sign-in page: nothing in it asks for more.
    assert "hx-" not in r.text and "<script" not in r.text and "<form" not in r.text
    assert '<link rel="stylesheet" href="/chrome/look.css">' in r.text


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_every_change_without_a_session_gets_that_page(
    visitor: AsyncClient, method: str
) -> None:
    r = await visitor.request(method, "/holdings")
    assert r.status_code == 401
    assert 'href="/login"' in r.text


async def test_that_page_repeats_nothing_that_was_posted(
    visitor: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        r = await visitor.post(
            f"/settings/tokens?name={SAMPLE_VALUE}",
            data={"name": SAMPLE_VALUE, "password": SAMPLE_VALUE},
            headers={"Referer": "http://testserver/settings", "X-Typed": SAMPLE_VALUE},
        )
    assert r.status_code == 401
    assert 'href="/login?next=%2Fsettings"' in r.text
    assert SAMPLE_VALUE not in r.text + repr(sorted(r.headers.items()))
    # The client here writes down the address it asked for; stocker writes nothing of it.
    ours = [one.getMessage() for one in caplog.records if one.name != "httpx"]
    assert SAMPLE_VALUE not in repr(ours)


async def test_the_api_still_answers_in_json(visitor: AsyncClient) -> None:
    was = {"HX-Current-URL": "http://testserver/alerts", "Referer": "http://testserver/alerts"}
    for headers in ({}, was, {**HTMX, **was}):
        for method in ("GET", "POST"):
            r = await visitor.request(method, "/api/v1/notifications", headers=headers)
            assert r.status_code == 401
            assert r.headers["content-type"] == "application/json"
            assert r.headers["WWW-Authenticate"] == "Bearer"
            assert "HX-Redirect" not in r.headers and "location" not in r.headers
            assert r.json() == {
                "detail": "This needs an access token. Send one in the Authorization header, "
                "after the word Bearer."
            }


async def test_a_change_without_a_session_is_refused_and_changes_nothing(
    locked: AsyncClient, locked_app: FastAPI, db: sessionmaker[Session], add_alert: Any
) -> None:
    alert_id = add_alert()
    r = await locked.delete(f"/alerts/{alert_id}")
    assert r.status_code == 401
    assert "HX-Redirect" not in r.headers and "location" not in r.headers
    with db() as session:
        assert session.get(Alert, alert_id) is not None
    # And with a session it is the route that answers.
    r = await locked.delete(f"/alerts/{alert_id}", headers=sign_in(locked_app))
    assert r.status_code == 200
    with db() as session:
        assert session.get(Alert, alert_id) is None


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
async def test_only_a_get_is_sent_to_sign_in(locked: AsyncClient, method: str) -> None:
    r = await locked.request(method, "/holdings")
    assert r.status_code == 401
    assert "location" not in r.headers


async def test_the_origin_check_still_comes_first(locked: AsyncClient, locked_app: FastAPI) -> None:
    elsewhere = {"Origin": "http://evil.example"}
    r = await locked.post("/notifications/read", headers={**sign_in(locked_app), **elsewhere})
    assert r.status_code == 403
    assert "another website" in r.text
    # Refused for where it came from, before anyone is asked who they are.
    r = await locked.post("/notifications/read", headers=elsewhere)
    assert r.status_code == 403
    r = await locked.get("/holdings", headers={"Host": "example.com"})
    assert r.status_code == 400


# --- the API --------------------------------------------------------------------------------


async def test_the_api_without_a_token_is_401_json(locked: AsyncClient) -> None:
    r = await locked.get("/api/v1/notifications")
    assert r.status_code == 401
    assert r.headers["WWW-Authenticate"] == "Bearer"
    assert r.headers["content-type"] == "application/json"
    assert "detail" in r.json()
    # HTMX or not, a change or not: the API answers as an API.
    r = await locked.post("/api/v1/notifications", headers=HTMX)
    assert r.status_code == 401 and "detail" in r.json() and "HX-Redirect" not in r.headers
    r = await locked.get("/api/v1/nothing-here")
    assert r.status_code == 401


async def test_the_api_opens_to_a_token_and_to_a_session(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    tell_how(locked_app)
    _, token = make_token(locked_app)
    r = await locked.get("/api/v1/notifications", headers=bearer(token))
    assert r.status_code == 200 and r.json() == []
    assert (await locked.get("/api/v1/how", headers=bearer(token))).json()["how"] == "token"
    signed_in = sign_in(locked_app)
    assert (await locked.get("/api/v1/notifications", headers=signed_in)).status_code == 200
    assert (await locked.get("/api/v1/how", headers=signed_in)).json()["how"] == "session"
    # The scheme's name is in any case.
    lower = {"Authorization": f"bearer {token}"}
    assert (await locked.get("/api/v1/notifications", headers=lower)).status_code == 200


async def test_a_token_opens_no_page(locked: AsyncClient, locked_app: FastAPI) -> None:
    _, token = make_token(locked_app)
    assert (await locked.get("/holdings", headers=bearer(token))).status_code == 303
    assert (await locked.post("/notifications/read", headers=bearer(token))).status_code == 401
    # "/api" itself is not under "/api/".
    assert (await locked.get("/api", headers=bearer(token))).status_code == 303


async def test_what_is_no_token_opens_nothing(locked: AsyncClient, locked_app: FastAPI) -> None:
    _, token = make_token(locked_app)
    wrong = [
        {"Authorization": f"Bearer {NEVER_MADE}"},
        {"Authorization": f"Bearer {token}x"},
        {"Authorization": f"Bearer {token[:-1]}"},
        {"Authorization": f"Basic {token}"},
        {"Authorization": token},
        {"Authorization": "Bearer"},
        {"Authorization": f"Bearer {token} {token}"},
        {"X-Api-Key": token},
        {"Cookie": f"{access.SESSION_COOKIE}={token}"},
    ]
    for headers in wrong:
        r = await locked.get("/api/v1/notifications", headers=headers)
        assert r.status_code == 401, sorted(headers)
    # Never read from the address, where it would end up in logs.
    for name in ("token", "access_token", "authorization"):
        r = await locked.get("/api/v1/notifications", params={name: token})
        assert r.status_code == 401, name


async def test_two_authorization_headers_are_refused(locked_app: FastAPI) -> None:
    """Neither is taken: no check passes on one copy while another is what is used."""
    _, token = make_token(locked_app)
    status, _ = await raw_get(locked_app, "/api/v1/notifications", bearer(token))
    assert status == 200

    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/v1/notifications",
        "raw_path": b"/api/v1/notifications",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"localhost"),
            (b"authorization", f"Bearer {token}".encode()),
            (b"authorization", f"Bearer {NEVER_MADE}".encode()),
        ],
        "server": ("localhost", 80),
        "client": ("127.0.0.1", 50000),
    }
    await locked_app(scope, receive, send)
    assert sent[0]["status"] == 401


async def test_a_sub_app_mounted_under_the_api_is_guarded_too(settings: Settings) -> None:
    """T16-m2: a dependency of the API's router is never run for an application mounted
    beside it. The gate is."""

    async def ping(_request: Request) -> JSONResponse:
        return JSONResponse({"ping": "pong"})

    app = create_app(settings.model_copy(update={"password": PLAIN}))
    app.mount("/api/v1/extra", Starlette(routes=[Route("/ping", ping)]))
    async with app.router.lifespan_context(app), browser(app) as c:
        r = await c.get("/api/v1/extra/ping")
        assert r.status_code == 401 and "detail" in r.json()
        _, token = make_token(app)
        r = await c.get("/api/v1/extra/ping", headers=bearer(token))
        assert r.status_code == 200 and r.json() == {"ping": "pong"}


async def test_a_token_in_use_is_stamped_once_a_minute(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    clock = At(BEGUN)
    locked_app.state.clock = clock
    token_id, token = make_token(locked_app)
    other_id, _ = make_token(locked_app, "Never used")
    assert last_used(locked_app, token_id) is None

    assert (await locked.get("/api/v1/notifications", headers=bearer(token))).status_code == 200
    assert last_used(locked_app, token_id) == BEGUN
    clock.at = BEGUN.replace(second=60 - 1)
    assert (await locked.get("/api/v1/notifications", headers=bearer(token))).status_code == 200
    assert last_used(locked_app, token_id) == BEGUN
    clock.at = BEGUN.replace(minute=41, second=1)
    assert (await locked.get("/api/v1/notifications", headers=bearer(token))).status_code == 200
    assert last_used(locked_app, token_id) == clock.at
    assert last_used(locked_app, other_id) is None


async def test_a_token_that_is_refused_is_not_stamped(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    token_id, token = make_token(locked_app)
    # A token is for the API alone: shown to a page, it is not judged at all.
    await locked.get("/holdings", headers=bearer(token))
    await locked.get("/api/v1/notifications", headers=bearer(token + "x"))
    assert last_used(locked_app, token_id) is None


async def test_a_stamp_that_cannot_be_written_fails_no_request(
    locked: AsyncClient,
    locked_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    token_id, token = make_token(locked_app)

    class Locked(Exception):
        pass

    def stamp_token(_session: Session, presented: str, _now: datetime) -> None:
        raise Locked(f"database is locked, stamping {presented}")

    monkeypatch.setattr(access, "stamp_token", stamp_token)
    with caplog.at_level(logging.DEBUG):
        r = await locked.get("/api/v1/notifications", headers=bearer(token))
    assert r.status_code == 200 and r.json() == []
    assert last_used(locked_app, token_id) is None
    # Said, by its class and never in its words.
    assert "Locked" in caplog.text
    assert token not in caplog.text and "database is locked" not in caplog.text


async def test_a_stamp_is_written_by_a_session_that_holds_the_write_lock(
    locked: AsyncClient, locked_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling 133: the look reads in one session; the stamp is a second one's, begun
    with BEGIN IMMEDIATE."""
    _, token = make_token(locked_app)
    looked: list[Session] = []
    stamped: list[tuple[Session, bool]] = []
    real_find, real_stamp = access.find_token, access.stamp_token

    def find_token(session: Session, presented: str, now: datetime) -> Any:
        looked.append(session)
        return real_find(session, presented, now)

    def stamp_token(session: Session, presented: str, now: datetime) -> None:
        connection = session.connection().connection.driver_connection
        assert connection is not None
        stamped.append((session, connection.in_transaction))
        real_stamp(session, presented, now)

    monkeypatch.setattr(access, "find_token", find_token)
    monkeypatch.setattr(access, "stamp_token", stamp_token)
    assert (await locked.get("/api/v1/notifications", headers=bearer(token))).status_code == 200
    assert len(looked) == 1 and len(stamped) == 1
    assert stamped[0][0] is not looked[0]
    # In a transaction before anything was read or written in it: it was begun outright.
    assert stamped[0][1] is True


# --- every route ----------------------------------------------------------------------------


async def test_every_route_but_the_open_ones_is_behind_the_gate(locked_app: FastAPI) -> None:
    """No list to keep: a route is behind the gate by being a route."""
    asked: set[tuple[str, str]] = set()
    async with browser(locked_app) as c:
        for template, methods in every_route(locked_app):
            path = re.sub(r"\{[^}]+\}", "1", template)
            if path in OPEN_PATHS or path.startswith(OPEN_PREFIXES):
                continue
            for method in ["GET"] if "GET" in methods else sorted(methods):
                r = await c.request(method, path)
                assert not 200 <= r.status_code < 300, (method, path)
                if path.startswith(API_PREFIX):
                    assert r.status_code == 401 and "detail" in r.json(), (method, path)
                elif method == "GET":
                    assert r.status_code == 303, (method, path)
                    assert r.headers["location"].split("?")[0] == "/login", (method, path)
                else:
                    assert r.status_code == 401, (method, path)
                asked.add((method, path))
    # Routes there were when this was written, to show that the walk finds routes.
    assert {
        ("GET", "/"),
        ("GET", "/holdings"),
        ("GET", "/alerts"),
        ("GET", "/stocks/1"),
        ("GET", "/notifications/bell"),
        ("GET", "/api/v1/notifications"),
        ("DELETE", "/alerts/1"),
        ("POST", "/notifications/read"),
        ("POST", "/settings/notifiers"),
    } <= asked
    assert len(asked) > 40


@pytest.mark.parametrize(
    ("method", "path", "headers", "status"),
    [
        ("GET", "/holdings", {}, 303),
        ("GET", "/notifications/bell", HTMX, 401),
        ("POST", "/notifications/read", HTMX, 401),
        ("DELETE", "/alerts/1", {}, 401),
        ("GET", "/api/v1/notifications", {}, 401),
        ("GET", "/nothing-here", {}, 303),
    ],
)
async def test_a_refusal_of_the_gate_carries_the_security_headers(
    locked: AsyncClient, method: str, path: str, headers: dict[str, str], status: int
) -> None:
    r = await locked.request(method, path, headers=headers)
    assert r.status_code == status
    for name, value in SECURITY_HEADERS.items():
        assert r.headers.get_list(name) == [value], name


async def test_a_refusal_says_nothing_of_what_was_sent(
    locked: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    cookie, token = "c" * 43, "stk_" + "t" * 43
    headers = {"Cookie": f"{access.SESSION_COOKIE}={cookie}", **bearer(token)}
    with caplog.at_level(logging.DEBUG):
        answers = [
            await locked.get("/holdings", headers=headers),
            await locked.get("/api/v1/notifications", headers=headers),
            await locked.post("/notifications/read", headers={**headers, **HTMX}),
            await locked.delete("/alerts/1", headers=headers),
        ]
    for r in answers:
        said = r.text + repr(sorted(r.headers.items()))
        assert cookie not in said and token not in said
    assert cookie not in caplog.text and token not in caplog.text


# --- how the gate asks ----------------------------------------------------------------------


async def test_the_session_is_looked_up_off_the_event_loop(
    locked: AsyncClient, locked_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    signed_in = sign_in(locked_app)
    _, token = make_token(locked_app)
    loop_thread = threading.get_ident()
    asked: list[tuple[str, int]] = []

    def watch(name: str) -> None:
        real: Callable[..., Any] = getattr(access, name)

        def watched(*args: Any, **kwargs: Any) -> Any:
            asked.append((name, threading.get_ident()))
            return real(*args, **kwargs)

        monkeypatch.setattr(access, name, watched)

    for name in ("session_good", "find_token", "stamp_token"):
        watch(name)
    # No session is so much as opened on the loop, on a path nothing but the gate reads for.
    opened: list[int] = []
    factory = locked_app.state.session_factory

    def opening() -> Session:
        opened.append(threading.get_ident())
        made: Session = factory()
        return made

    locked_app.state.session_factory = opening

    assert (await locked.get("/nothing-here", headers=signed_in)).status_code == 404
    assert (await locked.get("/api/v1/nothing-here", headers=bearer(token))).status_code == 404
    assert [name for name, _ in asked] == ["session_good", "find_token", "stamp_token"]
    assert loop_thread not in {thread for _, thread in asked}
    assert len(opened) == 3 and loop_thread not in opened


async def test_nothing_is_looked_up_for_a_request_that_shows_nothing(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    def never() -> Session:
        raise AssertionError("there is nothing to look up")

    locked_app.state.session_factory = never
    assert (await locked.get("/holdings")).status_code == 303
    assert (await locked.get("/api/v1/notifications")).status_code == 401
    # Nor for what is open, whatever it shows.
    signed_in = {"Cookie": f"{access.SESSION_COOKIE}={'v' * 43}"}
    assert (await locked.get("/healthz", headers=signed_in)).status_code == 200
    assert (await locked.get("/static/vendor/htmx.min.js", headers=signed_in)).status_code == 200


async def test_a_session_past_its_days_is_good_no_longer(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    """H4: begun 4 March 14:40 for 30 days; good at 3 April 14:39:59, gone at 14:40:00."""
    clock = At(BEGUN)
    locked_app.state.clock = clock
    signed_in = sign_in(locked_app, days=30)
    assert (await locked.get("/holdings", headers=signed_in)).status_code == 200
    clock.at = LAST_GOOD
    assert (await locked.get("/holdings", headers=signed_in)).status_code == 200
    assert (await locked.get("/api/v1/notifications", headers=signed_in)).status_code == 200
    clock.at = RUN_OUT
    assert (await locked.get("/holdings", headers=signed_in)).status_code == 303
    assert (await locked.get("/api/v1/notifications", headers=signed_in)).status_code == 401
    r = await locked.post("/notifications/read", headers={**signed_in, **HTMX})
    assert r.status_code == 401 and r.headers["HX-Redirect"] == "/login"


async def test_a_session_that_was_ended_is_good_no_longer(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    signed_in, other = sign_in(locked_app), sign_in(locked_app)
    value = signed_in["Cookie"].split("=", 1)[1]
    with locked_app.state.session_factory.begin() as session:
        access.end_session(session, value)
    assert (await locked.get("/holdings", headers=signed_in)).status_code == 303
    assert (await locked.get("/holdings", headers=other)).status_code == 200


def test_how_a_request_came_in_when_the_gate_never_saw_it() -> None:
    """``how`` never says "open" of a request the gate did not judge while a password
    is set: whoever asks refuses it."""

    def asked(state: dict[str, Any], scope: dict[str, Any]) -> str:
        app = Starlette()
        for name, value in state.items():
            setattr(app.state, name, value)
        return how(Request({"type": "http", "app": app, "headers": [], **scope}))

    assert asked({"password_set": False}, {}) == "open"
    assert asked({"password_set": True}, {}) == ""
    assert asked({}, {}) == ""
    assert asked({"password_set": True}, {ACCESS_KEY: "token"}) == "token"
    assert asked({"password_set": True}, {ACCESS_KEY: "anything else"}) == ""


# --- the gate by itself ---------------------------------------------------------------------


class Downstream:
    """What the gate lets through."""

    def __init__(self) -> None:
        self.scopes: list[Scope] = []

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.scopes.append(scope)


async def through(state: State, scope: Scope) -> tuple[Downstream, list[Message]]:
    downstream = Downstream()
    sent: list[Message] = []

    async def receive() -> Message:
        raise AssertionError("the gate does not read the request's body")

    async def send(message: Message) -> None:
        sent.append(message)

    await AccessMiddleware(downstream, state=state)(scope, receive, send)
    return downstream, sent


def started(session_factory: sessionmaker[Session], password_set: bool = True) -> State:
    state = State()
    state.password_set = password_set
    state.session_factory = session_factory
    state.clock = At(BEGUN)
    return state


def websocket(path: str = "/live", headers: list[tuple[bytes, bytes]] | None = None) -> Scope:
    return {"type": "websocket", "path": path, "query_string": b"", "headers": headers or []}


async def test_lifespan_passes_through() -> None:
    scope = {"type": "lifespan"}
    downstream, sent = await through(State(), scope)
    assert downstream.scopes == [scope] and sent == []


@pytest.mark.parametrize("path", ["/holdings", "/healthz", "/static/css/app.css", "/api/v1/x"])
async def test_a_request_before_stocker_has_started_is_503(path: str) -> None:
    """Before the lifespan has said whether there is a password, nobody is let in."""
    scope = {"type": "http", "method": "GET", "path": path, "query_string": b"", "headers": []}
    downstream, sent = await through(State(), scope)
    assert downstream.scopes == []
    assert sent[0]["status"] == 503
    assert dict(sent[0]["headers"])[b"content-type"] == b"text/plain; charset=utf-8"


async def test_a_websocket_before_stocker_has_started_is_closed() -> None:
    downstream, sent = await through(State(), websocket())
    assert downstream.scopes == []
    assert sent == [{"type": "websocket.close", "code": 1013}]


async def test_a_websocket_without_a_session_is_closed_before_it_opens(
    session_factory: sessionmaker[Session],
) -> None:
    downstream, sent = await through(started(session_factory), websocket())
    assert downstream.scopes == []
    assert sent == [{"type": "websocket.close", "code": 1008}]
    stale = [(b"cookie", f"{access.SESSION_COOKIE}={'v' * 43}".encode())]
    downstream, sent = await through(started(session_factory), websocket(headers=stale))
    assert downstream.scopes == []
    assert sent == [{"type": "websocket.close", "code": 1008}]


async def test_a_websocket_with_a_session_passes_through(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory.begin() as session:
        value = access.start_session(session, BEGUN, 30)
    scope = websocket(headers=[(b"cookie", f"{access.SESSION_COOKIE}={value}".encode())])
    downstream, sent = await through(started(session_factory), scope)
    assert downstream.scopes == [scope] and sent == []
    assert scope[ACCESS_KEY] == "session"


async def test_a_websocket_with_no_password_set_passes_through(
    session_factory: sessionmaker[Session],
) -> None:
    scope = websocket()
    downstream, sent = await through(started(session_factory, password_set=False), scope)
    assert downstream.scopes == [scope] and sent == []
    assert scope[ACCESS_KEY] == "open"


async def test_a_mark_that_came_with_the_request_is_not_kept(
    session_factory: sessionmaker[Session],
) -> None:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/healthz",
        "query_string": b"",
        "headers": [],
        ACCESS_KEY: "session",
    }
    downstream, _ = await through(started(session_factory), scope)
    assert downstream.scopes == [scope] and scope[ACCESS_KEY] == "open"


# --- starting -------------------------------------------------------------------------------


async def test_starting_settles_the_password_off_the_event_loop(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop_thread = threading.get_ident()
    settled: list[int] = []
    real = access.settle_password

    def settle_password(*args: Any, **kwargs: Any) -> bool:
        settled.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(access, "settle_password", settle_password)
    app = create_app(settings.model_copy(update={"password": PLAIN}))
    assert not hasattr(app.state, "password_set")
    async with app.router.lifespan_context(app):
        assert app.state.password_set is True
        assert app.state.jinja.globals["password_set"] is True
    assert len(settled) == 1 and settled[0] != loop_thread


async def test_a_restart_with_the_same_password_keeps_a_browser_signed_in(
    settings: Settings,
) -> None:
    locked_settings = settings.model_copy(update={"password": PLAIN})
    app = create_app(locked_settings)
    async with app.router.lifespan_context(app):
        signed_in = sign_in(app)
    again = create_app(locked_settings)
    async with again.router.lifespan_context(again), browser(again) as c:
        assert (await c.get("/holdings", headers=signed_in)).status_code == 200
    changed = create_app(settings.model_copy(update={"password": PLAIN + " battery"}))
    async with changed.router.lifespan_context(changed), browser(changed) as c:
        assert (await c.get("/holdings", headers=signed_in)).status_code == 303


async def test_stocker_does_not_start_with_a_password_it_refuses(settings: Settings) -> None:
    short = "seven77"
    app = create_app(settings.model_copy(update={"password": short}))
    with pytest.raises(access.AccessError) as refused:
        async with app.router.lifespan_context(app):
            raise AssertionError("it started")
    assert short not in str(refused.value)
    assert not hasattr(app.state, "password_set")


async def test_requests_wait_for_no_look_up_of_another(
    locked: AsyncClient, locked_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While one request's session is being looked up, the loop answers another."""
    signed_in = sign_in(locked_app)
    looking, answered = threading.Event(), threading.Event()
    real = access.session_good

    def session_good(*args: Any, **kwargs: Any) -> bool:
        looking.set()
        assert answered.wait(timeout=10), "the loop was held up by the look-up"
        return real(*args, **kwargs)

    monkeypatch.setattr(access, "session_good", session_good)
    slow = asyncio.create_task(locked.get("/holdings", headers=signed_in))
    await asyncio.to_thread(looking.wait, 10)
    assert (await locked.get("/healthz")).status_code == 200
    answered.set()
    assert (await slow).status_code == 200
